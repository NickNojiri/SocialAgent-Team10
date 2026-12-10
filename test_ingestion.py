"""Unit + offline integration tests for the Phase 1 ingestion engine.

Run:  .venv\\Scripts\\python -m pytest test_ingestion.py -v

Offline by design: schema/extractor tests build snapshots by hand; the
Playwright tests navigate local fixture files (allow_file_urls) — no network.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from src.ingestion.config import IngestionSettings
from src.ingestion.browser.session_manager import SocialSessionManager
from src.ingestion.extractors.base import select_extractor
from src.ingestion.extractors.generic import GenericExtractor
from src.ingestion.extractors.instagram import InstagramExtractor
from src.ingestion.pipeline.geo_enricher import GeoEnricher
from src.ingestion.pipeline.llm_extractor import LlmFieldExtractor
from src.ingestion.pipeline.normalizer import build_llm_payload, normalize
from src.ingestion.pipeline.temporal_resolver import TemporalResolver
from src.ingestion.pipeline.validator import build_record
from src.ingestion.schemas.extraction import CategoryLiteral, LlmExtraction
from src.ingestion.schemas.inspiration import (
    EventCategory,
    EventInspiration,
    EventSchedule,
    GeoContext,
    GeoResolution,
    GeoSource,
    ScheduleStatus,
    SourceProvenance,
    content_hash,
)
from src.logic.parser import TimeParser
from src.ingestion.pipeline.orchestrator import IngestionPipeline, RunReport, result_line
from src.ingestion.schemas.results import FetchStatus
from src.ingestion.schemas.snapshot import (
    PageSnapshot,
    RawPostSnapshot,
    TextComponent,
    TextRole,
)

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime.now(timezone.utc)

IG_URL = "https://www.instagram.com/p/TEST123/"
IG_CAPTION = (
    "Late-night birria tacos pop-up at Casa Loma 📍 4th St, Long Beach — "
    "this Friday 8pm! #birria #LongBeachFood #tacos"
)
IG_OG_TITLE = "Bites of LB (@bitesoflb) • Instagram photos and videos"
IG_OG_DESCRIPTION = (
    f'120 likes, 8 comments - bitesoflb on June 5, 2026: "{IG_CAPTION}"'
)


def make_snapshot(**overrides) -> PageSnapshot:
    defaults = dict(url=IG_URL, status=FetchStatus.OK, fetched_at=NOW)
    defaults.update(overrides)
    return PageSnapshot(**defaults)


def make_provenance(**overrides) -> SourceProvenance:
    defaults = dict(
        source_url="https://www.instagram.com/p/TEST123/",
        platform="instagram",
        fetched_at=NOW,
        content_hash=content_hash("anything"),
        extractor="instagram/0.1",
    )
    defaults.update(overrides)
    return SourceProvenance(**defaults)


def make_record_kwargs(**overrides) -> dict:
    defaults = dict(
        venue_name="Casa Loma",
        core_theme="Late-night birria tacos pop-up",
        category=EventCategory.FOOD_DRINK,
        geo=GeoContext(),
        provenance=make_provenance(),
    )
    defaults.update(overrides)
    return defaults


# ── EventInspiration schema ─────────────────────────────────────────────────


class TestEventInspirationSchema:
    def test_valid_record(self):
        record = EventInspiration(**make_record_kwargs())
        assert record.venue_name == "Casa Loma"
        assert record.record_id is not None

    def test_empty_venue_rejected(self):
        with pytest.raises(ValidationError):
            EventInspiration(**make_record_kwargs(venue_name="  "))

    def test_boilerplate_venue_rejected(self):
        with pytest.raises(ValidationError, match="boilerplate"):
            EventInspiration(**make_record_kwargs(venue_name="Instagram"))

    def test_short_theme_rejected(self):
        with pytest.raises(ValidationError):
            EventInspiration(**make_record_kwargs(core_theme="ok"))

    def test_lat_out_of_range_rejected(self):
        with pytest.raises(ValidationError):
            GeoContext(lat=123.0, lng=0.0)

    def test_hashtags_normalized_and_deduped(self):
        record = EventInspiration(
            **make_record_kwargs(),
            hashtags=["#Tacos", "tacos", "#LongBeachFood", ""],
        )
        assert record.hashtags == ["tacos", "longbeachfood"]

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            EventInspiration(**make_record_kwargs(), surprise_field="nope")


# ── Extractors ──────────────────────────────────────────────────────────────


class TestInstagramExtractor:
    def test_claims_post_and_reel_urls(self):
        extractor = InstagramExtractor()
        assert extractor.claims("https://www.instagram.com/p/ABC123/")
        assert extractor.claims("https://instagram.com/reel/XYZ12/")
        assert not extractor.claims("https://www.instagram.com/someuser/")
        assert not extractor.claims("https://example.com/p/ABC123/")

    def test_extract_from_og_tags(self):
        snapshot = make_snapshot(
            meta={"og:title": IG_OG_TITLE, "og:description": IG_OG_DESCRIPTION}
        )
        raw = InstagramExtractor().extract(snapshot)
        assert raw.caption == IG_CAPTION
        assert raw.description is None
        assert raw.author_handle == "bitesoflb"
        assert set(raw.hashtags) >= {"birria", "LongBeachFood", "tacos"}
        assert raw.platform == "instagram"

    def test_og_image_becomes_image_url(self):
        snapshot = make_snapshot(
            meta={"og:description": IG_OG_DESCRIPTION, "og:image": "https://cdn.ig/thumb.jpg"}
        )
        assert InstagramExtractor().extract(snapshot).image_url == "https://cdn.ig/thumb.jpg"
        assert InstagramExtractor().extract(make_snapshot(meta={})).image_url is None

    def test_og_description_with_trailing_period_strips_wrapper(self):
        snapshot = make_snapshot(
            meta={
                "og:description": (
                    '120 likes, 8 comments - bitesoflb on June 5, 2026: '
                    '"Birria pop-up at Casa Loma". '
                )
            }
        )
        raw = InstagramExtractor().extract(snapshot)
        assert raw.caption == "Birria pop-up at Casa Loma"

    def test_author_instagram_title_is_not_venue_title(self):
        snapshot = make_snapshot(meta={"og:title": 'Adrian on Instagram: "new cafe at @x"'})
        raw = InstagramExtractor().extract(snapshot)
        assert raw.title is None

    def test_description_wrapper_is_never_forwarded(self):
        snapshot = make_snapshot(meta={"og:description": IG_OG_DESCRIPTION})
        raw = InstagramExtractor().extract(snapshot)
        assert raw.description is None

    def test_truncated_og_description_strips_preamble(self):
        snapshot = make_snapshot(
            meta={
                "og:description": (
                    '4,049 likes, 21 comments - eatwithadrian on June 5, 2026: '
                    '"new valorant pop-up'
                )
            }
        )
        raw = InstagramExtractor().extract(snapshot)
        assert raw.caption == "new valorant pop-up"

    def test_rendered_caption_preferred_over_og_excerpt(self):
        snapshot = make_snapshot(
            meta={"og:description": IG_OG_DESCRIPTION},
            components=[TextComponent(role=TextRole.CAPTION, text="rendered caption")],
        )
        raw = InstagramExtractor().extract(snapshot)
        assert raw.caption == "rendered caption"

    def test_unparseable_og_description_kept_verbatim(self):
        snapshot = make_snapshot(meta={"og:description": "a brand new format"})
        raw = InstagramExtractor().extract(snapshot)
        assert raw.caption == "a brand new format"


class TestGenericExtractor:
    def test_jsonld_event(self):
        snapshot = make_snapshot(
            url="https://example.com/events/jazz-night",
            jsonld=[
                {
                    "@type": "Event",
                    "name": "Live Jazz Night",
                    "description": "An evening of live jazz in downtown Long Beach.",
                    "startDate": "2026-06-19T20:00:00-07:00",
                    "location": {
                        "@type": "Place",
                        "name": "The Harbor House",
                        "address": {
                            "streetAddress": "411 Shoreline Dr",
                            "addressLocality": "Long Beach",
                            "addressRegion": "CA",
                        },
                        "geo": {"latitude": 33.7626, "longitude": -118.1955},
                    },
                }
            ],
        )
        raw = GenericExtractor().extract(snapshot)
        assert raw.venue_candidate == "The Harbor House"
        assert raw.location_text == "411 Shoreline Dr, Long Beach, CA"
        assert raw.lat == pytest.approx(33.7626)
        assert raw.lng == pytest.approx(-118.1955)
        assert raw.start_date_raw == "2026-06-19T20:00:00-07:00"

    def test_select_extractor_routing(self):
        assert isinstance(select_extractor(IG_URL), InstagramExtractor)
        assert isinstance(select_extractor("https://example.com/x"), GenericExtractor)


# ── Normalizer ──────────────────────────────────────────────────────────────


def make_raw(**overrides) -> RawPostSnapshot:
    defaults = dict(
        source_url=IG_URL,
        platform="instagram",
        extractor="instagram/0.1",
        fetched_at=NOW,
    )
    defaults.update(overrides)
    return RawPostSnapshot(**defaults)


class TestNormalizer:
    def test_venue_from_at_pattern(self):
        candidates = normalize(make_raw(caption=IG_CAPTION))
        assert candidates["venue_name"] == "Casa Loma"

    def test_pin_line_becomes_caption_geo(self):
        candidates = normalize(make_raw(caption=IG_CAPTION))
        geo = candidates["geo"]
        assert geo.source is GeoSource.CAPTION_TEXT
        assert geo.raw_location_text == "4th St, Long Beach"
        assert "Long Beach" in geo.place_names

    def test_platform_location_outranks_caption(self):
        candidates = normalize(
            make_raw(caption=IG_CAPTION, location_text="Long Beach, California")
        )
        assert candidates["geo"].source is GeoSource.PLATFORM_LOCATION_TAG
        assert candidates["geo"].confidence == pytest.approx(0.9)

    def test_chrome_word_location_tag_is_ignored(self):
        # Regression: IG's footer "Locations" link leaked in as location_text and
        # became venue_name + a bogus 0.9-confidence geo on 12/18 live catalog rows.
        candidates = normalize(make_raw(caption="great tacos, go try them", location_text="Locations"))
        assert candidates["geo"].source is not GeoSource.PLATFORM_LOCATION_TAG
        assert candidates["geo"].raw_location_text != "Locations"
        assert candidates["venue_name"] != "Locations"

    def test_looks_vague_gates_product_and_music_posts(self):
        ad = make_raw(caption="When the first sip of Red Bull® Dragonberry Energizer hits.")
        assert normalize(ad)["is_vague"] is True
        music = make_raw(caption="worth it", hashtags=["newmusic", "housemusic", "edm"])
        assert normalize(music)["is_vague"] is True
        # A real venue post is never gated.
        assert normalize(make_raw(caption=IG_CAPTION))["is_vague"] is False

    def test_category_keywords(self):
        assert normalize(make_raw(caption="best matcha latte in town"))["category"] is EventCategory.CAFE_DESSERT
        assert normalize(make_raw(caption="Friday jazz concert on the pier"))["category"] is EventCategory.LIVE_MUSIC
        assert normalize(make_raw(caption=IG_CAPTION))["category"] is EventCategory.MARKET_POPUP
        assert normalize(make_raw(caption="something entirely unrelated"))["category"] is EventCategory.OTHER

    def test_time_mentions_collected(self):
        times = normalize(make_raw(caption=IG_CAPTION))["candidate_times"]
        assert any("friday" in t.lower() for t in times)
        assert any("8pm" in t.lower() for t in times)

    def test_heuristic_venue_truncated(self):
        long_venue = "A" * 200
        candidates = normalize(make_raw(caption=f"at {long_venue}"))
        assert len(candidates["venue_name"]) == 110
        assert candidates["venue_name"] == long_venue[:110]

    def test_image_url_passthrough_is_http_only(self):
        good = normalize(make_raw(caption=IG_CAPTION, image_url="https://cdn.ig/t.jpg"))
        assert good["image_url"] == "https://cdn.ig/t.jpg"
        assert normalize(make_raw(caption=IG_CAPTION, image_url="blob:notaurl"))["image_url"] is None
        assert normalize(make_raw(caption=IG_CAPTION))["image_url"] is None

    def test_frame_text_feeds_payload_and_heuristics(self):
        raw = make_raw(caption="at Casa Loma tonight", frame_text="best matcha latte in town")
        payload = build_llm_payload(raw)
        assert payload["on_screen_text"] == "best matcha latte in town"
        # burned-in text participates in categorization like any other text
        assert normalize(raw)["category"] is EventCategory.CAFE_DESSERT


# ── Validator pipeline ──────────────────────────────────────────────────────


class TestValidatorPipeline:
    def test_instagram_snapshot_end_to_end(self):
        snapshot = make_snapshot(
            meta={"og:title": IG_OG_TITLE, "og:description": IG_OG_DESCRIPTION}
        )
        extractor = select_extractor(snapshot.url)
        record, reason = build_record(extractor.extract(snapshot))
        assert reason is None
        assert record.venue_name == "Casa Loma"
        assert record.category is EventCategory.MARKET_POPUP
        assert record.hashtags == ["birria", "longbeachfood", "tacos"]
        assert record.geo.source is GeoSource.CAPTION_TEXT
        assert record.provenance.platform == "instagram"
        assert len(record.provenance.content_hash) == 64

    def test_empty_page_rejected_with_reason(self):
        record, reason = build_record(make_raw())
        assert record is None
        assert "no human-readable text" in reason


# ── Offline Playwright integration (file:// fixtures, no network) ──────────


def offline_settings() -> IngestionSettings:
    return IngestionSettings(
        allow_file_urls=True,
        per_domain_delay_s=0,
        settle_timeout_ms=2_000,
    )


@pytest.mark.asyncio
async def test_fetch_jsonld_fixture_end_to_end():
    fixture_url = (FIXTURES / "jsonld_event.html").resolve().as_uri()
    async with SocialSessionManager(offline_settings()) as session:
        snapshot = await session.fetch(fixture_url)

    assert snapshot.status is FetchStatus.OK
    assert snapshot.meta.get("og:title") == "Live Jazz Night at The Harbor House"
    assert snapshot.jsonld, "JSON-LD block should have been parsed"
    assert any(c.role is TextRole.TITLE for c in snapshot.components)

    record, reason = build_record(GenericExtractor().extract(snapshot))
    assert reason is None
    assert record.venue_name == "The Harbor House"
    assert record.category is EventCategory.LIVE_MUSIC
    assert record.geo.lat == pytest.approx(33.7626)
    assert record.geo.source is GeoSource.PLATFORM_LOCATION_TAG
    assert "2026-06-19T20:00:00-07:00" in record.candidate_times


@pytest.mark.asyncio
async def test_fetch_instagram_fixture_through_dynamic_render():
    fixture_url = (FIXTURES / "instagram_post.html").resolve().as_uri()
    async with SocialSessionManager(offline_settings()) as session:
        snapshot = await session.fetch(fixture_url)

    assert snapshot.status is FetchStatus.OK
    assert "birria" in (snapshot.meta.get("og:description") or "")

    record, reason = build_record(InstagramExtractor().extract(snapshot))
    assert reason is None
    assert record.venue_name == "Casa Loma"
    assert record.provenance.platform == "instagram"


@pytest.mark.asyncio
async def test_non_http_url_rejected_without_navigation():
    settings = IngestionSettings(per_domain_delay_s=0)  # allow_file_urls stays False
    async with SocialSessionManager(settings) as session:
        snapshot = await session.fetch("file:///C:/anything.html")
    assert snapshot.status is FetchStatus.ERROR


# ════════════════════════════════════════════════════════════════════════════
# Phase 2 — LLM extraction layer
# ════════════════════════════════════════════════════════════════════════════


class FakeTransport:
    """Stand-in for the Ollama call. Yields canned responses; records each call.

    A response may be a str (returned) or an Exception (raised, simulating a
    connection/timeout error).
    """

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    def __call__(self, messages, format_schema):
        self.calls.append(messages)
        if not self.responses:
            raise AssertionError("FakeTransport called more times than expected")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_extractor(*responses, **settings_overrides) -> LlmFieldExtractor:
    settings = IngestionSettings(**settings_overrides)
    return LlmFieldExtractor(settings, transport=FakeTransport(*responses))


# Payload the IG fixture would produce — used as the grounding text for cross-checks.
IG_PAYLOAD = {
    "platform": "instagram",
    "caption": IG_CAPTION,
    "hashtags": ["birria", "LongBeachFood", "tacos"],
}


def good_extraction_json(**overrides) -> str:
    data = {
        "venue_name": "Casa Loma",
        "core_theme": "Late-night birria tacos pop-up",
        "category": "market_popup",
        "raw_location_text": "4th St, Long Beach",
        "place_names": ["Long Beach"],
        "candidate_times": ["this Friday", "8pm"],
        "is_vague": False,
    }
    data.update(overrides)
    import json as _json

    return _json.dumps(data)


class TestExtractionSchema:
    def test_category_literal_matches_enum(self):
        # Drift guard: the LLM's allowed categories must equal EventCategory's values.
        assert set(CategoryLiteral) == {c.value for c in EventCategory}

    def test_format_schema_constrains_category_to_enum(self):
        schema = LlmExtraction.ollama_format_schema()
        assert schema["properties"]["category"] == {"enum": list(CategoryLiteral)}

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            LlmExtraction.model_validate({"category": "other", "surprise": 1})


class TestBuildLlmPayload:
    def test_strips_urls_and_caps_caption(self):
        long_caption = "Visit https://example.com/x now! " + ("y" * 2000)
        payload = build_llm_payload(make_raw(caption=long_caption))
        assert "http" not in payload["caption"]
        assert len(payload["caption"]) <= 1500

    def test_drops_description_equal_to_caption(self):
        payload = build_llm_payload(make_raw(caption="same text", description="same text"))
        assert "og_description" not in payload

    def test_caps_hashtags_and_includes_today(self):
        payload = build_llm_payload(
            make_raw(caption="x", hashtags=[f"t{i}" for i in range(40)])
        )
        assert len(payload["hashtags"]) == 15
        assert payload["today_date"] == NOW.date().isoformat()


class TestLlmExtractorLadder:
    def test_happy_path_returns_extraction(self):
        extractor = make_extractor(good_extraction_json())
        result = extractor.extract(IG_PAYLOAD)
        assert result.venue_name == "Casa Loma"
        assert result.category == "market_popup"
        assert len(extractor.transport.calls) == 1

    def test_repairs_fenced_json_without_extra_call(self):
        fenced = "```json\n" + good_extraction_json() + "\n```"
        extractor = make_extractor(fenced)
        result = extractor.extract(IG_PAYLOAD)
        assert result is not None and result.venue_name == "Casa Loma"
        assert len(extractor.transport.calls) == 1  # repaired locally, no re-prompt

    def test_corrective_reprompt_then_success(self):
        bad = '{"category": 12345}'  # category must be a string enum value
        extractor = make_extractor(bad, good_extraction_json())
        result = extractor.extract(IG_PAYLOAD)
        assert result is not None and result.venue_name == "Casa Loma"
        assert len(extractor.transport.calls) == 2  # one corrective retry happened

    def test_exhausted_retries_returns_none(self):
        extractor = make_extractor("not json at all", "still not json")
        assert extractor.extract(IG_PAYLOAD) is None
        assert len(extractor.transport.calls) == 2  # max_retries=1 → 2 attempts

    def test_transport_error_falls_back_immediately(self):
        extractor = make_extractor(httpx.ConnectError("ollama down"))
        assert extractor.extract(IG_PAYLOAD) is None
        assert len(extractor.transport.calls) == 1  # no retry on transport failure

    def test_hallucinated_fields_are_stripped(self):
        hallucinated = good_extraction_json(
            venue_name="Nonexistent Bistro",         # not in the payload text
            raw_location_text="Paris, France",        # not in the payload text
            place_names=["Long Beach", "Atlantis"],   # only Long Beach is grounded
        )
        result = make_extractor(hallucinated).extract(IG_PAYLOAD)
        assert result.venue_name is None
        assert result.raw_location_text is None
        assert result.place_names == ["Long Beach"]

    def test_collapsed_alphanumeric_venue_grounding(self):
        extractor = make_extractor()
        payload_text = "new drinks and pastries from @abouttimecafe this weekend"

        grounded = extractor._strip_hallucinations(
            LlmExtraction(venue_name="About Time Cafe"), payload_text
        )
        ungrounded = extractor._strip_hallucinations(
            LlmExtraction(venue_name="Totally Fake Place"), payload_text
        )

        assert grounded.venue_name == "About Time Cafe"
        assert ungrounded.venue_name is None

    def test_near_match_grounds_a_misheard_venue(self):
        # Whisper dropped a letter; the name is still the place the video talks about.
        extractor = make_extractor()
        payload_text = "so we stopped at mutsu lov for lunch and the omakase was insane"
        kept = extractor._strip_hallucinations(LlmExtraction(venue_name="Mutsu Love"), payload_text)
        assert kept.venue_name == "Mutsu Love"

    def test_near_match_still_rejects_invented_and_short_names(self):
        extractor = make_extractor()
        payload_text = "so we stopped at mutsu lov for lunch and the omakase was insane " * 20
        invented = extractor._strip_hallucinations(LlmExtraction(venue_name="Totally Fake Place"), payload_text)
        cousin = extractor._strip_hallucinations(LlmExtraction(venue_name="Mutsu Kitchen"), payload_text)
        short = extractor._strip_hallucinations(LlmExtraction(venue_name="Muts"), "we went to mutz")
        assert invented.venue_name is None
        assert cousin.venue_name is None        # shares a word, but it's a different place
        assert short.venue_name is None         # too short for a near match: exact only

    def test_default_transport_sets_the_context_window(self, monkeypatch):
        sent = {}

        class Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"message": {"content": good_extraction_json()}}

        def fake_post(url, json, timeout):
            sent.update(json)
            return Resp()

        monkeypatch.setattr(httpx, "post", fake_post)
        LlmFieldExtractor(IngestionSettings(llm_num_ctx=8192)).extract(IG_PAYLOAD)
        assert sent["options"]["num_ctx"] == 8192

    def test_warns_when_the_prompt_nears_the_context_window(self, caplog):
        payload = {**IG_PAYLOAD, "caption": "壽司飯丸專門店" * 230, "transcript": "壽司" * 700}   # CJK: ~1 token/char
        with caplog.at_level("WARNING", logger="ingestion.llm"):
            make_extractor(good_extraction_json(), llm_num_ctx=2048).extract(payload)
        assert any("close to num_ctx" in r.getMessage() for r in caplog.records)

    def test_venue_read_from_on_screen_text_is_grounded(self):
        # The normalizer sends OCR'd frame text as on_screen_text; a venue that only
        # appears on a sign in the video must survive the hallucination check.
        payload = {**IG_PAYLOAD, "on_screen_text": "SUNDAY MORNING CINNAMON ROLLS open 7am"}
        result = make_extractor(good_extraction_json(venue_name="Sunday Morning Cinnamon Rolls")).extract(payload)
        assert result.venue_name == "Sunday Morning Cinnamon Rolls"


class TestNormalizeWithLlm:
    def test_llm_does_not_override_a_confident_heuristic(self):
        # New contract (docs/EXTRACTION_ACCURACY.md): the LLM is a gap-filler.
        # Heuristics pick "market_popup" + "Casa Loma" here; a divergent LLM
        # result must NOT win — the small local model is measurably worse.
        raw = make_raw(caption=IG_CAPTION)
        ext = LlmExtraction(
            venue_name="Somewhere Else",
            core_theme="birria night",
            category="food_drink",
            candidate_times=["this Friday"],
        )
        candidates = normalize(raw, llm_extraction=ext)
        assert candidates["category"] is EventCategory.MARKET_POPUP
        assert candidates["venue_name"] == "Casa Loma"
        assert candidates["core_theme"] != "birria night"     # heuristic's theme kept
        assert "this Friday" in candidates["candidate_times"]  # times still merged in

    def test_llm_fills_venue_only_when_heuristic_found_none(self):
        # The name is in the caption, lowercase, where the slot parser can't see it; the
        # model reads it. (A name the post never says is dropped — Track B #6.)
        raw = make_raw(caption="no venue words here at all, just vibes at the back room lol")
        ext = LlmExtraction(venue_name="The Back Room", category="nightlife")
        assert normalize(raw, llm_extraction=ext)["venue_name"] == "The Back Room"

    def test_invalid_llm_category_coerced_to_other(self):
        raw = make_raw(caption="something neutral")
        ext = LlmExtraction(category="not_a_real_category")
        assert normalize(raw, llm_extraction=ext)["category"] is EventCategory.OTHER

    def test_platform_location_outranks_llm(self):
        raw = make_raw(caption=IG_CAPTION, location_text="Long Beach, California")
        ext = LlmExtraction(raw_location_text="Somewhere Else", place_names=["Extra Place"])
        geo = normalize(raw, llm_extraction=ext)["geo"]
        assert geo.source is GeoSource.PLATFORM_LOCATION_TAG
        assert geo.raw_location_text == "Long Beach, California"
        # Gap-filler contract: the model does not touch geo once the heuristics
        # have a location — its place_names are not merged into an authoritative tag.
        assert "Extra Place" not in geo.place_names

    def test_llm_supplies_location_when_heuristics_blank(self):
        raw = make_raw(caption="no obvious location here")  # heuristic geo = NONE
        ext = LlmExtraction(raw_location_text="Belmont Shore", place_names=["Belmont Shore"])
        geo = normalize(raw, llm_extraction=ext)["geo"]
        assert geo.source is GeoSource.CAPTION_TEXT
        assert geo.raw_location_text == "Belmont Shore"

    def test_structured_jsonld_venue_not_overridden_by_llm(self):
        # Regression: the model must not replace an authoritative schema.org Place
        # name with a fragment it pulled from the address line.
        raw = make_raw(platform="generic", venue_candidate="The Harbor House", caption="live jazz")
        ext = LlmExtraction(venue_name="Shoreline Dr", category="other")
        assert normalize(raw, llm_extraction=ext)["venue_name"] == "The Harbor House"

    def test_heuristic_category_kept_when_llm_unsure(self):
        # Regression: a clear keyword match must not regress to "other" just
        # because the small model hedged.
        raw = make_raw(caption="Friday jazz concert on the pier")  # heuristic → live_music
        ext = LlmExtraction(category="other")
        assert normalize(raw, llm_extraction=ext)["category"] is EventCategory.LIVE_MUSIC


class TestBuildRecordWithExtractor:
    def test_provenance_tagged_with_model_when_llm_used(self):
        snapshot = make_snapshot(
            meta={"og:title": IG_OG_TITLE, "og:description": IG_OG_DESCRIPTION}
        )
        raw = select_extractor(snapshot.url).extract(snapshot)
        extractor = make_extractor(good_extraction_json(), ollama_model="llama3.1:8b")
        record, reason = build_record(raw, extractor=extractor)
        assert reason is None
        assert record.provenance.extractor == "instagram/0.1+llm:llama3.1:8b"

    def test_provenance_tagged_heuristic_on_fallback(self):
        snapshot = make_snapshot(
            meta={"og:title": IG_OG_TITLE, "og:description": IG_OG_DESCRIPTION}
        )
        raw = select_extractor(snapshot.url).extract(snapshot)
        extractor = make_extractor(httpx.ConnectError("down"))  # forces fallback
        record, reason = build_record(raw, extractor=extractor)
        assert reason is None
        assert record.provenance.extractor == "instagram/0.1+heuristic"


# ── live test (skipped unless Ollama + the default model are available) ──────


def _ollama_ready() -> bool:
    from src.ingestion.cli import _check_ollama

    ok, _ = _check_ollama(IngestionSettings())
    return ok


@pytest.mark.skipif(not _ollama_ready(), reason="Ollama not running or model not pulled")
def test_live_extraction_against_real_model():
    extractor = LlmFieldExtractor(IngestionSettings())
    result = extractor.extract(IG_PAYLOAD)
    # Constrained decoding guarantees a valid schema; we don't assert exact values
    # (model wording varies) — only that it parsed and stayed grounded.
    assert result is not None
    assert result.category in CategoryLiteral
    if result.venue_name:
        assert "casa loma" in result.venue_name.lower()


# ════════════════════════════════════════════════════════════════════════════
# Phase 3 — geographic enrichment
# ════════════════════════════════════════════════════════════════════════════


class FakeGeocoder:
    """dict-backed stand-in for address_to_coords. Records every query."""

    def __init__(self, mapping: dict[str, tuple[float, float]]):
        self.mapping = {k.lower(): v for k, v in mapping.items()}
        self.calls: list[str] = []

    def __call__(self, query: str):
        self.calls.append(query)
        return self.mapping.get(query.strip().lower(), (None, None))


def make_enricher(mapping: dict, **settings_overrides) -> GeoEnricher:
    settings = IngestionSettings(**settings_overrides)
    return GeoEnricher(settings, geocoder=FakeGeocoder(mapping))


def geo(**overrides) -> GeoContext:
    return GeoContext(**overrides)


class TestGeoEnricher:
    def test_explicit_coords_skip_geocoder(self):
        enr = make_enricher({})
        g = geo(lat=33.77, lng=-118.19, source=GeoSource.PLATFORM_LOCATION_TAG, confidence=0.9)
        out = enr._resolve(g, venue_name="The Harbor House")
        assert out.resolution is GeoResolution.EXPLICIT
        assert out.confidence == 0.9
        assert enr._geocoder.calls == []  # never called Nominatim

    def test_explicit_confidence_floored_to_0_9(self):
        enr = make_enricher({})
        g = geo(lat=1.0, lng=2.0, confidence=0.5)
        assert enr._resolve(g, venue_name="x").confidence == 0.9

    def test_specific_clue_geocoded(self):
        enr = make_enricher({"4th St, Long Beach": (33.77, -118.19)})
        g = geo(
            raw_location_text="4th St, Long Beach",
            place_names=["4th St", "Long Beach"],
            source=GeoSource.CAPTION_TEXT,
            confidence=0.6,
        )
        out = enr._resolve(g, venue_name="Casa Loma")
        assert out.resolution is GeoResolution.GEOCODED
        assert out.confidence == 0.75
        assert (out.lat, out.lng) == (33.77, -118.19)
        assert enr._geocoder.calls == ["4th St, Long Beach"]  # first specific tier hit

    def test_venue_miss_falls_back_to_city(self):
        enr = make_enricher({"Long Beach": (33.76, -118.19)})
        g = geo(place_names=["Nonexistent Venue", "Long Beach"], source=GeoSource.CAPTION_TEXT, confidence=0.5)
        out = enr._resolve(g, venue_name="Casa Loma")
        assert out.resolution is GeoResolution.GEOCODED_BROAD
        assert out.confidence == 0.45
        assert (out.lat, out.lng) == (33.76, -118.19)
        assert "Long Beach" in enr._geocoder.calls  # broad tier was tried after specifics

    def test_total_miss_unresolved_and_decayed(self):
        enr = make_enricher({})  # nothing resolves
        g = geo(place_names=["Nowhere"], source=GeoSource.CAPTION_TEXT, confidence=0.6)
        out = enr._resolve(g, venue_name="Ghost Kitchen")
        assert out.resolution is GeoResolution.UNRESOLVED
        assert out.lat is None and out.lng is None
        assert out.confidence == 0.3  # 0.6 * 0.5

    def test_nothing_to_geocode_leaves_confidence(self):
        enr = make_enricher({})
        g = geo(source=GeoSource.HASHTAG, confidence=0.2)  # no place_names, no raw_location_text
        out = enr._resolve(g, venue_name="Whatever")
        assert out.resolution is GeoResolution.UNRESOLVED
        assert out.confidence == 0.2  # unchanged
        assert enr._geocoder.calls == []

    def test_query_cap_limits_specific_calls(self):
        enr = make_enricher({}, max_geocode_queries=1)
        g = geo(
            raw_location_text="Specific Address",
            place_names=["Neighborhood", "Long Beach"],
            confidence=0.6,
        )
        enr._resolve(g, venue_name="Some Venue")
        # 1 specific tier (capped) + the broad city fallback = 2 total
        assert len(enr._geocoder.calls) == 2

    def test_cache_dedupes_repeated_city(self):
        enr = make_enricher({"Long Beach": (33.76, -118.19)})
        g = geo(place_names=["Long Beach"], confidence=0.5)
        enr._resolve(g, venue_name="Long Beach")  # venue==city → only broad "Long Beach"
        enr._resolve(g, venue_name="Long Beach")  # second time should hit the cache
        assert enr._geocoder.calls == ["Long Beach"]  # fetched once

    def test_enrich_returns_updated_record(self):
        enr = make_enricher({"Belmont Shore, Long Beach": (33.76, -118.13)})
        record = EventInspiration(
            **make_record_kwargs(
                geo=geo(
                    raw_location_text="Belmont Shore, Long Beach",
                    place_names=["Belmont Shore", "Long Beach"],
                    source=GeoSource.CAPTION_TEXT,
                    confidence=0.6,
                )
            )
        )
        out = enr.enrich(record)
        assert isinstance(out, EventInspiration)
        assert out.geo.resolution is GeoResolution.GEOCODED
        assert (out.geo.lat, out.geo.lng) == (33.76, -118.13)
        assert record.geo.lat is None  # original record untouched (model_copy)


# ── live geocode test (skipped unless real Nominatim is reachable) ───────────


def _nominatim_ready() -> bool:
    try:
        from src.services.location_service import address_to_coords

        lat, _ = address_to_coords("Long Beach, California")
        return lat is not None
    except Exception:
        return False


@pytest.mark.skipif(not _nominatim_ready(), reason="Nominatim not reachable (e.g. network TLS interception)")
def test_live_geocode_against_real_nominatim():
    enr = GeoEnricher(IngestionSettings())
    g = GeoContext(
        raw_location_text="Long Beach, California",
        place_names=["Long Beach", "California"],
        source=GeoSource.CAPTION_TEXT,
        confidence=0.6,
    )
    out = enr._resolve(g, venue_name="")
    assert out.resolution in (GeoResolution.GEOCODED, GeoResolution.GEOCODED_BROAD)
    assert out.lat is not None and 33.0 < out.lat < 34.5  # Long Beach is ~33.77 N


# ════════════════════════════════════════════════════════════════════════════
# Phase 4 — temporal parsing (fully offline; dateparser does no network I/O)
# ════════════════════════════════════════════════════════════════════════════

LA = ZoneInfo("America/Los_Angeles")
# Wed Jun 10 2026 — "this Friday" resolves to Fri Jun 12.
FETCHED = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
# Fixed execution reference so future/expired classification is deterministic.
NOW_REF = datetime(2026, 6, 11, 0, 0, tzinfo=timezone.utc)


def timed_record(candidate_times: list[str], fetched_at: datetime = FETCHED) -> EventInspiration:
    return EventInspiration(
        **make_record_kwargs(
            candidate_times=candidate_times,
            provenance=make_provenance(fetched_at=fetched_at),
        )
    )


def make_resolver(now: datetime = NOW_REF, **settings_overrides) -> TemporalResolver:
    return TemporalResolver(IngestionSettings(**settings_overrides), now=now)


def _local(dt: datetime):
    return dt.astimezone(LA)


class TestParseDatetime:
    def test_returns_utc_datetime_and_period(self):
        dt, period = TimeParser().parse_datetime("8pm", relative_base=FETCHED.replace(tzinfo=None))
        assert dt is not None and dt.tzinfo is not None
        assert period == "time"

    def test_unparseable_returns_none(self):
        assert TimeParser().parse_datetime("not a time at all zzz") == (None, None)

    def test_extract_time_unchanged(self):
        # The original display-string API must keep working for coordinator.py.
        out = TimeParser().extract_time("this Friday at 8pm")
        assert isinstance(out, str) and out != ""


class TestTemporalResolver:
    def test_combines_day_and_time_fragments(self):
        rec, reason = make_resolver().resolve(timed_record(["this Friday", "8pm"]))
        assert reason is None
        sched = rec.schedule
        assert sched.status is ScheduleStatus.SCHEDULED
        assert sched.time_known is True
        local = _local(sched.start_utc)
        assert local.weekday() == 4 and local.hour == 20  # Friday 8pm local
        assert sched.end_utc == sched.start_utc + timedelta(hours=2)
        assert "+" in sched.parsed_from  # combined two fragments

    def test_full_iso_used_directly(self):
        rec, reason = make_resolver().resolve(timed_record(["2026-06-19T20:00:00-07:00"]))
        assert reason is None
        # -07:00 → UTC is +7h → 2026-06-20T03:00:00Z, used verbatim.
        assert rec.schedule.start_utc == datetime(2026, 6, 20, 3, 0, tzinfo=timezone.utc)
        assert rec.schedule.time_known is True

    def test_date_only_defaults_hour_and_flags_unknown_time(self):
        rec, reason = make_resolver().resolve(timed_record(["June 5"]))
        assert reason is None
        assert rec.schedule.status is ScheduleStatus.SCHEDULED
        assert rec.schedule.time_known is False
        assert _local(rec.schedule.start_utc).hour == 18  # default 6pm local

    def test_expired_event_rejected(self):
        rec, reason = make_resolver().resolve(timed_record(["2020-01-01T10:00:00-08:00"]))
        assert reason is not None and reason.startswith("event already passed")
        assert rec.schedule is None  # original record returned unchanged, not written

    def test_expired_kept_when_rejection_disabled(self):
        rec, reason = make_resolver(reject_expired=False).resolve(
            timed_record(["2020-01-01T10:00:00-08:00"])
        )
        assert reason is None
        assert rec.schedule.status is ScheduleStatus.SCHEDULED  # past, but not rejected

    def test_no_parseable_time_is_unscheduled(self):
        rec, reason = make_resolver().resolve(timed_record([]))
        assert reason is None
        assert rec.schedule.status is ScheduleStatus.UNSCHEDULED
        assert rec.schedule.start_utc is None

    def test_relative_base_uses_fetched_at(self):
        # Same expression, two capture dates → two different resolved days.
        early = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
        late = datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc)
        resolver = make_resolver(now=datetime(2026, 6, 1, tzinfo=timezone.utc))
        r1, _ = resolver.resolve(timed_record(["tomorrow"], fetched_at=early))
        r2, _ = resolver.resolve(timed_record(["tomorrow"], fetched_at=late))
        assert _local(r1.schedule.start_utc).date() != _local(r2.schedule.start_utc).date()
        assert _local(r1.schedule.start_utc).day == 11  # day after Jun 10
        assert _local(r2.schedule.start_utc).day == 21  # day after Jun 20

    def test_provenance_tagged_after_resolution(self):
        rec, _ = make_resolver().resolve(timed_record(["this Friday", "8pm"]))
        assert rec.provenance.temporal_parser is not None
        assert rec.provenance.temporal_parser.startswith("timeparser")


# ════════════════════════════════════════════════════════════════════════════
# Phase 5 — ChromaDB vector sink
# ════════════════════════════════════════════════════════════════════════════

import hashlib as _hashlib

from src.ingestion.schemas.results import IngestionResult


def fake_embedder(texts: list[str]) -> list[list[float]]:
    """Deterministic 8-dim vectors from a hash — no Ollama, no network."""
    out = []
    for t in texts:
        h = _hashlib.sha256(t.encode()).digest()
        out.append([b / 255.0 for b in h[:8]])
    return out


def make_chroma_sink(tmp_path, collection="event_inspirations"):
    from src.ingestion.sinks.chroma_sink import ChromaSink

    settings = IngestionSettings(chroma_path=str(tmp_path), chroma_collection=collection)
    return ChromaSink(settings, embedder=fake_embedder)


def chroma_record(content_text="birria pop-up", category=EventCategory.MARKET_POPUP, **geo_over):
    geo = GeoContext(
        raw_location_text="4th St, Long Beach",
        place_names=["4th St", "Long Beach"],
        source=GeoSource.CAPTION_TEXT,
        confidence=0.6,
        **geo_over,
    )
    return EventInspiration(
        **make_record_kwargs(
            category=category,
            geo=geo,
            hashtags=["birria", "tacos"],
            provenance=make_provenance(content_hash=content_hash(content_text)),
        )
    )


class TestChromaSink:
    def test_add_and_get_roundtrip(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        rec = chroma_record()
        rid = sink.add(rec)
        assert sink.count() == 1
        assert rid == rec.provenance.content_hash
        row = sink.get(rid)
        assert row["metadata"]["venue_name"] == rec.venue_name
        assert row["metadata"]["category"] == "market_popup"
        assert row["metadata"]["tags"] == "birria,tacos"

    def test_dedup_by_content_hash(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        sink.add(chroma_record(content_text="same post"))
        sink.add(chroma_record(content_text="same post"))  # identical hash → upsert
        assert sink.count() == 1
        sink.add(chroma_record(content_text="different post"))
        assert sink.count() == 2

    def test_metadata_is_chroma_safe(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        rec = chroma_record()
        meta = sink.get(sink.add(rec))["metadata"]
        for key, value in meta.items():
            assert isinstance(value, (str, int, float, bool)), f"{key}={value!r} not Chroma-safe"
        assert "tags" in meta and isinstance(meta["tags"], str)  # list joined to string

    def test_scheduled_record_has_epoch(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        rec, _ = make_resolver().resolve(timed_record(["2026-06-19T20:00:00-07:00"]))
        meta = sink.get(sink.add(rec))["metadata"]
        assert meta["schedule_status"] == "scheduled"
        assert isinstance(meta["start_epoch"], int)

    def test_query_returns_seeded_record_with_filter(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        sink.add(chroma_record(content_text="a", category=EventCategory.MARKET_POPUP))
        sink.add(chroma_record(content_text="b", category=EventCategory.LIVE_MUSIC))
        hits = sink.query("birria tacos", k=5, where={"category": "market_popup"})
        assert len(hits) == 1
        assert hits[0]["metadata"]["category"] == "market_popup"

    def test_write_skips_none_record(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        sink.write(IngestionResult(url="x", fetch_status=FetchStatus.LOGIN_WALL))
        assert sink.count() == 0

    def test_write_persists_record(self, tmp_path):
        sink = make_chroma_sink(tmp_path)
        sink.write(IngestionResult(url="x", fetch_status=FetchStatus.OK, record=chroma_record()))
        assert sink.count() == 1

    def test_guild_collections_are_isolated(self, tmp_path):
        from src.ingestion.sinks.chroma_sink import ChromaSink, collection_for_guild

        settings = IngestionSettings(chroma_path=str(tmp_path))
        legacy = ChromaSink(settings, embedder=fake_embedder)
        guild = ChromaSink(
            settings,
            embedder=fake_embedder,
            collection_name=collection_for_guild(settings, "123456789"),
        )
        legacy.add(chroma_record(content_text="legacy post"))
        guild.add(chroma_record(content_text="guild post"))
        assert legacy.count() == 1
        assert guild.count() == 1  # not 2 — tenants don't see each other

    def test_collection_for_guild_naming(self):
        from src.ingestion.sinks.chroma_sink import collection_for_guild

        settings = IngestionSettings()
        assert collection_for_guild(settings, "") == settings.chroma_collection
        assert (
            collection_for_guild(settings, "123456789")
            == f"{settings.chroma_collection}__g123456789"
        )
        # unsafe chars stripped so any input yields a valid Chroma name
        assert (
            collection_for_guild(settings, "dm-42!x")
            == f"{settings.chroma_collection}__gdm-42x"
        )


# ── live embedder test (skipped unless Ollama embeddings are reachable) ──────


def _ollama_embeddings_ready() -> bool:
    try:
        import httpx as _httpx

        settings = IngestionSettings()
        r = _httpx.post(
            f"{settings.ollama_url}/api/embeddings",
            json={"model": settings.embed_model, "prompt": "ping"},
            timeout=10.0,
        )
        return r.status_code == 200 and "embedding" in r.json()
    except Exception:
        return False


@pytest.mark.skipif(not _ollama_embeddings_ready(), reason="Ollama embeddings not reachable")
def test_live_chroma_roundtrip_with_real_embeddings(tmp_path):
    from src.ingestion.sinks.chroma_sink import ChromaSink

    settings = IngestionSettings(chroma_path=str(tmp_path), chroma_collection="live_test")
    sink = ChromaSink(settings)  # real OllamaEmbedder
    sink.add(chroma_record(content_text="late night birria tacos pop-up"))
    hits = sink.query("tacos", k=1)
    assert len(hits) == 1 and sink.count() == 1


# ════════════════════════════════════════════════════════════════════════════
# Phase 6 — Discord retrieval, ranking & formatting
# ════════════════════════════════════════════════════════════════════════════

from src.ingestion.serving.discord_format import format_recommendations
from src.ingestion.serving.recommender import (
    Recommendation,
    RecommendationService,
    extract_query,
    looks_like_request,
)


class StubSink:
    """Returns predetermined hits with controlled distances — lets us test the
    ranking/spam logic deterministically (fake embeddings give arbitrary distances)."""

    def __init__(self, hits: list[dict]):
        self.hits = hits
        self.calls: list[tuple] = []

    def query(self, text, k=5, where=None):
        self.calls.append((text, where))
        return list(self.hits)


def hit(content_hash="h1", venue="Casa Loma", category="market_popup", distance=0.2,
        start_epoch=None):
    meta = {
        "content_hash": content_hash, "venue_name": venue, "category": category,
        "core_theme": "late-night birria pop-up", "source_url": "https://example.com/p/1",
    }
    if start_epoch is not None:
        meta["start_epoch"] = start_epoch
        meta["end_epoch"] = start_epoch + 7200
        meta["schedule_status"] = "scheduled"
    return {"document": "doc", "metadata": meta, "distance": distance}


def rec_service(hits, **overrides):
    settings = IngestionSettings(**overrides)
    return RecommendationService(StubSink(hits), settings)


class TestQueryExtraction:
    def test_strips_mention_command_and_stopwords(self):
        q = extract_query("<@123> /events where should we eat tacos tonight")
        assert "tacos" in q and "where" not in q and "<@123>" not in q and "/events" not in q

    def test_keeps_hashtags(self):
        assert "#birria" in extract_query("anything #birria")

    def test_intent_gate(self):
        assert looks_like_request("where can we eat tonight")
        assert not looks_like_request("good morning everyone")


class TestRecommendationService:
    def test_relevant_query_returns_recommendation(self):
        svc = rec_service([hit(distance=0.2)])
        result = svc.recommend("c1", "birria tacos", mode="command", now=1000.0)
        assert not result.suppressed
        assert result.recommendations[0].venue_name == "Casa Loma"

    def test_distance_over_threshold_suppressed(self):
        svc = rec_service([hit(distance=1.5)], rec_max_distance=0.9)
        result = svc.recommend("c1", "birria tacos", mode="command", now=1000.0)
        assert result.suppressed and result.reason == "no relevant match"

    def test_auto_intent_gate(self):
        svc = rec_service([hit()])
        assert svc.recommend("c1", "good morning", mode="auto", now=1000.0).reason == "no request intent"
        # explicit command bypasses the intent gate
        assert not svc.recommend("c1", "good morning", mode="command", now=1000.0).suppressed

    def test_auto_cooldown(self):
        svc = rec_service([hit()], rec_cooldown_s=100, rec_dedup_window_s=0)
        assert not svc.recommend("c1", "eat tacos", mode="auto", now=1000.0).suppressed
        assert svc.recommend("c1", "eat tacos", mode="auto", now=1050.0).reason == "cooldown"
        assert not svc.recommend("c1", "eat tacos", mode="auto", now=1200.0).suppressed  # past cooldown

    def test_dedup_within_window(self):
        svc = rec_service([hit(content_hash="dup")], rec_dedup_window_s=10_000)
        assert not svc.recommend("c1", "tacos", mode="command", now=1000.0).suppressed
        # same event again in the same channel → filtered out
        assert svc.recommend("c1", "tacos", mode="command", now=1100.0).reason == "no relevant match"

    def test_max_results_cap(self):
        hits = [hit(content_hash=f"h{i}", distance=0.1) for i in range(10)]
        svc = rec_service(hits, rec_max_results=3)
        result = svc.recommend("c1", "tacos", mode="command", now=1000.0)
        assert len(result.recommendations) == 3

    def test_empty_query_suppressed(self):
        svc = rec_service([hit()])
        assert svc.recommend("c1", "the a to of", mode="command", now=1000.0).reason == "empty query"


class TestDiscordFormat:
    def test_scheduled_recommendation_markdown(self):
        rec = Recommendation(
            content_hash="h1", venue_name="Casa Loma", category="market_popup",
            core_theme="late-night birria pop-up", source_url="https://example.com/p/1",
            distance=0.2, start_epoch=1781000000, end_epoch=1781007200,
        )
        md = format_recommendations([rec])
        assert "**🛍️ Casa Loma**" in md
        assert "Markets & pop-ups" in md and md.startswith("**1 spot that matches**")
        assert "<t:1781000000:F>" in md
        assert "<https://example.com/p/1>" in md

    def test_unscheduled_has_no_date_line(self):
        rec = Recommendation("h1", "X", "other", "theme", "https://e.com", 0.3)
        md = format_recommendations([rec])
        assert "TBD" not in md and "<t:" not in md

    def test_empty_is_friendly(self):
        assert "couldn't find" in format_recommendations([]).lower()


def test_recommend_endpoint_via_testclient(monkeypatch):
    from fastapi.testclient import TestClient
    import src.ingestion.serving.app as serving_app

    monkeypatch.setattr(
        serving_app, "_service", rec_service([hit(start_epoch=1781000000)]), raising=False
    )
    client = TestClient(serving_app.app)

    assert client.get("/health").json()["status"] == "ok"
    resp = client.post("/recommend", json={"channel_id": "c1", "message": "birria tacos", "mode": "command"})
    body = resp.json()
    assert resp.status_code == 200
    assert body["suppressed"] is False
    assert body["recommendations"][0]["venue_name"] == "Casa Loma"
    assert "Casa Loma" in body["markdown"]


def test_recommend_service_embeds_with_the_catalog_model(monkeypatch):
    """/recommend and /plan must query with the model the admin app writes the
    catalog with — otherwise Chroma rejects every query (1024-dim vs 768-dim)."""
    import importlib
    import src.ingestion.serving.app as serving_app

    try:
        monkeypatch.delenv("EMBED_MODEL", raising=False)
        importlib.reload(serving_app)
        assert serving_app._settings.embed_model == IngestionSettings().embed_model

        monkeypatch.setenv("EMBED_MODEL", "custom-embed")
        importlib.reload(serving_app)
        assert serving_app._settings.embed_model == "custom-embed"
    finally:
        monkeypatch.delenv("EMBED_MODEL", raising=False)
        importlib.reload(serving_app)


# ════════════════════════════════════════════════════════════════════════════
# Phase 7 — orchestration & diagnostic reporting
# ════════════════════════════════════════════════════════════════════════════


def _run_report(*results) -> RunReport:
    return RunReport(
        results=list(results),
        started_at=datetime(2026, 6, 15, tzinfo=timezone.utc),
        duration_s=1.5,
        out_path=Path("data/inspirations.jsonl"),
    )


class TestRunReport:
    def test_buckets_results_correctly(self):
        report = _run_report(
            IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record()),
            IngestionResult(url="u2", fetch_status=FetchStatus.OK, rejection_reason="event already passed: 2020-01-01"),
            IngestionResult(url="u3", fetch_status=FetchStatus.LOGIN_WALL),
            IngestionResult(url="u4", fetch_status=FetchStatus.TIMEOUT),
        )
        assert len(report.validated) == 1
        assert len(report.rejected) == 1
        assert len(report.connectivity_failures) == 2

    def test_render_has_diagnostic_sections(self):
        report = _run_report(
            IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record()),
            IngestionResult(url="u2", fetch_status=FetchStatus.OK, rejection_reason="event already passed: 2020-01-01"),
            IngestionResult(url="u3", fetch_status=FetchStatus.LOGIN_WALL),
            IngestionResult(url="u4", fetch_status=FetchStatus.TIMEOUT),
        )
        text = report.render()
        assert "INGESTION RUN REPORT" in text
        assert "Validation rejections:" in text and "event already passed" in text
        assert "Connectivity / access issues:" in text
        assert "login_wall" in text and "timeout" in text
        assert "Records written:" in text  # geo/schedule breakdown for the validated record

    def test_result_line_variants(self):
        ok = IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record())
        assert result_line(ok).startswith("[ok]")
        rej = IngestionResult(url="u2", fetch_status=FetchStatus.OK, rejection_reason="bad")
        assert result_line(rej).startswith("[reject]")
        wall = IngestionResult(url="u3", fetch_status=FetchStatus.LOGIN_WALL)
        assert result_line(wall).startswith("[login_wall]")


class TestRunReportJson:
    def test_to_dict_is_machine_readable(self):
        report = _run_report(
            IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record()),
            IngestionResult(url="u2", fetch_status=FetchStatus.OK, rejection_reason="bad venue"),
            IngestionResult(url="u3", fetch_status=FetchStatus.LOGIN_WALL),
        )

        data = report.to_dict()

        assert data["counts"] == {
            "processed": 3,
            "validated": 1,
            "rejected": 1,
            "unreadable": 1,
        }
        assert data["fetch_outcomes"] == {"ok": 2, "login_wall": 1}
        assert data["rejections"] == [{"url": "u2", "reason": "bad venue"}]
        assert data["connectivity_failures"] == [{"url": "u3", "status": "login_wall"}]
        assert data["results"] == [
            {"url": "u1", "fetch_status": "ok", "validated": True, "rejection_reason": None},
            {"url": "u2", "fetch_status": "ok", "validated": False, "rejection_reason": "bad venue"},
            {"url": "u3", "fetch_status": "login_wall", "validated": False, "rejection_reason": None},
        ]
        json.dumps(data)


class TestPipelineGuard:
    @pytest.mark.asyncio
    async def test_per_url_exception_becomes_error_result(self, monkeypatch):
        import src.ingestion.pipeline.orchestrator as orchestrator

        class FakeSession:
            def __init__(self, settings):
                self.settings = settings

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def fetch(self, url):
                return PageSnapshot(
                    url=url,
                    status=FetchStatus.OK,
                    fetched_at=NOW,
                    meta={
                        "og:title": "Taco Night",
                        "og:description": "Birria tacos at Casa Loma this Friday 8pm",
                    },
                )

        class ExplodingExtractor:
            model = "boom"

            def extract(self, payload):
                raise RuntimeError("llm exploded")

        monkeypatch.setattr(orchestrator, "SocialSessionManager", FakeSession)
        monkeypatch.setattr(orchestrator, "_ollama_reachable", lambda s: True)
        pipeline = IngestionPipeline(IngestionSettings(), extractor=ExplodingExtractor())

        report = await pipeline.run(["https://example.test/post"])

        assert len(report.results) == 1
        result = report.results[0]
        assert result.url == "https://example.test/post"
        assert result.fetch_status is FetchStatus.ERROR
        assert result.record is None
        assert "RuntimeError: llm exploded" in result.rejection_reason


class TestAuthedSourcePipeline:
    @pytest.mark.asyncio
    async def test_authed_source_bypasses_browser(self, monkeypatch):
        """An IG URL served by the authed source produces a validated record
        without ever launching Playwright."""
        import src.ingestion.pipeline.orchestrator as orchestrator

        class ExplodingSession:  # if the browser is touched, the test fails loudly
            def __init__(self, settings):
                raise AssertionError("SocialSessionManager must not be constructed")

        monkeypatch.setattr(orchestrator, "SocialSessionManager", ExplodingSession)

        class FakeAuthedSource:
            def __init__(self):
                self.seen = []

            def fetch_url(self, url):
                self.seen.append(url)
                return make_raw(caption=IG_CAPTION, image_url="https://cdn.ig/t.jpg")

        source = FakeAuthedSource()
        pipeline = IngestionPipeline(IngestionSettings(), authed_source=source)
        report = await pipeline.run(["https://www.instagram.com/reel/DU3evm2Ewhn/"])

        assert source.seen == ["https://www.instagram.com/reel/DU3evm2Ewhn/"]
        assert len(report.results) == 1
        rec = report.results[0].record
        assert rec is not None
        assert rec.venue_name == "Casa Loma"
        assert rec.image_url == "https://cdn.ig/t.jpg"

    @pytest.mark.asyncio
    async def test_falls_back_to_browser_when_source_returns_none(self, monkeypatch):
        """A URL the authed source can't handle (returns None) drops to Playwright."""
        import src.ingestion.pipeline.orchestrator as orchestrator

        class FakeSession:
            def __init__(self, settings):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def fetch(self, url):
                return PageSnapshot(
                    url=url, status=FetchStatus.OK, fetched_at=NOW,
                    meta={"og:title": "Taco Night",
                          "og:description": "Birria tacos at Casa Loma this Friday 8pm"},
                )

        monkeypatch.setattr(orchestrator, "SocialSessionManager", FakeSession)

        class NoneSource:
            def fetch_url(self, url):
                return None   # e.g. a non-IG URL or a fetch failure

        pipeline = IngestionPipeline(IngestionSettings(), authed_source=NoneSource())
        report = await pipeline.run(["https://example.test/post"])
        assert report.results[0].record is not None
        assert report.results[0].record.venue_name == "Casa Loma"


class TestCaptureChain:
    """orchestrator._capture: which rung served each URL, and the authed-source
    circuit breaker (a flagged account is not retried on every URL)."""

    @staticmethod
    def _browser(monkeypatch, status=FetchStatus.OK):
        import src.ingestion.pipeline.orchestrator as orchestrator

        class FakeSession:
            opened = 0

            def __init__(self, settings):
                FakeSession.opened += 1

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def fetch(self, url):
                return PageSnapshot(url=url, status=status, fetched_at=NOW,
                                    meta={"og:title": "Taco Night",
                                          "og:description": "Birria tacos at Casa Loma this Friday 8pm"})

        monkeypatch.setattr(orchestrator, "SocialSessionManager", FakeSession)
        return FakeSession

    @pytest.mark.asyncio
    async def test_each_result_records_the_rung_that_served_it(self, monkeypatch):
        self._browser(monkeypatch)

        class HalfSource:                     # serves IG reels, passes on other hosts
            def fetch_url(self, url):
                return make_raw(caption=IG_CAPTION) if "instagram.com/" in url else None

        report = await IngestionPipeline(IngestionSettings(), authed_source=HalfSource()).run(
            ["https://www.instagram.com/reel/AAA/", "https://example.test/post"])
        assert [r.capture_path for r in report.results] == ["authed", "browser"]
        assert report.to_dict()["capture_paths"] == {"authed": 1, "browser": 1}
        assert "Capture paths:" in report.render()

    @pytest.mark.asyncio
    async def test_breaker_stops_calling_a_failing_authed_source(self, monkeypatch):
        self._browser(monkeypatch)

        class DeadSource:                     # e.g. the account got flagged mid-run
            def __init__(self):
                self.calls = 0

            def fetch_url(self, url):
                self.calls += 1
                return None

        source = DeadSource()
        urls = [f"https://www.instagram.com/reel/R{i}/" for i in range(6)]
        report = await IngestionPipeline(IngestionSettings(authed_max_misses=3),
                                         authed_source=source).run(urls)
        assert source.calls == 3                       # then skipped for the rest of the run
        assert all(r.capture_path == "browser" for r in report.results)

    @pytest.mark.asyncio
    async def test_non_instagram_urls_do_not_trip_the_breaker(self, monkeypatch):
        self._browser(monkeypatch)

        class IgOnly:
            def __init__(self):
                self.calls = 0

            def fetch_url(self, url):
                self.calls += 1
                return make_raw(caption=IG_CAPTION) if "instagram.com/" in url else None

        source = IgOnly()
        urls = [f"https://example.test/{i}" for i in range(4)] + ["https://www.instagram.com/reel/OK/"]
        report = await IngestionPipeline(IngestionSettings(authed_max_misses=2), authed_source=source).run(urls)
        assert source.calls == 5 and report.results[-1].capture_path == "authed"

    @pytest.mark.asyncio
    async def test_a_raising_source_falls_back_instead_of_failing_the_url(self, monkeypatch):
        self._browser(monkeypatch)

        class BuggySource:
            def fetch_url(self, url):
                raise RuntimeError("instagrapi schema changed")

        report = await IngestionPipeline(IngestionSettings(), authed_source=BuggySource()).run(
            ["https://www.instagram.com/reel/BBB/"])
        result = report.results[0]
        assert result.capture_path == "browser" and result.record is not None

    @pytest.mark.asyncio
    async def test_login_wall_recovers_through_the_embed_rung(self, monkeypatch):
        import src.ingestion.pipeline.orchestrator as orchestrator

        self._browser(monkeypatch, status=FetchStatus.LOGIN_WALL)

        async def fake_embed(url):
            return PageSnapshot(url=url, status=FetchStatus.OK, fetched_at=NOW,
                                meta={"og:title": "Taco Night",
                                      "og:description": "Birria tacos at Casa Loma this Friday 8pm"})

        monkeypatch.setattr(orchestrator, "try_embed_fallback", fake_embed)
        report = await IngestionPipeline(IngestionSettings()).run(["https://www.instagram.com/reel/CCC/"])
        assert report.results[0].capture_path == "embed" and report.results[0].record is not None


class TestFailFast:
    @pytest.mark.asyncio
    async def test_down_ollama_degrades_run_to_heuristics(self, monkeypatch):
        """One 2s probe replaces N x 90s LLM timeouts: the exploding extractor is
        never even called when the pre-flight says Ollama is down."""
        import src.ingestion.pipeline.orchestrator as orchestrator

        class ExplodingExtractor:
            model = "boom"

            def extract(self, payload):
                raise AssertionError("LLM must not be called when the probe fails")

        class FakeAuthedSource:
            def fetch_url(self, url):
                return make_raw(caption=IG_CAPTION)

        monkeypatch.setattr(orchestrator, "_ollama_reachable", lambda s: False)
        pipeline = IngestionPipeline(
            IngestionSettings(), extractor=ExplodingExtractor(), authed_source=FakeAuthedSource()
        )
        report = await pipeline.run(["https://www.instagram.com/reel/X/"])
        rec = report.results[0].record
        assert rec is not None                      # heuristics still produced a record
        assert rec.venue_name == "Casa Loma"

    @pytest.mark.asyncio
    async def test_capture_budget_fails_fast_with_clear_reason(self):
        """A hung stage errors this one URL at the budget instead of riding the
        caller's HTTP timeout."""
        import time

        class SlowSource:
            def fetch_url(self, url):
                return make_raw(caption=IG_CAPTION)

        pipeline = IngestionPipeline(
            IngestionSettings(capture_budget_s=0.2), authed_source=SlowSource()
        )
        pipeline._process_raw = lambda raw, url, status: time.sleep(5)   # hang the stage

        report = await pipeline.run(["https://www.instagram.com/reel/X/"])
        result = report.results[0]
        assert result.record is None
        assert "budget" in (result.rejection_reason or "")

    @pytest.mark.asyncio
    async def test_ocr_reader_feeds_frame_text(self):
        """A reel whose info lives in on-screen text gets categorized from it."""

        class Source:
            def fetch_url(self, url):
                return make_raw(caption="at Casa Loma tonight", image_url="https://cdn.ig/c.jpg")

        class FakeReader:
            def read_url(self, image_url):
                return "best matcha latte in town" if image_url else None

        pipeline = IngestionPipeline(
            IngestionSettings(), authed_source=Source(), ocr_reader=FakeReader()
        )
        report = await pipeline.run(["https://www.instagram.com/reel/X/"])
        rec = report.results[0].record
        assert rec is not None
        assert rec.category is EventCategory.CAFE_DESSERT   # came from frame_text


class TestRunReportBuckets:
    def test_error_rejections_do_not_change_connectivity_bucket(self):
        report = _run_report(
            IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record()),
            IngestionResult(url="u2", fetch_status=FetchStatus.OK, rejection_reason="bad venue"),
            IngestionResult(url="u3", fetch_status=FetchStatus.LOGIN_WALL),
            IngestionResult(url="u4", fetch_status=FetchStatus.ERROR, rejection_reason="unexpected error: RuntimeError"),
        )

        assert [r.url for r in report.validated] == ["u1"]
        assert [r.url for r in report.rejected] == ["u2", "u4"]
        assert [r.url for r in report.connectivity_failures] == ["u3"]


class TestCliMain:
    def test_quiet_suppresses_progress_but_keeps_final_report(self, monkeypatch, capsys, tmp_path):
        import src.ingestion.cli as cli

        validated = IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record())

        class FakePipeline:
            def __init__(self, settings, **kwargs):
                self.on_result = kwargs["on_result"]

            async def run(self, urls):
                if self.on_result is not None:
                    self.on_result(validated)
                return _run_report(validated)

        monkeypatch.setattr(cli, "build_extractor", lambda settings: None)
        monkeypatch.setattr(cli, "build_geo_enricher", lambda settings: None)
        monkeypatch.setattr(cli, "build_temporal_resolver", lambda settings: None)
        monkeypatch.setattr(cli, "build_chroma_sink", lambda settings: None)
        monkeypatch.setattr(cli, "IngestionPipeline", FakePipeline)

        code = cli.main(["https://example.test/post", "--quiet", "--out", str(tmp_path / "out.jsonl")])

        output = capsys.readouterr().out
        assert code == 0
        assert "[ok]" not in output
        assert "INGESTION RUN REPORT" in output

    def test_main_returns_nonzero_when_no_records_validate(self, monkeypatch, capsys, tmp_path):
        import src.ingestion.cli as cli

        unreadable = IngestionResult(url="u1", fetch_status=FetchStatus.LOGIN_WALL)

        class FakePipeline:
            def __init__(self, settings, **kwargs):
                pass

            async def run(self, urls):
                return _run_report(unreadable)

        monkeypatch.setattr(cli, "build_extractor", lambda settings: None)
        monkeypatch.setattr(cli, "build_geo_enricher", lambda settings: None)
        monkeypatch.setattr(cli, "build_temporal_resolver", lambda settings: None)
        monkeypatch.setattr(cli, "build_chroma_sink", lambda settings: None)
        monkeypatch.setattr(cli, "IngestionPipeline", FakePipeline)

        code = cli.main(["https://example.test/post", "--out", str(tmp_path / "out.jsonl")])

        output = capsys.readouterr().out
        assert code == 1
        assert "INGESTION RUN REPORT" in output

    def test_report_json_writes_parseable_summary(self, monkeypatch, capsys, tmp_path):
        import src.ingestion.cli as cli

        validated = IngestionResult(url="u1", fetch_status=FetchStatus.OK, record=chroma_record())
        report_path = tmp_path / "report.json"

        class FakePipeline:
            def __init__(self, settings, **kwargs):
                pass

            async def run(self, urls):
                return _run_report(validated)

        monkeypatch.setattr(cli, "build_extractor", lambda settings: None)
        monkeypatch.setattr(cli, "build_geo_enricher", lambda settings: None)
        monkeypatch.setattr(cli, "build_temporal_resolver", lambda settings: None)
        monkeypatch.setattr(cli, "build_chroma_sink", lambda settings: None)
        monkeypatch.setattr(cli, "IngestionPipeline", FakePipeline)

        code = cli.main(
            [
                "https://example.test/post",
                "--out",
                str(tmp_path / "out.jsonl"),
                "--report-json",
                str(report_path),
            ]
        )

        data = json.loads(report_path.read_text(encoding="utf-8"))
        assert code == 0
        assert {"counts", "fetch_outcomes", "results"} <= data.keys()
        assert data["counts"]["validated"] == 1
        assert data["fetch_outcomes"] == {"ok": 1}
        assert data["results"][0]["url"] == "u1"
        assert "INGESTION RUN REPORT" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_pipeline_runs_both_fixtures_end_to_end():
    settings = IngestionSettings(
        allow_file_urls=True, per_domain_delay_s=0, settle_timeout_ms=2000
    )
    pipeline = IngestionPipeline(
        # Freeze "now" to the suite's reference time so the fixtures' fixed event
        # dates stay in the future — otherwise this test rots once the wall clock
        # passes the jsonld fixture's 2026-06-20 startDate.
        settings,
        temporal_resolver=TemporalResolver(settings, now=NOW_REF),  # no LLM / geo / sinks
    )
    urls = [
        (FIXTURES / "instagram_post.html").resolve().as_uri(),
        (FIXTURES / "jsonld_event.html").resolve().as_uri(),
    ]
    report = await pipeline.run(urls)
    assert len(report.results) == 2
    assert len(report.validated) == 2
    assert len(report.connectivity_failures) == 0
    # both fixtures carry parseable times → scheduled
    assert all(r.record.schedule.status is ScheduleStatus.SCHEDULED for r in report.validated)
    assert "INGESTION RUN REPORT" in report.render()


@pytest.mark.asyncio
async def test_pipeline_reports_stages_in_order_per_url():
    """The on_stage hook (ADR-0004) fires fetching → extracting → saving → done for
    every URL — no 'transcribing' when there is no transcriber — and a callback
    that raises never fails the run."""
    settings = IngestionSettings(allow_file_urls=True, per_domain_delay_s=0, settle_timeout_ms=2000)
    seen: list[tuple[str, str]] = []

    def on_stage(url, stage):
        seen.append((url, stage))
        if stage == "done":
            raise RuntimeError("callback bug must not surface")

    pipeline = IngestionPipeline(
        settings,
        temporal_resolver=TemporalResolver(settings, now=NOW_REF),
        on_stage=on_stage,
    )
    urls = [
        (FIXTURES / "instagram_post.html").resolve().as_uri(),
        (FIXTURES / "jsonld_event.html").resolve().as_uri(),
    ]
    report = await pipeline.run(urls)
    assert len(report.validated) == 2
    for url in urls:
        assert [s for u, s in seen if u == url] == ["fetching", "extracting", "saving", "done"]
