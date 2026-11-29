"""YouTube Shorts adapter — the third capture source (use case 34, Track A #33).

Only Shorts are claimed: a full-length video is a different kind of post and
link_policy refuses it before fetch. A logged-out Shorts page carries:

- og:title / og:description / og:image (the description cut short), and
- ytInitialPlayerResponse, a JSON object in a script, whose videoDetails holds the
  full description (shortDescription), the title and the channel name, and whose
  microformat holds the channel's @handle.

The embedded JSON is preferred; og: tags are the fallback. No video URL is taken:
YouTube's stream URLs are signed per session, so Shorts skip transcription and are
read from their text, like a photo post.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from src.ingestion.extractors.base import HASHTAG_RE, MENTION_RE
from src.ingestion.extractors.embedded_json import assigned_json, dig, text
from src.ingestion.schemas.snapshot import PageSnapshot, RawPostSnapshot

_HOSTS = ("youtube.com", "m.youtube.com")
_SHORTS_PATH = re.compile(r"^/shorts/[A-Za-z0-9_-]{6,}")
_HANDLE_IN_URL = re.compile(r"/@([\w.-]+)")
_SUFFIX = re.compile(r"\s*[-|]\s*YouTube\s*$", re.IGNORECASE)


class YouTubeShortsExtractor:
    name = "youtube"
    version = "0.1"

    def claims(self, url: str) -> bool:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        return host in _HOSTS and bool(_SHORTS_PATH.match(parsed.path))

    def extract(self, snapshot: PageSnapshot) -> RawPostSnapshot:
        player = assigned_json(snapshot.html, "ytInitialPlayerResponse") or {}
        details = dig(player, "videoDetails") or {}
        micro = dig(player, "microformat", "playerMicroformatRenderer") or {}

        title = text(details.get("title")) or text(_SUFFIX.sub("", snapshot.meta.get("og:title") or ""))
        description = (text(details.get("shortDescription"))
                       or text(snapshot.meta.get("og:description")))

        handle_match = _HANDLE_IN_URL.search(text(micro.get("ownerProfileUrl")) or "")
        author = handle_match.group(1) if handle_match else text(details.get("author"))

        # A Short's title is usually its caption's first line, so the two together are
        # the caption; the description alone often repeats it.
        caption = description
        if title and (not description or title.lower() not in description.lower()):
            caption = f"{title}\n{description}" if description else title
        text_pool = " ".join(filter(None, [caption, " ".join(details.get("keywords") or [])]))

        return RawPostSnapshot(
            source_url=snapshot.url,
            platform="youtube",
            extractor=f"{self.name}/{self.version}",
            fetched_at=snapshot.fetched_at,
            caption=caption,
            title=None,          # the title is already in the caption; it isn't a venue
            description=None,
            author_handle=author,
            image_url=(snapshot.meta.get("og:image")
                       or text(dig(details, "thumbnail", "thumbnails", -1, "url"))),
            hashtags=HASHTAG_RE.findall(text_pool),
            mentions=MENTION_RE.findall(caption or ""),
            video_url=None,
        )
