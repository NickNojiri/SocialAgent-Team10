"""Use case 34: YouTube Shorts and live TikTok pages become the same spot card as a reel.

Offline: handmade page HTML shaped like what the live pages embed (no network).
"""

import json
from datetime import datetime, timezone

from src.ingestion.extractors.base import select_extractor
from src.ingestion.extractors.embedded_json import assigned_json, dig, script_json
from src.ingestion.extractors.tiktok import TikTokExtractor
from src.ingestion.extractors.youtube import YouTubeShortsExtractor
from src.ingestion.pipeline.validator import build_record
from src.ingestion.schemas.results import FetchStatus
from src.ingestion.schemas.snapshot import PageSnapshot
from src.ingestion.serving import link_policy

NOW = datetime.now(timezone.utc)
SHORT_URL = "https://www.youtube.com/shorts/aBc123XyZ_9"
TT_URL = "https://www.tiktok.com/@bitesoflb/video/7300000000000000000"


def shorts_html(details: dict, owner: str = "http://www.youtube.com/@bitesoflb") -> str:
    player = {"videoDetails": details,
              "microformat": {"playerMicroformatRenderer": {"ownerProfileUrl": owner}}}
    return ("<html><head><title>x</title></head><body><script>var ytInitialPlayerResponse = "
            + json.dumps(player) + ";var meta = document.createElement('meta');</script></body></html>")


def tiktok_html(item: dict, *, legacy: bool = False) -> str:
    if legacy:
        blob, sid = {"ItemModule": {item.get("id", "1"): item}}, "SIGI_STATE"
    else:
        blob = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": item}}}}
        sid = "__UNIVERSAL_DATA_FOR_REHYDRATION__"
    return f'<html><body><script id="{sid}" type="application/json">{json.dumps(blob)}</script></body></html>'


def snap(url, **overrides) -> PageSnapshot:
    defaults = dict(url=url, status=FetchStatus.OK, fetched_at=NOW)
    defaults.update(overrides)
    return PageSnapshot(**defaults)


# ── the JSON helpers ─────────────────────────────────────────────────────────

def test_embedded_json_helpers_find_and_fail_softly():
    html = 'x <script id="d" type="application/json">{"a": {"b": [1, 2]}}</script> var p = {"k": "}"}; y'
    assert dig(script_json(html, "d"), "a", "b", -1) == 2
    assert assigned_json(html, "p") == {"k": "}"}
    assert script_json(html, "missing") is None and assigned_json(html, "missing") is None
    assert script_json('<script id="d">{broken</script>', "d") is None
    assert script_json(None, "d") is None and dig({"a": 1}, "a", "b") is None


# ── YouTube Shorts ───────────────────────────────────────────────────────────

class TestShorts:
    def test_only_shorts_are_claimed(self):
        e = YouTubeShortsExtractor()
        assert e.claims(SHORT_URL)
        assert e.claims("https://m.youtube.com/shorts/aBc123XyZ_9")
        assert not e.claims("https://www.youtube.com/watch?v=aBc123XyZ_9")
        assert not e.claims("https://www.youtube.com/@bitesoflb")
        assert not e.claims("https://example.com/shorts/aBc123XyZ_9")
        assert select_extractor(SHORT_URL).name == "youtube"

    def test_embedded_player_data_is_preferred(self):
        raw = YouTubeShortsExtractor().extract(snap(
            SHORT_URL,
            html=shorts_html({"title": "Best birria in Long Beach 🌮",
                              "shortDescription": "Tried the birria at Casa Loma in Long Beach #birria #LBeats",
                              "author": "Bites of LB", "keywords": ["tacos"]}),
            meta={"og:title": "cut off - YouTube", "og:image": "https://i.ytimg.com/vi/x/hq.jpg"},
        ))
        assert raw.platform == "youtube" and raw.extractor == "youtube/0.1"
        assert raw.caption.startswith("Best birria in Long Beach") and "Casa Loma" in raw.caption
        assert raw.author_handle == "bitesoflb"                # from the @handle, not the display name
        assert raw.image_url == "https://i.ytimg.com/vi/x/hq.jpg"
        assert {"birria", "LBeats"} <= set(raw.hashtags)
        assert raw.video_url is None and raw.title is None

    def test_og_tags_are_the_fallback(self):
        raw = YouTubeShortsExtractor().extract(snap(SHORT_URL, html="<html></html>", meta={
            "og:title": "Late-night ramen at Ramen Hub - YouTube",
            "og:description": "open till 2am in Torrance",
        }))
        assert raw.caption == "Late-night ramen at Ramen Hub\nopen till 2am in Torrance"
        assert raw.author_handle is None

    def test_a_short_becomes_a_spot_card_end_to_end(self):
        raw = YouTubeShortsExtractor().extract(snap(SHORT_URL, html=shorts_html(
            {"title": "hidden birria spot", "shortDescription": "hidden birria spot at Casa Loma in Long Beach"})))
        record, reason = build_record(raw)
        assert reason is None
        assert record.provenance.platform == "youtube"
        assert record.venue_name == "Casa Loma"

    def test_link_policy_lets_shorts_through_and_refuses_full_videos(self):
        assert link_policy.refusal_reason(SHORT_URL) is None
        assert "Shorts" in link_policy.refusal_reason("https://www.youtube.com/watch?v=aBc123XyZ_9")


# ── live TikTok pages ────────────────────────────────────────────────────────

LIVE_ITEM = {
    "id": "7300000000000000000",
    "desc": "hidden birria spot in Long Beach 🌮 the consome is unreal #birria #LongBeachFood",
    "author": {"uniqueId": "bitesoflb", "nickname": "Bites of LB"},
    "video": {"cover": "https://p16.tiktokcdn.com/cover.jpg", "playAddr": "https://v16.tiktokcdn.com/v.mp4"},
    "poi": {"name": "Casa Loma", "address": "1234 Anaheim St", "city": "Long Beach"},
    "challenges": [{"title": "birria"}, {"title": "LongBeachFood"}],
}


class TestLiveTikTok:
    def test_live_page_data_wins_over_og_tags(self):
        raw = TikTokExtractor().extract(snap(TT_URL, html=tiktok_html(LIVE_ITEM), meta={
            "og:description": "228K Likes, 512 Comments. hidden birria spot in Lo… | TikTok",
            "og:image": "https://p16.tiktokcdn.com/og.jpg",
        }))
        assert raw.caption == LIVE_ITEM["desc"]                  # the whole caption, not the cut og: copy
        assert raw.author_handle == "bitesoflb"
        assert raw.venue_candidate == "Casa Loma"
        assert raw.location_text == "Casa Loma, 1234 Anaheim St, Long Beach"
        assert raw.hashtags == ["birria", "LongBeachFood"]
        assert raw.image_url == "https://p16.tiktokcdn.com/og.jpg"
        assert raw.video_url == "https://v16.tiktokcdn.com/v.mp4"

    def test_older_sigi_state_pages_also_read(self):
        legacy = dict(LIVE_ITEM, author="bitesoflb", poi=None)
        raw = TikTokExtractor().extract(snap(TT_URL, html=tiktok_html(legacy, legacy=True)))
        assert raw.caption == LIVE_ITEM["desc"] and raw.author_handle == "bitesoflb"
        assert raw.venue_candidate is None and raw.image_url == "https://p16.tiktokcdn.com/cover.jpg"

    def test_no_embedded_data_falls_back_to_og_tags(self):
        raw = TikTokExtractor().extract(snap(TT_URL, html="<html><body>nothing</body></html>",
                                             meta={"og:description": "birria at Casa Loma | TikTok"}))
        assert raw.caption == "birria at Casa Loma" and raw.venue_candidate is None

    def test_a_live_tiktok_becomes_a_spot_card_end_to_end(self):
        raw = TikTokExtractor().extract(snap(TT_URL, html=tiktok_html(LIVE_ITEM)))
        record, reason = build_record(raw)
        assert reason is None
        assert record.provenance.platform == "tiktok"
        assert record.venue_name == "Casa Loma"                  # from the place tag
