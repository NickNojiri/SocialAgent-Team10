"""Discord UI for captured reels — link detection, spot embeds, and vote buttons.

Kept separate from bot.py so the message-handling stays lean. The buttons are
discord.py DynamicItems: the catalog event id rides in each button's custom_id,
so they keep working after a bot restart (registered via register_dynamic_items).

Talks to the same HTTP endpoints the website uses, so a Discord vote and a web
vote land in one shared store:
  ADMIN_URL      /api/events/{id}/vote   (👍/👎)   ·   /api/events/{id}  (remove)
  ADMIN_URL      /api/events                       (Add-suggestions lookup)
  RECOMMEND_URL  /recommend                        (Add-suggestions query)
"""

import asyncio
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional
from urllib.parse import quote_plus, urlsplit
from zoneinfo import ZoneInfo

import discord
import httpx

from tenant_auth import tenant_headers

# The admin app (ingest + votes) runs on the host; the bot reaches it via the
# host gateway in Docker, or localhost when run directly. RECOMMEND is the
# in-network service the bot already calls for /events.
ADMIN_URL = os.getenv("ADMIN_URL", os.getenv("INGEST_URL", "http://host.docker.internal:8010"))
RECOMMEND_URL = os.getenv("RECOMMEND_URL", "http://recommend:8003")

# When this many people tap "Want to go", the bot offers to lock the outing in
# as a Discord Scheduled Event.
QUORUM = int(os.getenv("SPOT_QUORUM", "3"))
# Fallback timezone for the default start time when a spot has no schedule.
BOT_TZ = os.getenv("BOT_TZ", "America/Los_Angeles")
# How many spots /browse shows per page (the ◀ ▶ pager cycles through the rest).
BROWSE_PAGE_SIZE = max(1, int(os.getenv("BROWSE_PAGE_SIZE", "10")))

# Where a server's /setup settings come from, for distance on cards (#36). The
# bot points this at setup_wizard.settings_for on import; this module can't
# import that one (it imports this). Unset, cards simply show no distance.
HOME_LOOKUP: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None


# ── Failure messages (#19) ───────────────────────────────────────────────────
# One plain sentence per failure class from the admin app (serving/failures.py),
# each saying what to do next. "Retry" only appears where the Retry button does:
# under a single-link failure.

FAILURE_MESSAGES = {
    "private": "🔒 That reel is private or needs a login, so I can't read it. If it's public, {retry}; otherwise add the spot yourself.",
    "removed": "🚫 That post is gone — it was deleted, or the link is wrong. Check the link, or add the spot yourself.",
    "timeout": "⏱️ The site took too long to answer. {Retry} — it usually works the second time.",
    "network": "📶 I couldn't reach the site just now. {Retry} in a minute.",
    "unsupported": "🔗 I can only read public Instagram, TikTok and YouTube Shorts links. Add the spot yourself instead.",
    "too_slow": "⏱️ That one took too long to read (a long video?). {Retry}, or add the spot yourself.",
    "no_text": "🤷 I couldn't find a caption, spoken words or on-screen text to go on. Add the spot yourself — just a name and the vibe.",
    "not_a_place": "🤔 That post doesn't look like it's about a place, an event or food. If it is, add it yourself.",
    "past_event": "📅 That event has already happened, so I didn't save it. If there's a next one, paste that post.",
    "no_venue": "🔎 I read it, but couldn't tell which place it's about. If you know, add it yourself.",
    "bug": "😵 Something broke on our side. {Retry} — if it keeps happening, tell us with `/feedback bug`.",
}
FAILURE_SHORT = {
    "private": "private or needs a login", "removed": "deleted, or a wrong link",
    "timeout": "took too long to load", "network": "couldn't reach the site",
    "unsupported": "not an Instagram, TikTok or Shorts link", "too_slow": "took too long to read",
    "no_text": "nothing to read in it", "not_a_place": "not about a place",
    "past_event": "that event already happened", "no_venue": "couldn't tell which place",
    "bug": "broke on our side",
}
_GENERIC_UNREADABLE = "🚫 I couldn't read that reel — it may be private or removed. Add the spot yourself:"
_GENERIC_NO_VENUE = "🤔 I read it, but couldn't find a venue worth saving. Add it yourself if I missed it:"


def failure_message(data: dict, *, single: bool, can_retry: Optional[bool] = None) -> str:
    """What to say when a paste made no spot at all. `can_retry`: whether a Retry
    button sits under this message (by default, when it's a single link)."""
    found = data.get("failures") or []
    classes = [f.get("class") for f in found if f.get("class") in FAILURE_MESSAGES]
    if not classes:                                    # an older admin app, or nothing classified
        return _GENERIC_UNREADABLE if data.get("unreadable") else _GENERIC_NO_VENUE
    if single or len(set(classes)) == 1:
        retry = "tap Retry" if (single if can_retry is None else can_retry) else "paste it again later"
        return FAILURE_MESSAGES[classes[0]].format(retry=retry, Retry=retry[0].upper() + retry[1:])
    return f"⚠️ None of those {len(found)} links worked:\n" + failure_lines(found)


def failure_lines(found: list[dict]) -> str:
    """'• instagram.com/reel/A — private or needs a login', one line per link. A reel that was
    read fine but isn't a place shows its title instead: '• 💭 Wedding Toast Gone Wrong'."""
    lines = []
    for f in found[:10]:
        gist = f.get("gist") or {}
        if _saved_gist(f):
            lines.append(f"• {NOT_A_PLACE} {' '.join(str(gist['title']).split())[:80]} — not a place")
            continue
        link = re.sub(r"^https?://(www\.)?", "", str(f.get("url", "")))[:60]
        lines.append(f"• {link} — {FAILURE_SHORT.get(f.get('class'), 'didn’t work')}")
    return "\n".join(lines)


def split_gists(found: list[dict]) -> tuple[list[dict], list[dict]]:
    """(reels that get a not-a-place card, the real failures)."""
    gists = [f for f in found if _saved_gist(f)]
    return gists, [f for f in found if f not in gists]


def _saved_gist(f: dict) -> bool:
    """A reel the admin app put on the not-a-place list. It only saves those (an "id"); a reel
    that failed for another reason, like no readable text, may still carry a title, but it
    isn't on the list and shouldn't be called "not a place"."""
    gist = f.get("gist") or {}
    return bool(gist.get("title") and gist.get("id"))


async def report_time_to_card(guild: str, seconds: float, outcome: str, links: int) -> None:
    """Tell the admin app how long a paste took to become a card (#18). Sent
    after the card is up, so it never slows anyone down; a failure is ignored."""
    if not guild:
        return
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            await client.post(
                f"{ADMIN_URL}/api/time-to-card",
                json={"guild_id": guild, "seconds": round(min(seconds, 3600.0), 2),
                      "outcome": outcome, "links": max(1, min(int(links), 10))},
                headers=tenant_headers(guild),
            )
    except Exception:
        pass


async def home_for(guild: str) -> Optional[dict]:
    """This server's settings for a card, or None (DMs, lookup unset or failing)."""
    if HOME_LOOKUP is None or not guild or guild.startswith("dm-"):
        return None
    try:
        return await HOME_LOOKUP(guild)
    except Exception:
        return None

# ── Capture transport ────────────────────────────────────────────────────────
# The async transport (ADR-0004) POSTs /api/jobs, then polls GET /api/jobs/{id}
# and reports each stage. The fallback is one blocking POST /api/ingest request.
INGEST_ASYNC = os.getenv("INGEST_ASYNC", "1").strip().lower() in ("1", "true", "on", "yes")
JOB_POLL_S = float(os.getenv("INGEST_POLL_S", "3"))
JOB_WAIT_S = float(os.getenv("INGEST_WAIT_S", "900"))
# A brief admin restart or network wobble should not abandon a running job.
# After this much continuous outage, the bot no longer has a trustworthy view.
JOB_POLL_ERROR_S = float(os.getenv("INGEST_POLL_ERROR_S", "60"))
# Past the per-URL budget (config.capture_budget_s) a capture is unusually slow
# but not failed. Say so, and keep saying so, instead of showing a stage line
# that hasn't moved in minutes (feature #25).
JOB_SLOW_AFTER_S = float(os.getenv("INGEST_SLOW_AFTER_S", "180"))

_STAGE_TEXT = {
    "queued": "⏳ Waiting for a free capture slot…",
    "fetching": "🔎 Reading {noun} — caption and location…",
    "transcribing": "🎙️ Listening to the audio…",
    "extracting": "🧠 Working out the venue…",
    "saving": "💾 Saving to the catalog…",
    "retrying": "🔁 That timed out — trying again in a moment…",
}


class CaptureFailed(RuntimeError):
    """The capture could not produce a result the bot can render."""


class CaptureQueueFull(CaptureFailed):
    """The admin service has no room for another waiting capture."""


class CaptureRateLimited(CaptureFailed):
    """The signed user or server has reached a configured capture limit."""


class CaptureLost(CaptureFailed):
    """The admin service no longer has the job the bot was polling."""


class CapturePollingFailed(CaptureFailed):
    """Repeated transient poll failures hid the state of a running job."""


def stage_line(job: dict, total: int, elapsed_s: float = 0.0) -> str:
    """Status text for a job's current stage, e.g. '🎙️ Listening to the audio… (1/3 done)'.

    Past `JOB_SLOW_AFTER_S` it also says how long it has been going, so a slow
    capture reads as slow rather than as broken.
    """
    noun = "that reel" if total == 1 else f"those {total} links"
    text = _STAGE_TEXT.get(job.get("stage") or "", _STAGE_TEXT["fetching"]).format(noun=noun)
    done = int((job.get("progress") or {}).get("done", 0))
    if total > 1:
        text += f" ({done}/{total} done)"
    if elapsed_s >= JOB_SLOW_AFTER_S:
        text += f"\n⏱️ Still working — {int(elapsed_s // 60)} min so far. This one's slow; I'll keep going."
    return text


def _wait_phrase(seconds: int) -> str:
    """'in a minute', 'in 7 minutes', 'in about 3 hours' — for a Retry-After value."""
    if seconds <= 90:
        return "in a minute"
    minutes = -(-seconds // 60)                       # round up
    if minutes < 90:
        return f"in {minutes} minutes"
    hours = round(minutes / 60)
    return f"in about {hours} hour{'s' if hours != 1 else ''}"


def _raise_if_refused(resp) -> None:
    """Turn the admin service's 429s into the two messages a user should see.

    A capture limit carries Retry-After; a full queue doesn't. Same rule on the
    sync (/api/ingest) and async (/api/jobs) paths.
    """
    if resp.status_code != 429:
        return
    retry_after = (resp.headers or {}).get("Retry-After")
    if retry_after:
        try:
            when = _wait_phrase(int(float(retry_after)))
        except ValueError:
            when = "later"
        raise CaptureRateLimited(f"You've hit the capture limit for now — try again {when}.")
    raise CaptureQueueFull("Lots of captures in line — try again in a minute.")


async def capture_urls(
    urls: list[str],
    guild_id: str,
    user_id: str,
    progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> dict:
    """Run a capture and return the /api/ingest result shape.

    Raises CaptureFailed when the job itself failed; any other exception means
    the admin app could not be reached. `progress(text)` is awaited whenever the
    stage changes (async path only).
    """
    payload = {"urls": urls, "guild_id": guild_id, "user_id": user_id}
    submit_headers = tenant_headers(guild_id, user_id=user_id)
    poll_headers = tenant_headers(guild_id)
    if not INGEST_ASYNC:
        async with httpx.AsyncClient(timeout=300.0) as client:
            resp = await client.post(
                f"{ADMIN_URL}/api/ingest", json=payload, headers=submit_headers
            )
            _raise_if_refused(resp)
            resp.raise_for_status()
            return resp.json()

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{ADMIN_URL}/api/jobs", json=payload, headers=submit_headers
        )
        _raise_if_refused(resp)
        resp.raise_for_status()
        # A duplicate paste, or the Retry button, gets the id of the capture
        # that is already running rather than starting a second one — the
        # server decides that (feature #25); this just follows whatever it says.
        job_id = resp.json()["job_id"]
        started = time.monotonic()
        deadline = started + JOB_WAIT_S
        last: Optional[tuple] = None
        poll_error_started: Optional[float] = None

        def poll_outage_expired() -> bool:
            nonlocal poll_error_started
            now = time.monotonic()
            if poll_error_started is None:
                poll_error_started = now
            return now - poll_error_started >= JOB_POLL_ERROR_S

        while time.monotonic() < deadline:
            await asyncio.sleep(JOB_POLL_S)
            try:
                resp = await client.get(
                    f"{ADMIN_URL}/api/jobs/{job_id}", headers=poll_headers
                )
            except httpx.TransportError as exc:
                if poll_outage_expired():
                    raise CapturePollingFailed(
                        "I lost contact while checking this capture — it may still be running. "
                        "Try again in a minute."
                    ) from exc
                continue
            if resp.status_code == 404:
                raise CaptureLost(
                    "The catalog restarted and lost this capture — tap Retry."
                )
            if resp.status_code >= 500:
                if poll_outage_expired():
                    raise CapturePollingFailed(
                        "I lost contact while checking this capture — it may still be running. "
                        "Try again in a minute."
                    )
                continue
            resp.raise_for_status()
            poll_error_started = None
            job = resp.json()
            if job["state"] == "done":
                return job.get("result") or {}
            if job["state"] == "failed":
                raise CaptureFailed(job.get("error") or "capture failed")
            elapsed = time.monotonic() - started
            # Once it is slow, refresh every minute even if the stage hasn't
            # moved, so the message never looks frozen.
            key = (job.get("stage"), (job.get("progress") or {}).get("done"),
                   int(elapsed // 60) if elapsed >= JOB_SLOW_AFTER_S else 0)
            if progress is not None and key != last:
                last = key
                await progress(stage_line(job, len(urls), elapsed))
        raise CaptureFailed(f"capture did not finish within {JOB_WAIT_S:.0f}s")

def guild_key(source) -> str:
    """Catalog tenant key: the server's guild id, or a per-user stash in DMs.

    Works for both Messages (.author) and Interactions (.user); "" falls back to
    the legacy single-tenant catalog.
    """
    guild = getattr(source, "guild", None)
    if guild is not None:
        return str(guild.id)
    user = getattr(source, "user", None) or getattr(source, "author", None)
    return f"dm-{user.id}" if user is not None else ""


# Mirrors src/ingestion/serving/discord_format.py::_CATEGORY_EMOJI.
CATEGORY_EMOJI = {
    "food_drink": "🍽️",
    "cafe_dessert": "🍰",
    "nightlife": "🍸",
    "live_music": "🎶",
    "market_popup": "🛍️",
    "outdoors": "🏞️",
    "community": "🤝",
    "other": "📍",
}
# Embed accent per category (Imagine palette mid-tones).
_CATEGORY_COLOR = {
    "food_drink": 0xD85A30,
    "cafe_dessert": 0xD4537E,
    "nightlife": 0x7F77DD,
    "live_music": 0x378ADD,
    "market_popup": 0xEF9F27,
    "outdoors": 0x1D9E75,
    "community": 0x639922,
    "other": 0x888780,
}

# This small parser mirrors serving/link_policy.py because the bot image cannot
# import src/. Exact hosts matter: instagram.com.evil.example must never match.
_LINK_START = r"(?:[A-Za-z][A-Za-z0-9+.-]*://|https?:|https?//|javascript:|file:|data:|mailto:|www\.)"
_LINK_RE = re.compile(
    rf"<(?P<autolink>{_LINK_START}[^\s<>]*)>(?=<|[.,!?)]*(?:\s|$))"
    rf"|(?<![A-Za-z0-9_]){_LINK_START}\S*",
    re.IGNORECASE,
)
_HTTP_URL = r"^https?://([A-Za-z0-9.-]+)(?::(?:80|443))?(/[^?#]*)?(?=[?#]|$)"
_BAD_CHAR = r"[\s\x00-\x1f\x7f-\x9f\\<>\"']|%(?![0-9a-fA-F]{2})"
_IG_HOSTS = frozenset({"instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am", "www.instagr.am"})
_TIKTOK_HOSTS = frozenset({"tiktok.com", "www.tiktok.com"})
_TIKTOK_SHORT_HOSTS = frozenset({"vm.tiktok.com", "vt.tiktok.com"})
_YT_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
_IG_PATH = re.compile(r"/(?:reel|reels|p|tv)/[A-Za-z0-9_-]{5,64}/?\Z", re.IGNORECASE | re.ASCII)
_TIKTOK_PATH = re.compile(r"/(?:@[A-Za-z0-9._-]+/video/[0-9]+|t/[A-Za-z0-9_-]+|v/[0-9]+)/?\Z", re.IGNORECASE | re.ASCII)
_TIKTOK_SHORT_PATH = re.compile(r"/[A-Za-z0-9_-]+/?\Z")
_YT_PATH = re.compile(r"/shorts/([A-Za-z0-9_-]{11})/?\Z", re.IGNORECASE | re.ASCII)


def _pasted_links(text: str):
    """Keep attached text in the token. Strip surrounding prose punctuation."""
    text = text or ""
    wrappers = {'"': '"', "'": "'", "<": ">", "“": "”", "‘": "’"}
    for match in _LINK_RE.finditer(text):
        url = (match["autolink"] or match.group(0)).rstrip(".,!?")
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        # A quote is a delimiter only when it surrounds the complete link.
        closer = wrappers.get(text[match.start() - 1]) if match.start() else None
        if closer and url.endswith(closer):
            url = url[:-1].rstrip(".,!?")
        yield url


def app_link(base: str, guild: str, guest_token: str, user_token: str, user_id: str, name: str) -> str:
    """The personal /app link (ADR-0008). Two narrow tokens, never the server's full one:
    a guest token (read, RSVP, poll votes) and one signed for this user (add reels, vote,
    start polls, invite) that can't delete, forget or change settings. Everything rides in
    the #fragment, which the browser never sends to the server."""
    from urllib.parse import urlencode
    frag = urlencode({"g": guild, "t": guest_token, "v": user_token, "u": user_id,
                      "n": name[:40], "r": "member"})
    return f"{base.rstrip('/')}/app#{frag}"


def emoji_for(category: str) -> str:
    return CATEGORY_EMOJI.get(category, "📍")


def extract_capture_urls(text: str) -> list[str]:
    """De-duplicated, normalized capturable URLs (Instagram, TikTok, YouTube Shorts) in text."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in _pasted_links(text):
        if capture_refusal(raw) is not None:
            continue
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        yt = _YT_PATH.fullmatch(parts.path)
        if yt:
            url = "https://www.youtube.com/shorts/" + yt.group(1)
            key = url
        else:
            url = f"{parts.scheme.lower()}://{host}{parts.path.rstrip('/')}/"
            key = url.lower()
        if key not in seen:
            seen.add(key)
            out.append(url)
    return out


# Use case 29: shortened links are never followed, because the bot can't tell where
# they lead without fetching them. Mirrors link_policy.SHORTENER_HOSTS in src/.
SHORTENER_HOSTS = frozenset({
    "bit.ly", "bitly.com", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd",
    "buff.ly", "rebrand.ly", "cutt.ly", "shorturl.at", "tiny.cc", "rb.gy",
    "lnkd.in", "s.id", "t.ly", "v.gd", "shorte.st", "adf.ly", "bl.ink", "youtu.be",
})

SHORT_LINK_REPLY = (
    "🔗 I don't open shortened links (bit.ly, tinyurl and the like), because I can't tell "
    "where they go without following them. Paste the full Instagram, TikTok or YouTube "
    "Shorts link instead."
)
UNSUPPORTED_LINK_REPLY = (
    "🔗 I can only read public Instagram reels/posts, TikTok videos, and full YouTube "
    "Shorts links. Please paste one of those links."
)


def capture_refusal(url: str) -> str | None:
    """Why a pasted URL is unsupported, with string parsing only and no network."""
    if not isinstance(url, str) or re.search(_BAD_CHAR, url):
        return "malformed"
    match = re.match(_HTTP_URL, url, re.IGNORECASE | re.ASCII)
    if not match or match[1].endswith("."):
        return "malformed"
    host, path = match[1].lower(), match[2] or ""
    shortener = host in SHORTENER_HOSTS or (host.startswith("www.") and host[4:] in SHORTENER_HOSTS)
    if shortener:
        return "shortened"
    if host in _IG_HOSTS:
        return None if _IG_PATH.fullmatch(path) else "unsupported"
    if host in _TIKTOK_HOSTS:
        return None if _TIKTOK_PATH.fullmatch(path) else "unsupported"
    if host in _TIKTOK_SHORT_HOSTS:
        return None if _TIKTOK_SHORT_PATH.fullmatch(path) else "unsupported"
    if host in _YT_HOSTS:
        return None if _YT_PATH.fullmatch(path) else "unsupported"
    return "unsupported"


def unsupported_capture_links(text: str) -> list[str]:
    """Unsupported URL-like values in a message, in order, without duplicates."""
    out: list[str] = []
    for url in _pasted_links(text):
        if capture_refusal(url) is not None and url not in out:
            out.append(url)
    return out


def shortened_links(text: str) -> list[str]:
    """Hosts of shortened links in `text` (e.g. ["bit.ly"]), in order, de-duplicated."""
    out: list[str] = []
    for url in _pasted_links(text):
        if capture_refusal(url) == "shortened":
            host = urlsplit(url).hostname
            if host not in out:
                out.append(host)
    return out


def extract_ig_urls(text: str) -> list[str]:
    """Instagram-only subset (kept for existing callers/tests)."""
    return [u for u in extract_capture_urls(text) if urlsplit(u).hostname in _IG_HOSTS]


def _platform_label(source_url: str) -> str:
    url = (source_url or "").lower()
    if "tiktok" in url:
        return "via TikTok"
    if "youtube.com" in url or "youtu.be" in url:
        return "via YouTube Shorts"
    if "instagram" in url or "instagr.am" in url:
        return "via Instagram"
    return "added manually" if not url else "via the web"


def _miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance (haversine), in miles."""
    from math import asin, cos, radians, sin, sqrt

    rlat1, rlng1, rlat2, rlng2 = map(radians, (lat1, lng1, lat2, lng2))
    a = sin((rlat2 - rlat1) / 2) ** 2 + cos(rlat1) * cos(rlat2) * sin((rlng2 - rlng1) / 2) ** 2
    return 2 * 3958.8 * asin(sqrt(a))


def _fmt_miles(miles: float) -> str:
    if miles < 0.1:
        return "under 0.1 mi"
    return f"{miles:.1f} mi" if miles < 10 else f"{miles:.0f} mi"


def _where_text(event: dict, home: Optional[dict]) -> str:
    """The card's map link, plus distance from the server's home city (#36).

    With coordinates: a pinned OpenStreetMap link, and the distance when /setup
    has a home city whose location is known. Without them — most spots, since
    capture doesn't geocode — a map search for the venue near its area (or the
    home city) instead, and no distance rather than a guess.
    """
    lat, lng = event.get("lat"), event.get("lng")
    if lat is not None and lng is not None:
        text = f"[Open map](https://www.openstreetmap.org/?mlat={lat}&mlon={lng}#map=17/{lat}/{lng})"
        home_lat, home_lng = (home or {}).get("home_lat"), (home or {}).get("home_lng")
        if home_lat is not None and home_lng is not None:
            city = discord.utils.escape_markdown((home or {}).get("home_city") or "home")
            text += f" · {_fmt_miles(_miles(home_lat, home_lng, lat, lng))} from {city}"
        return text
    venue = event.get("venue")
    if not venue or venue in ("Unknown", "Unknown spot"):
        return ""
    near = area_parts(event.get("area", ""))
    place = near[-1] if near else (home or {}).get("home_city", "")
    query = ", ".join(p for p in (venue, place) if p)
    return f"[Find on map](https://www.openstreetmap.org/search?query={quote_plus(query)})"


def build_spot_embed(event: dict, home: Optional[dict] = None) -> discord.Embed:
    """Render one catalog event as a Discord embed card (v3 layout).

    Quiet by design: the category lives in the title emoji + footer (no
    redundant field), unscheduled spots don't advertise their missing date,
    and fields only appear when they carry real information. `home` is the
    server's /setup settings, for distance (#36); without it there's none."""
    category = event.get("category", "other")
    embed = discord.Embed(
        title=f"{emoji_for(category)} {event.get('venue') or 'Unknown spot'}",
        color=_CATEGORY_COLOR.get(category, 0x888780),
        url=event.get("source_url") or None,
    )
    desc_parts: list[str] = []
    blurb = event.get("blurb")
    if blurb:                                   # capture flow: video-based quick description
        desc_parts.append(str(blurb))
    elif event.get("theme"):
        desc_parts.append(str(event["theme"])[:300])
    if event.get("source_url"):
        desc_parts.append(f"▶ [Watch the reel]({event['source_url']})")
    if desc_parts:
        embed.description = "\n\n".join(desc_parts)
    if event.get("image"):
        embed.set_thumbnail(url=event["image"])

    start_epoch = event.get("start_epoch")
    if start_epoch:                             # only real dates earn a field
        when = f"<t:{int(start_epoch)}:F>"
        if event.get("end_epoch"):
            when += f" – <t:{int(event['end_epoch'])}:t>"
        embed.add_field(name="When", value=when, inline=True)

    where = _where_text(event, home)
    if where:
        embed.add_field(name="Where", value=where, inline=True)

    voters = event.get("voters") or []
    if voters:
        embed.add_field(name="Who's in", value=", ".join(voters[:12]), inline=False)

    if event.get("already"):
        embed.add_field(
            name="​",
            value=f"📌 Already in the catalog · {int(event.get('votes', 0))} 👍",
            inline=False,
        )

    parts = [CATEGORY_LABEL.get(category, category.replace("_", " ").capitalize())]
    if event.get("sharer"):
        parts.append(f"shared by {event['sharer']}")
    parts.append(_platform_label(event.get("source_url", "")))
    embed.set_footer(text=" · ".join(parts))
    return embed


# ── persistent buttons (event id carried in custom_id) ───────────────────────


class VoteButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:vote:(?P<delta>-?\d+):(?P<eid>[^:]+)"):
    def __init__(self, event_id: str, delta: int, votes: int = 0):
        self.event_id = event_id
        self.delta = delta
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.primary if delta > 0 else discord.ButtonStyle.secondary,
                label=(f"Want to go · {votes}" if delta > 0 else "Not for me"),
                emoji="👍" if delta > 0 else "👎",
                custom_id=f"spot:vote:{delta}:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"], int(match["delta"]))

    async def callback(self, interaction: discord.Interaction):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{ADMIN_URL}/api/events/{self.event_id}/vote",
                    params={"guild_id": guild_key(interaction)},
                    json={
                        "delta": self.delta,
                        "user_id": str(interaction.user.id),
                        "user_name": interaction.user.display_name,
                    },
                    # signs the tenant AND the voter, so the API can trust who
                    # this vote is from
                    headers=tenant_headers(
                        guild_key(interaction), user_id=str(interaction.user.id)
                    ),
                )
                resp.raise_for_status()
                data = resp.json()
                votes = int(data.get("votes", 0))
                voters = data.get("voters", [])
        except Exception:
            await interaction.response.send_message(
                "⚠️ Couldn't record that vote — try again in a moment.", ephemeral=True
            )
            return

        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        await interaction.response.edit_message(
            embed=with_whos_in(embed, voters) if embed else None,
            view=build_spot_view(self.event_id, votes),
        )

        # Quorum: enough people are in — offer to make it a real Discord event.
        if self.delta > 0 and votes == QUORUM and interaction.guild is not None:
            ev = (await _events_by_id(guild_key(interaction))).get(self.event_id)
            venue = (ev or {}).get("venue") or "this spot"
            view = discord.ui.View(timeout=None)
            view.add_item(LockInButton(self.event_id))
            await interaction.followup.send(
                f"🎉 **{votes} people want {venue}** — lock it in as a server event?",
                view=view,
            )


def with_whos_in(embed: discord.Embed, voters: list[str]) -> discord.Embed:
    """Refresh the card's "Who's in" field to the current voter names."""
    for i, field in enumerate(embed.fields):
        if field.name == "Who's in":
            embed.remove_field(i)
            break
    if voters:
        embed.add_field(name="Who's in", value=", ".join(voters[:12]), inline=False)
    return embed


def default_start_time() -> datetime:
    """Next Friday 7pm (BOT_TZ) — the fallback when a spot has no schedule."""
    now_local = datetime.now(ZoneInfo(BOT_TZ))
    days_ahead = (4 - now_local.weekday()) % 7 or 7   # 4 = Friday; today → next week
    return (now_local + timedelta(days=days_ahead)).replace(
        hour=19, minute=0, second=0, microsecond=0
    )


class LockInButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:lockin:(?P<eid>[^:]+)"):
    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label="Lock it in",
                emoji="📅",
                custom_id=f"spot:lockin:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        """Create a Discord Scheduled Event for this spot (quorum reached)."""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "Scheduled events only exist in servers — share the spot there to lock it in.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=True)

        ev = (await _events_by_id(guild_key(interaction))).get(self.event_id)
        if not ev:
            await interaction.followup.send("⚠️ I can't find that spot anymore.")
            return

        now = datetime.now(timezone.utc)
        start_epoch = ev.get("start_epoch")
        start = (
            datetime.fromtimestamp(start_epoch, tz=timezone.utc)
            if start_epoch
            else default_start_time()
        )
        if start <= now:                       # past schedule → still make it plannable
            start = default_start_time()
        end_epoch = ev.get("end_epoch")
        end = (
            datetime.fromtimestamp(end_epoch, tz=timezone.utc)
            if end_epoch and end_epoch > start.timestamp()
            else start + timedelta(hours=2)    # Discord requires an end for external events
        )

        lat, lng = ev.get("lat"), ev.get("lng")
        location = (
            f"https://www.openstreetmap.org/?mlat={lat}&mlon={lng}#map=17/{lat}/{lng}"
            if lat is not None and lng is not None
            else (ev.get("venue") or "TBD")[:100]
        )

        try:
            devent = await guild.create_scheduled_event(
                name=(ev.get("venue") or "Outing")[:100],
                description=(ev.get("blurb") or ev.get("theme") or "")[:1000],
                start_time=start,
                end_time=end,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                location=location,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "⚠️ I need the **Manage Events** permission to schedule this."
            )
            return
        except Exception as exc:
            await interaction.followup.send(f"⚠️ Couldn't create the event: {exc}")
            return

        # Register the lock so the went-there loop can follow up the morning
        # after — this is what feeds the 100 Nights Out counter. Best-effort.
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{ADMIN_URL}/api/events/{self.event_id}/lock",
                    json={
                        "guild_id": guild_key(interaction),
                        "channel_id": str(interaction.channel_id),
                        "end_epoch": int(end.timestamp()),
                        "discord_event_id": str(devent.id),
                    },
                    headers=tenant_headers(guild_key(interaction)),
                )
        except Exception:
            pass

        await interaction.followup.send(
            f"📅 **Locked in!** {devent.name} — <t:{int(start.timestamp())}:F>\n{devent.url}"
        )


class EditSpotModal(discord.ui.Modal, title="Edit this spot"):
    """Pre-filled fix-it form — anyone can correct a wrong venue name or vibe."""

    def __init__(self, event_id: str, venue: str, theme: str):
        super().__init__()
        self.event_id = event_id
        self.venue = discord.ui.TextInput(label="Place name", default=venue[:100], max_length=100)
        self.vibe = discord.ui.TextInput(
            label="What's the vibe?",
            style=discord.TextStyle.paragraph,
            default=theme[:280],
            min_length=3,
            max_length=280,
        )
        self.add_item(self.venue)
        self.add_item(self.vibe)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{ADMIN_URL}/api/events/{self.event_id}/edit",
                    json={
                        "venue": str(self.venue),
                        "theme": str(self.vibe),
                        "guild_id": guild_key(interaction),
                    },
                    headers=tenant_headers(guild_key(interaction)),
                )
                resp.raise_for_status()
                ev = resp.json()
        except Exception:
            await interaction.response.send_message(
                "⚠️ Couldn't save the edit — try again in a moment.", ephemeral=True
            )
            return
        # Re-render the card in place when we can see it; else post the fixed card.
        embed = build_spot_embed(ev, await home_for(guild_key(interaction)))
        if interaction.message is not None:
            await interaction.response.edit_message(
                embed=embed,
                view=build_spot_view(ev["id"], int(ev.get("votes", 0))),
            )
        else:
            await interaction.response.send_message(
                embed=embed,
                view=build_spot_view(ev["id"], int(ev.get("votes", 0))),
            )


class EditButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:edit:(?P<eid>[^:]+)"):
    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="Edit",
                emoji="✏️",
                custom_id=f"spot:edit:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        ev = (await _events_by_id(guild_key(interaction))).get(self.event_id)
        if not ev:
            await interaction.response.send_message("⚠️ I can't find that spot anymore.", ephemeral=True)
            return
        await interaction.response.send_modal(
            EditSpotModal(self.event_id, ev.get("venue") or "", ev.get("theme") or ev.get("blurb") or "")
        )


class WentButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:went:(?P<eid>[^:]+)"):
    """'We went!' — two distinct confirmations make it an official night out."""

    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label="We went!",
                emoji="🎉",
                custom_id=f"spot:went:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{ADMIN_URL}/api/events/{self.event_id}/went",
                    params={"guild_id": guild_key(interaction)},
                    json={
                        "user_id": str(interaction.user.id),
                        "user_name": interaction.user.display_name,
                        "happened": True,
                    },
                    headers=tenant_headers(
                        guild_key(interaction), user_id=str(interaction.user.id)
                    ),
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception:
            await interaction.response.send_message(
                "⚠️ Couldn't record that — try again in a moment.", ephemeral=True
            )
            return

        if data.get("attended") and data.get("confirmations") == 2:
            # The moment it becomes official — celebrate in the channel.
            await interaction.response.send_message(
                f"🌃 **{data.get('venue') or 'That'} is officially in the books** — "
                f"night out **#{data.get('nights', '?')}** for this crew! 🥂"
            )
        else:
            await interaction.response.send_message(
                f"🎉 Logged! {data.get('confirmations', 1)}/2 confirmations — "
                "one more friend makes it official.",
                ephemeral=True,
            )


class NopeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:nope:(?P<eid>[^:]+)"):
    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="Didn't happen",
                emoji="😴",
                custom_id=f"spot:nope:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{ADMIN_URL}/api/events/{self.event_id}/went",
                    params={"guild_id": guild_key(interaction)},
                    json={"user_id": str(interaction.user.id), "happened": False},
                    headers=tenant_headers(
                        guild_key(interaction), user_id=str(interaction.user.id)
                    ),
                )
        except Exception:
            pass
        await interaction.response.edit_message(
            content="😴 No worries — the spot stays in the catalog for next time.",
            view=None,
        )


def build_went_view(event_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(WentButton(event_id))
    view.add_item(NopeButton(event_id))
    return view


class RetryButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:retry:(?P<url>.+)"):
    """Re-run a failed capture — transient IG walls often clear on a second try."""

    def __init__(self, url: str):
        self.url = url
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.primary,
                label="Retry",
                emoji="🔁",
                custom_id=f"spot:retry:{url}"[:100],
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["url"])

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        try:
            data = await capture_urls(
                [self.url], guild_key(interaction), str(interaction.user.id)
            )
            events = data.get("events", [])
        except (CaptureQueueFull, CaptureRateLimited, CaptureLost, CapturePollingFailed) as exc:
            await interaction.followup.send(f"⚠️ {exc}")
            return
        except CaptureFailed:
            await interaction.followup.send(
                "😵 That broke on our side again. Try later, or tell us with `/feedback bug`."
            )
            return
        except Exception:
            await interaction.followup.send(
                "⚠️ SpotBot's catalog still isn't answering — try again in a few minutes."
            )
            return
        if not events:
            await interaction.followup.send(
                failure_message(data, single=True, can_retry=False),
                view=build_failure_view(None),
            )
            return
        ev = events[0]
        await interaction.followup.send(
            embed=build_spot_embed(ev, await home_for(guild_key(interaction))),
            view=build_spot_view(ev["id"], int(ev.get("votes", 0))),
        )


class SpotModal(discord.ui.Modal, title="Add a spot"):
    """Manual entry — so a reel the pipeline can't read never wastes the paste."""

    venue = discord.ui.TextInput(label="Place name", max_length=100)
    vibe = discord.ui.TextInput(
        label="What's the vibe?",
        style=discord.TextStyle.paragraph,
        placeholder="late-night birria tacos, cash only, open til 2am",
        min_length=3,
        max_length=280,
    )
    link = discord.ui.TextInput(label="Link (optional)", required=False, max_length=200)

    def __init__(self, link: str = ""):
        super().__init__()
        if link:                       # "Add it anyway" on a not-a-place card: the reel is known
            self.link.default = link[:200]

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    f"{ADMIN_URL}/api/manual",
                    json={
                        "venue": str(self.venue),
                        "theme": str(self.vibe),
                        "source_url": str(self.link).strip(),
                        "guild_id": guild_key(interaction),
                    },
                    headers=tenant_headers(guild_key(interaction)),
                )
                resp.raise_for_status()
                ev = resp.json()
        except Exception:
            await interaction.followup.send("⚠️ Couldn't save that — try again in a moment.")
            return
        ev["sharer"] = interaction.user.display_name
        await interaction.followup.send(
            embed=build_spot_embed(ev, await home_for(guild_key(interaction))),
            view=build_spot_view(ev["id"], int(ev.get("votes", 0))),
        )


class ManualAddButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:manual:0"):
    def __init__(self):
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="Add manually",
                emoji="✍️",
                custom_id="spot:manual:0",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(SpotModal())


def build_failure_view(url: Optional[str]) -> discord.ui.View:
    """Attached to every failed capture: Retry (single-link pastes) + manual add."""
    view = discord.ui.View(timeout=None)
    if url and len(f"spot:retry:{url}") <= 100:   # custom_id hard limit
        view.add_item(RetryButton(url))
    view.add_item(ManualAddButton())
    return view


class AddSuggestionsButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"spot:suggest:(?P<eid>[^:]+)"
):
    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label="Add suggestions",
                emoji="✨",
                custom_id=f"spot:suggest:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        """Find spots similar to this one and post each as its own votable card."""
        await interaction.response.defer(thinking=True)
        guild = guild_key(interaction)
        query = await _event_query(self.event_id, guild)
        if not query:
            await interaction.followup.send("⚠️ I can't find that spot anymore.")
            return
        suggestions = await _suggest_events(
            interaction.channel_id, query, guild, exclude_id=self.event_id
        )
        if not suggestions:
            await interaction.followup.send(
                "No similar spots yet — paste a few more reels and try again!"
            )
            return
        await interaction.followup.send(
            f"✨ Added {len(suggestions)} similar spot"
            f"{'' if len(suggestions) == 1 else 's'} to vote on:"
        )
        home = await home_for(guild)
        for ev in suggestions:
            await interaction.followup.send(
                embed=build_spot_embed(ev, home),
                view=build_spot_view(ev["id"], ev.get("votes", 0)),
            )


class RemoveButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:remove:(?P<eid>[^:]+)"):
    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.danger,
                label="Remove",
                emoji="🗑️",
                custom_id=f"spot:remove:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        # In a server, only members who can manage messages may remove a shared spot.
        if interaction.guild is not None and not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message(
                "Only members who can manage messages may remove a spot.", ephemeral=True
            )
            return
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.delete(
                    f"{ADMIN_URL}/api/events/{self.event_id}",
                    params={"guild_id": guild_key(interaction)},
                    headers=tenant_headers(guild_key(interaction)),
                )
                resp.raise_for_status()
        except Exception:
            await interaction.response.send_message(
                "⚠️ Couldn't remove that spot — try again.", ephemeral=True
            )
            return
        await interaction.response.edit_message(content="🗑️ Removed from the catalog.", embed=None, view=None)


def build_spot_view(event_id: str, votes: int = 0) -> discord.ui.View:
    """The action rows on a spot card: vote up/down, suggest, edit, remove (a row holds 5),
    then "Not a place" on a second row."""
    view = discord.ui.View(timeout=None)
    view.add_item(VoteButton(event_id, 1, votes))
    view.add_item(VoteButton(event_id, -1))
    view.add_item(AddSuggestionsButton(event_id))
    view.add_item(EditButton(event_id))
    view.add_item(RemoveButton(event_id))
    view.add_item(NotAPlaceButton(event_id))
    return view


# ── "Not a place" reels ──────────────────────────────────────────────────────
# A reel that read fine but isn't somewhere to go gets a card saying what it's about (title,
# kind, summary from the admin app's gist) instead of a failure message, and goes in a quiet
# 💭 section at the bottom of /catalog. Mirrors src/ingestion/pipeline/summarizer.py::POST_KINDS
# — the reasons from the burner review, so every card is also a label for the detector.

NOT_A_PLACE = "💭"
GIST_KINDS = {
    "recipe": ("🍳", "Recipe"),
    "meme": ("😂", "Meme"),
    "game": ("🎮", "Game"),
    "music": ("🎵", "Music"),
    "ad": ("🛍️", "Ad"),
    "story": ("💬", "Story"),
}
_GIST_COLOR = 0x888780


def gist_kind(kind: Optional[str]) -> tuple[str, str]:
    return GIST_KINDS.get(str(kind or ""), GIST_KINDS["story"])


def build_gist_embed(gist: dict, url: Optional[str] = None, *, sharer: Optional[str] = None,
                     moved: bool = False) -> discord.Embed:
    """A not-a-place reel as a card: what it's about first, "not a place" last and small."""
    emoji, label = gist_kind(gist.get("kind"))
    link = url or gist.get("url") or None
    embed = discord.Embed(title=str(gist.get("title") or "A reel")[:256], color=_GIST_COLOR, url=link)
    tag = f"{emoji} {label}"      # no @poster: the card is about the reel, not the account
    parts = [tag, str(gist.get("summary") or "")[:900]]
    if link:
        parts.append(f"▶ [Watch the reel]({link})")
    embed.description = "\n\n".join(p for p in parts if p)
    if gist.get("image_url"):
        embed.set_thumbnail(url=gist["image_url"])
    footer = [f"{NOT_A_PLACE} Not a place" + (" · moved off the spot list" if moved else ", so it's under 💭 in /catalog")]
    if sharer:
        footer.append(f"shared by {sharer}")
    embed.set_footer(text=" · ".join(footer))
    return embed


def build_gist_view(gist: dict) -> discord.ui.View:
    """Under a not-a-place card: put a moved spot back, or add a pasted reel as a spot anyway."""
    view = discord.ui.View(timeout=None)
    if gist.get("moved") and gist.get("id"):
        view.add_item(MoveBackButton(gist["id"]))
    else:
        view.add_item(AddAnywayButton())
    return view


class NotAPlaceButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:nap:(?P<eid>[^:]+)"):
    def __init__(self, event_id: str):
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(style=discord.ButtonStyle.secondary, label="Not a place", emoji=NOT_A_PLACE,
                              custom_id=f"spot:nap:{event_id}", row=1)
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["eid"])

    async def callback(self, interaction: discord.Interaction):
        """Anyone can tap it — the card offers "Move it back", so a wrong tap costs nothing."""
        await interaction.response.defer()
        guild, user = guild_key(interaction), str(interaction.user.id)
        try:
            # Longer than the admin app's own Ollama timeout (90 s) for the write-up, so a slow
            # model doesn't report a failure for a move that then goes through.
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    f"{ADMIN_URL}/api/events/{self.event_id}/not-a-place",
                    params={"guild_id": guild}, json={"user_id": user},
                    headers=tenant_headers(guild, user_id=user),
                )
                resp.raise_for_status()
                gist = resp.json()
        except Exception:
            await interaction.followup.send("⚠️ Couldn't move that one — try again.", ephemeral=True)
            return
        gist["moved"] = True
        await interaction.edit_original_response(
            embed=build_gist_embed(gist, moved=True), view=build_gist_view(gist))


class MoveBackButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:back:(?P<gid>[0-9a-f]+)"):
    def __init__(self, gist_id: str):
        self.gist_id = gist_id
        super().__init__(
            discord.ui.Button(style=discord.ButtonStyle.secondary, label="Move it back", emoji="↩️",
                              custom_id=f"spot:back:{gist_id}")
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["gid"])

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()     # Discord wants an answer in 3 s; the restore can take longer
        guild, user = guild_key(interaction), str(interaction.user.id)
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{ADMIN_URL}/api/gists/{self.gist_id}/restore",
                    params={"guild_id": guild}, json={"user_id": user},
                    headers=tenant_headers(guild, user_id=user),
                )
                resp.raise_for_status()
                ev = resp.json()
        except Exception:
            await interaction.followup.send("⚠️ Couldn't move it back — try again.", ephemeral=True)
            return
        await interaction.edit_original_response(
            embed=build_spot_embed(ev, await home_for(guild)), view=build_spot_view(ev["id"], int(ev.get("votes", 0))))


class AddAnywayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"spot:anyway:0"):
    def __init__(self):
        super().__init__(
            discord.ui.Button(style=discord.ButtonStyle.secondary, label="Add it anyway", emoji="✍️",
                              custom_id="spot:anyway:0")
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        embeds = getattr(interaction.message, "embeds", None) or []
        await interaction.response.send_modal(SpotModal(link=(embeds[0].url or "") if embeds else ""))


def gist_lines(gists: list[dict], limit: int = 10) -> list[str]:
    """The quiet 💭 section of /catalog: one small grey line per reel (Discord's -# subtext)."""
    lines = [f"-# **{NOT_A_PLACE} Not a place** · saved so you know what they're about"]
    for g in gists[:limit]:
        emoji, _ = gist_kind(g.get("kind"))
        title = str(g.get("title") or "A reel")[:80]
        shown = f"[{title}]({g['url']})" if str(g.get("url", "")).startswith("http") else title
        lines.append(f"-# {emoji} {shown}" + (f" · @{g['author']}" if g.get("author") else ""))
    if len(gists) > limit:
        lines.append(f"-# …and {len(gists) - limit} more in `/browse` → 💭 not a place")
    return lines


CATALOG_ORDER = ("food_drink", "cafe_dessert", "nightlife", "live_music", "market_popup",
                 "outdoors", "community", "other")
CATEGORY_LABEL = {
    "food_drink": "Food & drink", "cafe_dessert": "Cafés & dessert", "nightlife": "Nightlife",
    "live_music": "Live music", "market_popup": "Markets & pop-ups", "outdoors": "Outdoors",
    "community": "Community", "other": "Other spots",
}


def catalog_text(events: list[dict], gists: list[dict]) -> str:
    """/catalog: spots grouped by category in a fixed order (empty ones hidden), top-voted first,
    then the not-a-place reels last, small and grey. A big catalog shows fewer per category
    (and fewer 💭 lines) so the message stays under Discord's 2000 characters."""
    for per_category, gist_limit in ((5, 10), (3, 5), (1, 3), (1, 0)):
        out = ["🏆 **Top spots**"]
        for cat in CATALOG_ORDER:
            here = sorted((e for e in events if (e.get("category") or "other") == cat),
                          key=lambda e: (-int(e.get("votes", 0)), str(e.get("venue") or "")))
            if not here:
                continue
            out.append(f"\n{emoji_for(cat)} **{CATEGORY_LABEL[cat]}**")
            for ev in here[:per_category]:
                when = _short_date(ev)
                out.append(f"{str(ev.get('venue') or 'Unknown spot')[:80]}" + (f" · {when}" if when else "")
                           + f" · {int(ev.get('votes', 0))} 👍")
            if len(here) > per_category:
                out.append(f"-# …{len(here) - per_category} more in `/browse`")
        if gists:
            out.append("")
            out.extend(gist_lines(gists, limit=gist_limit) if gist_limit else
                       [f"-# **{NOT_A_PLACE} Not a place** · {len(gists)} reels in `/browse` → 💭 not a place"])
        text = "\n".join(out)
        if len(text) <= 1990:
            return text
    return text[:1990]


# ── /browse filters (#35) ────────────────────────────────────────────────────
# A spot's "area" is the location text from the post itself ("Pine Ave, Long
# Beach, CA") — map coordinates are usually missing, so filtering by text is
# what works today. A spot "has a date" when the reel named one or the group
# locked it in.

_STATE_OR_ZIP = re.compile(r"^(?:[A-Za-z]{2}|[A-Za-z]{2}\s+\d{5}(?:-\d{4})?|\d{5}(?:-\d{4})?)$")
_COUNTRY = {"usa", "us", "united states", "united states of america"}


def area_parts(text: str) -> list[str]:
    """'123 Pine Ave, Long Beach, CA 90802' → ['Long Beach']: the comma pieces
    worth calling an area — no street addresses, state codes, zips or country."""
    parts = []
    for raw in str(text or "").split(","):
        part = " ".join(raw.split())
        if (part and not _STATE_OR_ZIP.match(part) and part.casefold() not in _COUNTRY
                and not any(ch.isdigit() for ch in part)):
            parts.append(part)
    return parts


def area_suggestions(events: list[dict], typed: str = "", limit: int = 25) -> list[str]:
    """Areas this server's spots are in, most spots first, matching what's typed
    so far — the /browse autocomplete, so nobody has to guess the spelling."""
    counts: dict[str, int] = {}
    shown: dict[str, str] = {}
    for ev in events:
        for part in {p.casefold(): p for p in area_parts(ev.get("area", ""))}.values():
            key = part.casefold()
            counts[key] = counts.get(key, 0) + 1
            shown.setdefault(key, part)
    typed = " ".join(str(typed or "").split()).casefold()
    ranked = sorted((k for k in counts if typed in k), key=lambda k: (-counts[k], k))
    return [shown[k][:100] for k in ranked[:limit]]


def has_date(ev: dict) -> bool:
    return bool(ev.get("start_epoch") or ev.get("locked_end_epoch")
                or ev.get("schedule") == "scheduled")


def filter_spots(events: list[dict], *, category: Optional[str] = None,
                 area: Optional[str] = None, dated: Optional[bool] = None) -> list[dict]:
    want_area = " ".join(str(area or "").split()).casefold()
    return [
        ev for ev in events
        if (not category or category == "all" or ev.get("category") == category)
        and (not want_area or want_area in " ".join(str(ev.get("area") or "").split()).casefold())
        and (dated is None or has_date(ev) == dated)
    ]


def _short_date(ev: dict) -> str:
    epoch = ev.get("start_epoch") or ev.get("locked_end_epoch")
    if not epoch:
        return ""
    when = datetime.fromtimestamp(int(epoch), ZoneInfo(BOT_TZ))
    return f"{when:%a %b} {when.day}"


# ── /browse pager ────────────────────────────────────────────────────────────


def _browse_page_count(total: int) -> int:
    return max(1, (total + BROWSE_PAGE_SIZE - 1) // BROWSE_PAGE_SIZE)


def build_browse_embed(events: list[dict], page: int, *, label: Optional[str] = None,
                       of_total: Optional[int] = None) -> discord.Embed:
    """One page of the catalog as a compact numbered list.

    /browse is a discovery surface, so a page is a scannable list rather than a
    stack of full cards — BROWSE_PAGE_SIZE per page, the ◀ ▶ pager does the rest.
    `of_total` is the whole catalog's size when filters narrowed it.
    """
    total = len(events)
    pages = _browse_page_count(total)
    page = max(0, min(page, pages - 1))
    start = page * BROWSE_PAGE_SIZE
    chunk = events[start : start + BROWSE_PAGE_SIZE]

    count = f"{total} of {of_total}" if of_total is not None and of_total != total else f"{total}"
    scope = f" — {label}" if label else " saved"
    embed = discord.Embed(
        title=f"📖 {count} spot{'s' if (of_total or total) != 1 else ''}{scope}",
        color=0x6EA8FE,
    )
    lines: list[str] = []
    for rank, ev in enumerate(chunk, start=start + 1):
        venue = ev.get("venue") or "Unknown spot"
        url = ev.get("source_url")
        linked = f"[{venue}]({url})" if url else f"**{venue}**"
        row = f"`{rank:>2}` {emoji_for(ev.get('category', 'other'))} {linked} · {int(ev.get('votes', 0))} 👍"
        where = area_parts(ev.get("area", ""))
        if where:
            row += f" · 📍 {where[-1][:28]}"
        when = _short_date(ev)
        if when:
            row += f" · 📅 {when}"
        note = ev.get("blurb") or ev.get("theme") or ""
        if note:
            note = " ".join(str(note).split())
            row += f"\n{note[:89] + '…' if len(note) > 90 else note}"
        lines.append(row)
    embed.description = "\n\n".join(lines) or "Nothing here yet — paste a reel!"
    embed.set_footer(text=f"Page {page + 1}/{pages} · sorted by 👍 · /share for the full web list")
    return embed


class BrowseView(discord.ui.View):
    """◀ ▶ pager for /browse. Transient — no cross-restart persistence needed,
    so it's a plain View (not a DynamicItem) that disables itself on timeout."""

    def __init__(self, events: list[dict], *, label: Optional[str] = None,
                 of_total: Optional[int] = None, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.events = events
        self.label = label
        self.of_total = of_total
        self.page = 0
        self.pages = _browse_page_count(len(events))
        self.message: Optional[discord.Message] = None
        self._sync()

    def _sync(self) -> None:
        self.prev_page.disabled = self.page <= 0
        self.next_page.disabled = self.page >= self.pages - 1

    def embed(self) -> discord.Embed:
        return build_browse_embed(self.events, self.page, label=self.label, of_total=self.of_total)

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        self.page = max(0, min(self.page + delta, self.pages - 1))
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    # Labels as well as arrows: an emoji-only button reads as "black left-pointing
    # triangle" to a screen reader (#37).
    @discord.ui.button(label="Previous", emoji="◀", style=discord.ButtonStyle.secondary)
    async def prev_page(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", emoji="▶", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._turn(interaction, +1)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


class GistBrowseView(discord.ui.View):
    """/browse → 💭 not a place: one full not-a-place card per page, with that reel's own
    button (Move it back, or Add it anyway) swapped in as the pages turn."""

    def __init__(self, gists: list[dict], *, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.gists = gists
        self.page = 0
        self.message: Optional[discord.Message] = None
        self._action: Optional[discord.ui.Item] = None
        self._sync()

    def _sync(self) -> None:
        self.prev_gist.disabled = self.page <= 0
        self.next_gist.disabled = self.page >= len(self.gists) - 1
        if self._action is not None:
            self.remove_item(self._action)
        gist = self.gists[self.page]
        self._action = MoveBackButton(gist["id"]) if gist.get("moved") else AddAnywayButton()
        self.add_item(self._action)

    def embed(self) -> discord.Embed:
        gist = self.gists[self.page]
        embed = build_gist_embed(gist, moved=bool(gist.get("moved")))
        embed.set_footer(text=f"{NOT_A_PLACE} Not a place · {self.page + 1}/{len(self.gists)}")
        return embed

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        self.page = max(0, min(self.page + delta, len(self.gists) - 1))
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Previous", emoji="◀", style=discord.ButtonStyle.secondary)
    async def prev_gist(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", emoji="▶", style=discord.ButtonStyle.secondary)
    async def next_gist(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._turn(interaction, +1)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


def register_dynamic_items(client: discord.Client) -> None:
    """Call once in on_ready so buttons keep working after a restart."""
    client.add_dynamic_items(
        VoteButton, AddSuggestionsButton, RemoveButton, LockInButton,
        RetryButton, ManualAddButton, WentButton, NopeButton, EditButton,
        NotAPlaceButton, MoveBackButton, AddAnywayButton,
    )


# ── helpers for the Add-suggestions button ───────────────────────────────────


async def _events_by_id(guild: str = "") -> dict:
    """Snapshot the guild's catalog as {event_id: event_dict} for enriching suggestions."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{ADMIN_URL}/api/events",
                params={"guild_id": guild},
                headers=tenant_headers(guild),
            )
            resp.raise_for_status()
            return {e["id"]: e for e in resp.json().get("events", []) if e.get("id")}
    except Exception:
        return {}


async def _event_query(event_id: str, guild: str = "") -> str:
    """Look an event up in the catalog and build a vibe query (venue + theme)."""
    ev = (await _events_by_id(guild)).get(event_id)
    if not ev:
        return ""
    return " ".join(p for p in (ev.get("venue"), ev.get("theme")) if p).strip()


async def _suggest_events(channel_id, message: str, guild: str = "", *, exclude_id: str = "", limit: int = 3) -> list[dict]:
    """Query similar spots and return them as catalog event dicts ready for cards.

    The recommender surfaces spots already in the catalog (their Chroma id is the
    content hash), so each suggestion reuses the live event — votes and all — and
    its buttons work immediately. The source card is excluded from its own results.
    """
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{RECOMMEND_URL}/recommend",
                json={
                    "channel_id": str(channel_id),
                    "message": message,
                    "mode": "command",
                    "guild_id": guild,
                },
                headers=tenant_headers(guild),
            )
            resp.raise_for_status()
            recs = resp.json().get("recommendations", [])
    except Exception:
        return []

    catalog = await _events_by_id(guild)
    out: list[dict] = []
    seen: set[str] = {exclude_id}
    for rec in recs:
        cid = rec.get("content_hash")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        ev = catalog.get(cid) or {
            "id": cid,
            "venue": rec.get("venue_name"),
            "category": rec.get("category"),
            "theme": rec.get("core_theme"),
            "source_url": rec.get("source_url"),
            "votes": 0,
        }
        if not ev.get("blurb"):          # empty blurb → let the embed fall back to theme
            ev.pop("blurb", None)
        out.append(ev)
        if len(out) >= limit:
            break
    return out
