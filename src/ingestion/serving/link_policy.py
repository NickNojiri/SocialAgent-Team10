"""Pure, no-network validation for links SpotBot is allowed to capture.

The API calls this before DNS, a browser, the queue, or the ingestion pipeline.
Only explicit hosts and post paths are accepted. Platform-owned short links are
limited to TikTok's ``vm.`` and ``vt.`` hosts; general shorteners and
``youtu.be`` are refused because their destination cannot be known without a request.
"""

from __future__ import annotations

import json
import re
from urllib.parse import SplitResult, urlsplit


ALLOWED_PLATFORMS = "Instagram, TikTok or YouTube Shorts"

INSTAGRAM_HOSTS = frozenset({
    "instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am", "www.instagr.am",
})
TIKTOK_HOSTS = frozenset({"tiktok.com", "www.tiktok.com"})
TIKTOK_SHORT_HOSTS = frozenset({"vm.tiktok.com", "vt.tiktok.com"})
YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
ALLOWED_HOSTS = {
    **{host: "Instagram" for host in INSTAGRAM_HOSTS},
    **{host: "TikTok" for host in TIKTOK_HOSTS | TIKTOK_SHORT_HOSTS},
    **{host: "YouTube" for host in YOUTUBE_HOSTS},
}

SHORTENER_HOSTS = frozenset({
    "bit.ly", "bitly.com", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd",
    "buff.ly", "rebrand.ly", "cutt.ly", "shorturl.at", "tiny.cc", "rb.gy",
    "lnkd.in", "s.id", "t.ly", "v.gd", "shorte.st", "adf.ly", "bl.ink",
    "youtu.be",
})

_INSTAGRAM_PATH = re.compile(r"/(?:reel|reels|p|tv)/[A-Za-z0-9_-]{5,64}/?\Z", re.IGNORECASE | re.ASCII)
_TIKTOK_PATH = re.compile(
    r"/(?:@[A-Za-z0-9._-]+/video/[0-9]+|t/[A-Za-z0-9_-]+|v/[0-9]+)/?\Z",
    re.IGNORECASE | re.ASCII,
)
_TIKTOK_SHORT_PATH = re.compile(r"/[A-Za-z0-9_-]+/?\Z")
_YOUTUBE_SHORTS_PATH = re.compile(r"/shorts/[A-Za-z0-9_-]{11}/?\Z", re.IGNORECASE | re.ASCII)
_WEBHOOK_URL = re.compile(r"https://www\.instagram\.com/spotbot-dm/[A-Za-z0-9_-]{1,64}/\Z")
_HTTP_URL = r"^https?://([A-Za-z0-9.-]+)(?::(?:80|443))?(/[^?#]*)?(?=[?#]|$)"
_BAD_CHAR = r"[\s\x00-\x1f\x7f-\x9f\\<>\"']|%(?![0-9a-fA-F]{2})"
_SHAPES = (
    (INSTAGRAM_HOSTS, _INSTAGRAM_PATH),
    (TIKTOK_HOSTS, _TIKTOK_PATH),
    (TIKTOK_SHORT_HOSTS, _TIKTOK_SHORT_PATH),
    (YOUTUBE_HOSTS, _YOUTUBE_SHORTS_PATH),
)


def public_parts(url: str) -> SplitResult | None:
    """Check the raw spelling before a URL parser can normalize it."""
    if not isinstance(url, str) or re.search(_BAD_CHAR, url):
        return None
    match = re.match(_HTTP_URL, url, re.IGNORECASE | re.ASCII)
    if not match or match[1].endswith("."):
        return None
    return urlsplit(url)


def _host(url: str) -> str:
    parts = public_parts(url)
    return parts.hostname if parts else ""


def platform(url: str) -> str | None:
    """Platform named by an exact approved host, regardless of its path."""
    return ALLOWED_HOSTS.get(_host(url))


def is_shortener(url: str) -> bool:
    host = _host(url)
    return host in SHORTENER_HOSTS or (host.startswith("www.") and host[4:] in SHORTENER_HOSTS)


def is_webhook_synthetic(url: str) -> bool:
    """The private key shape used by the signed Instagram webhook capture path."""
    return bool(_WEBHOOK_URL.fullmatch(url))


def refusal_reason(url: str) -> str | None:
    """Plain-language refusal, or ``None`` for an approved public post URL.

    This performs parsing and regular-expression checks only: no DNS or request.
    Synthetic webhook keys are deliberately refused here; the API has the signed
    identity and shared-post store needed to make the narrow trusted exception.
    """
    parts = public_parts(url)
    if parts is None:
        return "paste a complete public http or https link without a login or custom port"
    host = parts.hostname
    if is_shortener(url):
        return f"shortened links aren't followed; paste the full {ALLOWED_PLATFORMS} link"
    if is_webhook_synthetic(url):
        return "that Instagram webhook link is accepted only from SpotBot's verified webhook"
    name = ALLOWED_HOSTS.get(host)
    if name is None:
        return f"SpotBot only reads public {ALLOWED_PLATFORMS} links"
    if name == "Instagram" and not _INSTAGRAM_PATH.fullmatch(parts.path):
        return "paste a public Instagram reel or post link, not a profile or other Instagram page"
    if host in TIKTOK_HOSTS and not _TIKTOK_PATH.fullmatch(parts.path):
        return "paste a TikTok video link, not a profile or other TikTok page"
    if host in TIKTOK_SHORT_HOSTS and not _TIKTOK_SHORT_PATH.fullmatch(parts.path):
        return "that TikTok short link is incomplete"
    if name == "YouTube" and not _YOUTUBE_SHORTS_PATH.fullmatch(parts.path):
        return "only full YouTube Shorts links (youtube.com/shorts/…) are captured, not regular videos"
    return None


def _capture_script() -> str:
    """Render the same host and path rules into both capture forms."""
    shapes = [
        (sorted(hosts), pattern.pattern.removesuffix(r"\Z") + "$", "i" if pattern.flags & re.I else "")
        for hosts, pattern in _SHAPES
    ]
    return (
        f"const CAPTURE_SHAPES = {json.dumps(shapes)};\n"
        f"const GENERAL_SHORTENERS = new Set({json.dumps(sorted(SHORTENER_HOSTS))});\n"
        f"const CAPTURE_URL = new RegExp({json.dumps(_HTTP_URL)}, 'i');\n"
        f"const BAD_URL_CHAR = new RegExp({json.dumps(_BAD_CHAR)});\n"
        """const CAPTURE_HELP = "Paste a public Instagram reel/post, TikTok video, or full YouTube Shorts link.";
function captureRefusal(raw) {
  const match = CAPTURE_URL.exec(raw);
  if (!match || BAD_URL_CHAR.test(raw) || match[1].endsWith('.')) return CAPTURE_HELP;
  const host = match[1].toLowerCase(), path = match[2] || '';
  if (GENERAL_SHORTENERS.has(host) || (host.startsWith('www.') && GENERAL_SHORTENERS.has(host.slice(4)))) {
    return "Shortened links aren't followed. " + CAPTURE_HELP;
  }
  return CAPTURE_SHAPES.some(([hosts, pattern, flags]) =>
    hosts.includes(host) && new RegExp('^' + pattern, flags).test(path)) ? "" : CAPTURE_HELP;
}
"""
    )


CAPTURE_SCRIPT = _capture_script()
