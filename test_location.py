"""Offline tests for location awareness: near-me ranking + midpoint mode.

No network: the geocoder is injected as a dict lookup, mirroring how
TestGeoEnricher fakes Nominatim.
"""

import pytest

from src.ingestion.config import IngestionSettings
from src.ingestion.serving.discord_format import format_recommendations
from src.ingestion.serving.recommender import (
    RecommendationService,
    _haversine_km,
    extract_origin_text,
    user_locations,
)

# Real-ish anchors (Long Beach / Anaheim / Santa Monica)
LB = (33.77, -118.19)
ANAHEIM = (33.83, -117.91)
SANTA_MONICA = (34.02, -118.49)

GEO = {
    "long beach": LB,
    "downtown lb": LB,
    "anaheim": ANAHEIM,
    "santa monica": SANTA_MONICA,
}


def fake_geocode(place: str):
    return GEO.get(place.lower().strip(), (None, None))


class _FakeCollection:
    def __init__(self, results):
        self._results = results

    def get(self, include=None):
        return {
            "ids": [r["metadata"]["content_hash"] for r in self._results],
            "metadatas": [r["metadata"] for r in self._results],
        }


class MappedSink:
    """Returns canned hits: one spot per anchor + one with no coordinates."""

    def __init__(self):
        self._results = [
            {"metadata": {"content_hash": "sm", "venue_name": "SM Pier Tacos",
                          "lat": SANTA_MONICA[0], "lng": SANTA_MONICA[1]}, "distance": 0.1},
            {"metadata": {"content_hash": "lb", "venue_name": "LB Birria",
                          "lat": LB[0], "lng": LB[1]}, "distance": 0.2},
            {"metadata": {"content_hash": "ana", "venue_name": "Anaheim Mazesoba",
                          "lat": ANAHEIM[0], "lng": ANAHEIM[1], "attended": True}, "distance": 0.3},
            {"metadata": {"content_hash": "noc", "venue_name": "Mystery Spot"}, "distance": 0.25},
        ]
        self.collection = _FakeCollection(self._results)

    def query(self, text, k, where=None):
        return self._results


def make_service():
    settings = IngestionSettings(rec_max_distance=0.9, rec_max_results=4)
    return RecommendationService(MappedSink(), settings, geocode_fn=fake_geocode)


class TestOriginExtraction:
    def test_im_at_variants(self):
        assert extract_origin_text("im at long beach tonight") == "long beach"
        assert extract_origin_text("I'm in Downtown LB rn") == "Downtown LB"
        assert extract_origin_text("we're near Anaheim, anything good?") == "Anaheim"
        assert extract_origin_text("tacos around santa monica?") == "santa monica"

    def test_no_place_is_none(self):
        assert extract_origin_text("who wants tacos") is None
        assert extract_origin_text("") is None

    def test_user_locations_from_transcript(self):
        transcript = (
            "nick: im at long beach\n"
            "sam: down!! i'm in anaheim tho\n"
            "jo: I want tacos\n"
        )
        # "tho" is trailing noise and gets stripped from sam's place
        assert user_locations(transcript) == {"nick": "long beach", "sam": "anaheim"}


class TestHaversine:
    def test_lb_to_anaheim_is_plausible(self):
        d = _haversine_km(*LB, *ANAHEIM)
        assert 20 < d < 40          # ~27 km as the crow flies

    def test_zero_distance(self):
        assert _haversine_km(*LB, *LB) == 0


class TestNearMeRanking:
    def test_near_phrase_ranks_by_distance(self):
        service = make_service()
        result = service.recommend("ch1", "tacos near long beach", mode="command")
        names = [r.venue_name for r in result.recommendations]
        # LB first, Anaheim next, Santa Monica after; the no-coords spot sinks last
        assert names[0] == "LB Birria"
        assert names[1] == "Anaheim Mazesoba"
        assert names[-1] == "Mystery Spot"
        assert result.recommendations[0].distance_km == 0
        assert result.recommendations[1].distance_km > 20

    def test_no_location_keeps_relevance_order(self):
        service = make_service()
        result = service.recommend("ch1", "tacos", mode="command")
        assert [r.venue_name for r in result.recommendations][0] == "SM Pier Tacos"
        assert all(r.distance_km is None for r in result.recommendations)

    def test_unknown_place_degrades_gracefully(self):
        service = make_service()
        result = service.recommend("ch1", "tacos near narnia", mode="command")
        assert not result.suppressed
        assert all(r.distance_km is None for r in result.recommendations)

    def test_distance_appears_in_markdown(self):
        service = make_service()
        result = service.recommend("ch1", "tacos near long beach", mode="command")
        assert "km away" in format_recommendations(result.recommendations)


class TestMidpointPlan:
    def _plan(self, transcript, monkeypatch):
        import src.ingestion.serving.recommender as rec_mod

        # keep /plan offline: no Ollama request synthesis
        monkeypatch.setattr(rec_mod, "synthesize_request", lambda t, s: {"vibe": "tacos"})
        return make_service().plan("ch1", transcript)

    def test_two_users_meet_in_the_middle(self, monkeypatch):
        plan = self._plan("nick: im at long beach\nsam: i'm in anaheim\njo: tacos!!", monkeypatch)
        assert "nick (long beach)" in plan.request["midpoint_of"]
        assert "sam (anaheim)" in plan.request["midpoint_of"]
        names = [r.venue_name for r in plan.recommendations]
        # Midpoint of LB+Anaheim: both are near-equidistant; Santa Monica is far
        assert names.index("SM Pier Tacos") > max(
            names.index("LB Birria"), names.index("Anaheim Mazesoba")
        )
        assert all(
            r.distance_km is not None for r in plan.recommendations if r.venue_name != "Mystery Spot"
        )

    def test_one_user_pulls_toward_them(self, monkeypatch):
        plan = self._plan("sam: i'm in anaheim, tacos?", monkeypatch)
        assert plan.request["near"] == "anaheim"
        assert [r.venue_name for r in plan.recommendations][0] == "Anaheim Mazesoba"

    def test_no_locations_no_annotation(self, monkeypatch):
        plan = self._plan("jo: tacos??\nnick: yes", monkeypatch)
        assert "midpoint_of" not in plan.request
        assert "near" not in plan.request


class TestNamePinning:
    def _plan(self, transcript, monkeypatch):
        import src.ingestion.serving.recommender as rec_mod

        monkeypatch.setattr(rec_mod, "synthesize_request", lambda t, s: {"vibe": "tacos"})
        return make_service().plan("ch1", transcript)

    def test_mentioned_venue_is_pinned_first(self, monkeypatch):
        plan = self._plan("nick: LB Birria was so nice last time\njo: down, tacos", monkeypatch)
        first = plan.recommendations[0]
        assert first.venue_name == "LB Birria"
        assert first.pinned is True
        # no duplicate of the pinned spot later in the list
        assert [r.venue_name for r in plan.recommendations].count("LB Birria") == 1

    def test_attended_spots_outrank_untried_ones(self, monkeypatch):
        plan = self._plan("jo: tacos tonight??", monkeypatch)
        names = [r.venue_name for r in plan.recommendations]
        # Anaheim Mazesoba is attended=True → leads the unpinned picks
        assert names[0] == "Anaheim Mazesoba"
        assert plan.recommendations[0].attended is True

    def test_no_mention_no_pins(self, monkeypatch):
        plan = self._plan("jo: tacos tonight??", monkeypatch)
        assert all(not r.pinned for r in plan.recommendations)


# ── Use case 35: the server's home city ranks suggestions when no place is named ──

class TestHomeCityRanking:
    def test_home_city_pulls_nearby_spots_up_and_labels_the_distance(self):
        result = make_service().recommend("ch1", "tacos", mode="command", rerank=False,
                                          home=LB, home_label="Long Beach")
        names = [r.venue_name for r in result.recommendations]
        # SM Pier is the best text match but ~40 km away; LB Birria is at home.
        assert names[0] == "LB Birria" and names[-1] == "Mystery Spot"
        lb = result.recommendations[0]
        assert lb.distance_km == 0 and lb.distance_from == "Long Beach"
        assert "km from Long Beach" in format_recommendations(result.recommendations)

    def test_votes_lift_a_spot(self):
        service = make_service()
        for hit in service.sink._results:
            if hit["metadata"]["content_hash"] == "ana":
                hit["metadata"]["votes"] = 20
        names = [r.venue_name for r in service.recommend(
            "ch1", "tacos", mode="command", rerank=False, home=LB, home_label="Long Beach").recommendations]
        assert names.index("Anaheim Mazesoba") < names.index("SM Pier Tacos")

    def test_a_place_named_in_chat_beats_the_home_city(self):
        result = make_service().recommend("ch1", "tacos near anaheim", mode="command", rerank=False,
                                          home=LB, home_label="Long Beach")
        assert result.recommendations[0].venue_name == "Anaheim Mazesoba"
        assert result.recommendations[0].distance_from == ""      # measured from Anaheim

    def test_no_home_city_keeps_relevance_order(self):
        result = make_service().recommend("ch1", "tacos", mode="command", rerank=False)
        assert result.recommendations[0].venue_name == "SM Pier Tacos"
        assert all(r.distance_km is None for r in result.recommendations)

    def test_plan_uses_the_home_city_when_nobody_says_where_they_are(self, monkeypatch):
        import src.ingestion.serving.recommender as rec_mod

        monkeypatch.setattr(rec_mod, "synthesize_request", lambda t, s: {"vibe": "tacos"})
        monkeypatch.setattr(rec_mod, "rerank_with_llm", lambda q, hits, s: hits)
        plan = make_service().plan("ch1", "jo: tacos??", home=LB, home_label="Long Beach")
        assert plan.recommendations[0].distance_from == "Long Beach"


def test_blended_score_rules():
    from src.ingestion.serving.recommender import blended_score

    top = blended_score(0, 4, 0, None, by_distance=False)
    assert top == 1.0
    # Far away costs at most the full distance weight; beyond HOME_FAR_KM it stops growing.
    assert blended_score(0, 4, 0, 40, by_distance=True) == blended_score(0, 4, 0, 400, by_distance=True)
    assert blended_score(0, 4, 0, 0, by_distance=True) > blended_score(0, 4, 0, 10, by_distance=True)
    assert blended_score(1, 4, 5, None, by_distance=False) > blended_score(1, 4, 0, None, by_distance=False)


def test_recommend_api_passes_the_home_city(monkeypatch):
    """The :8003 endpoint forwards home_lat/lng/city, and ignores impossible coordinates."""
    from fastapi.testclient import TestClient
    from src.ingestion.serving import app as rec_app

    seen = {}

    class Svc:
        def recommend(self, channel_id, message, **kw):
            seen.update(kw)
            from src.ingestion.serving.recommender import RecommendationResult
            return RecommendationResult()

    monkeypatch.setattr(rec_app, "get_service", lambda guild_id="": Svc())
    client = TestClient(rec_app.app)
    client.post("/recommend", json={"channel_id": "1", "message": "tacos",
                                    "home_lat": 33.77, "home_lng": -118.19, "home_city": "Long Beach"})
    assert seen["home"] == (33.77, -118.19) and seen["home_label"] == "Long Beach"
    client.post("/recommend", json={"channel_id": "1", "message": "tacos", "home_lat": 999, "home_lng": 0})
    assert seen["home"] is None