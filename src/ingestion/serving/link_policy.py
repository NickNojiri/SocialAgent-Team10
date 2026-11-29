"""Which links SpotBot will fetch (use case 29).

A capture opens a real browser on the server, so the API refuses every link that
isn't a post on a platform SpotBot reads, before any network request is made.
Shortened links (bit.ly and friends) are refused too: the API can't see where
they go without following them, and following them is the network request we're
trying not to make. TikTok's own short links (vm./vt.tiktok.com) stay allowed;
they only ever lead to TikTok.

`app/cards.py` mirrors SHORTENER_HOSTS so the bot can explain the refusal in chat
(the bot image can't import from src/).
"""

from __future__ import annotations

from urllib.parse import urlsplit

# Host → platform. A host matches itself or any subdomain (www., m., vm., …).
ALLOWED_HOSTS = {
    "instagram.com": "Instagram",
    "instagr.am": "Instagram",
    "tiktok.com": "TikTok",
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
}

# Well-known general-purpose shorteners, named so the refusal can say why.
SHORTENER_HOSTS = frozenset({
    "bit.ly", "bitly.com", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd",
    "buff.ly", "rebrand.ly", "cutt.ly", "shorturl.at", "tiny.cc", "rb.gy",
    "lnkd.in", "s.id", "t.ly", "v.gd", "shorte.st", "adf.ly", "bl.ink",
})

ALLOWED_PLATFORMS = "Instagram, TikTok or YouTube Shorts"


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def platform(url: str) -> str | None:
    """The platform a link belongs to, or None if SpotBot doesn't read it."""
    host = _host(url)
    for domain, name in ALLOWED_HOSTS.items():
        if _matches(host, domain):
            return name
    return None


def is_shortener(url: str) -> bool:
    host = _host(url)
    return any(_matches(host, d) for d in SHORTENER_HOSTS)


def refusal_reason(url: str) -> str | None:
    """Why `url` won't be fetched, or None when it's a link SpotBot reads.

    Pure string work on the URL as typed — no DNS lookup, no request."""
    host = _host(url)
    if not host:
        return "no host"
    if is_shortener(url):
        return f"shortened links aren't followed; paste the full {ALLOWED_PLATFORMS} link"
    name = platform(url)
    if name is None:
        return f"SpotBot only reads {ALLOWED_PLATFORMS} links, not {host}"
    if name == "YouTube" and _matches(host, "youtube.com"):
        path = urlsplit(url).path.lower()
        if not path.startswith("/shorts/"):
            return "only YouTube Shorts are captured (youtube.com/shorts/…), not regular videos"
    return None
