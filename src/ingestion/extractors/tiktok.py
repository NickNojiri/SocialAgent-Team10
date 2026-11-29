"""TikTok public video adapter — logged-out og: tags, mirroring the IG adapter.

TikTok's logged-out video page carries the caption in og:description (often
with a " | TikTok" suffix or a stats preamble) and the author in og:title
("name on TikTok" or "name (@handle) | TikTok"). Like Instagram, walls are an
expected outcome upstream, never worked around.

A live page also embeds the post's own record in a hydration script (use case 34);
when it's there it wins, since it has the whole caption and the place tag ("poi").
"""

import re
from urllib.parse import urlparse

from src.ingestion.extractors.base import HASHTAG_RE, MENTION_RE
from src.ingestion.extractors.embedded_json import dig, script_json, text
from src.ingestion.schemas.snapshot import PageSnapshot, RawPostSnapshot, TextRole

_VIDEO_PATH = re.compile(r"^/(@[\w.]+/video/\d+|t/[\w]+|v/\d+)")
_SHORT_HOSTS = ("vm.tiktok.com", "vt.tiktok.com")
_ON_TIKTOK = re.compile(r"\bon TikTok\b|\|\s*TikTok\s*$", re.IGNORECASE)
_HANDLE_IN_URL = re.compile(r"/@([\w.]+)/")
_HANDLE_IN_TITLE = re.compile(r"@([\w.]+)")
# "123.4K Likes, 512 Comments. caption text" stats preamble some pages emit.
_STATS_PREAMBLE = re.compile(r"^[\d.,KMB]+\s+Likes?,\s*[\d.,KMB]+\s+Comments?\.\s*", re.IGNORECASE)


def _embedded_item(html):
    """The video's own record from a live page's hydration script, or None.

    Current pages: __UNIVERSAL_DATA_FOR_REHYDRATION__ →
    __DEFAULT_SCOPE__["webapp.video-detail"].itemInfo.itemStruct. Older pages:
    SIGI_STATE → ItemModule[<video id>]. Both hold desc, author, video and poi.
    """
    universal = script_json(html, "__UNIVERSAL_DATA_FOR_REHYDRATION__")
    item = dig(universal, "__DEFAULT_SCOPE__", "webapp.video-detail", "itemInfo", "itemStruct")
    if isinstance(item, dict) and item.get("desc") is not None:
        return item
    modules = dig(script_json(html, "SIGI_STATE"), "ItemModule")
    if isinstance(modules, dict):
        for item in modules.values():
            if isinstance(item, dict) and item.get("desc") is not None:
                return item
    return None


class TikTokExtractor:
    name = "tiktok"
    version = "0.1"

    def claims(self, url: str) -> bool:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        if host in _SHORT_HOSTS:
            return True   # share short-links redirect to a video
        return host == "tiktok.com" and bool(_VIDEO_PATH.match(parsed.path))

    def extract(self, snapshot: PageSnapshot) -> RawPostSnapshot:
        live = _embedded_item(snapshot.html)
        if live:
            return self._from_item(snapshot, live)
        return self._from_og_tags(snapshot)

    def _from_item(self, snapshot: PageSnapshot, item: dict) -> RawPostSnapshot:
        """A live page (use case 34): the full post from the page's own data, which
        holds the whole caption and the place tag the og: tags leave out."""
        caption = text(item.get("desc"))
        author = item.get("author")
        handle = text(author.get("uniqueId")) if isinstance(author, dict) else text(author)
        if not handle:
            url_match = _HANDLE_IN_URL.search(snapshot.final_url or snapshot.url)
            handle = url_match.group(1) if url_match else None
        poi = item.get("poi") if isinstance(item.get("poi"), dict) else {}
        place = text(poi.get("name"))
        where = ", ".join(filter(None, (text(poi.get(k)) for k in ("address", "city"))))
        tags = [text(c.get("title")) for c in item.get("challenges") or [] if isinstance(c, dict)]
        return RawPostSnapshot(
            source_url=snapshot.url,
            platform="tiktok",
            extractor=f"{self.name}/{self.version}",
            fetched_at=snapshot.fetched_at,
            caption=caption,
            title=None,
            description=None,
            author_handle=handle,
            image_url=(snapshot.meta.get("og:image") or text(dig(item, "video", "cover"))
                       or text(dig(item, "video", "originCover"))),
            location_text=", ".join(filter(None, (place, where))) or None,
            venue_candidate=place,
            hashtags=[t for t in tags if t] or HASHTAG_RE.findall(caption or ""),
            mentions=MENTION_RE.findall(caption or ""),
            video_url=(text(dig(item, "video", "playAddr")) or text(dig(item, "video", "downloadAddr"))
                       or snapshot.meta.get("og:video")),
        )

    def _from_og_tags(self, snapshot: PageSnapshot) -> RawPostSnapshot:
        caption = snapshot.first_text(TextRole.CAPTION)

        og_description = snapshot.meta.get("og:description") or ""
        if not caption and og_description:
            cleaned = _STATS_PREAMBLE.sub("", og_description)
            cleaned = _ON_TIKTOK.sub("", cleaned).strip(" |")
            caption = cleaned or None

        og_title = snapshot.meta.get("og:title") or ""
        title_match = _HANDLE_IN_TITLE.search(og_title)
        url_match = _HANDLE_IN_URL.search(snapshot.final_url or snapshot.url)
        author = (title_match or url_match).group(1) if (title_match or url_match) else None

        # "name on TikTok" is author boilerplate, not a venue title.
        title = og_title or None
        if title and _ON_TIKTOK.search(title):
            title = None

        text_pool = " ".join(filter(None, [caption, og_title]))

        return RawPostSnapshot(
            source_url=snapshot.url,
            platform="tiktok",
            extractor=f"{self.name}/{self.version}",
            fetched_at=snapshot.fetched_at,
            caption=caption,
            title=title,
            description=None,   # og:description is the caption's noisy wrapper
            author_handle=author,
            image_url=snapshot.meta.get("og:image") or snapshot.meta.get("og:image:url"),
            location_text=snapshot.first_text(TextRole.LOCATION_TAG),
            hashtags=HASHTAG_RE.findall(text_pool),
            mentions=MENTION_RE.findall(caption or ""),
            video_url=snapshot.meta.get("og:video") or snapshot.meta.get("og:video:secure_url"),
        )
