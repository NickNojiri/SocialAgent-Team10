"""Track B #6: the place-or-not gate, precision first. Handmade posts, no network."""

from datetime import datetime, timezone

from src.ingestion.pipeline.normalizer import normalize, vague_reason, venue_grounded
from src.ingestion.schemas.snapshot import RawPostSnapshot

NOW = datetime.now(timezone.utc)


def raw(caption="", **kw) -> RawPostSnapshot:
    return RawPostSnapshot(source_url="https://www.instagram.com/reel/X/", platform="instagram",
                           extractor="test", fetched_at=NOW, caption=caption, **kw)


class TestGrounding:
    def test_names_found_anywhere_in_the_post_count(self):
        post = raw("so good", author_handle="casalomalb", location_text="Long Beach, CA",
                   transcript="we went to Café Dulcé", hashtags=["tacos"])
        assert venue_grounded("Casa Loma", post)              # from the handle's letters
        assert venue_grounded("cafe dulce", post)             # accents, case, spacing ignored
        assert venue_grounded("Long Beach", post)
        assert not venue_grounded("Taco Bell", post)
        assert not venue_grounded("", post) and not venue_grounded(None, post)

    def test_an_invented_venue_never_reaches_the_card(self, monkeypatch):
        """If any slot ever produced a name the post doesn't contain, it's dropped."""
        from src.ingestion.pipeline import normalizer

        real = normalizer.venue_grounded
        monkeypatch.setattr(normalizer, "venue_grounded",
                            lambda venue, r: False if venue else real(venue, r))
        cand = normalize(raw("dinner at Casa Loma in Long Beach"))
        assert cand["venue_name"] is None and cand["venue_slot"] == "none"
        assert cand["venue_confidence"] == 0.0

    def test_grounded_venues_are_untouched(self):
        cand = normalize(raw("dinner at Casa Loma in Long Beach"))
        assert cand["venue_name"] == "Casa Loma"


class TestRules:
    def _reason(self, post, venue=None, places=(), times=(), slot="none"):
        cand = normalize(post)
        geo = cand["geo"]
        geo.place_names = list(places)
        return vague_reason(post, venue, geo, cand["category"], list(times), slot)

    def test_each_rule_has_a_name(self):
        recipe = raw("Ingredients: 2 cups flour, 1 tbsp sugar, 3 tsp salt. Follow for more recipes")
        assert self._reason(recipe) == "recipe"
        assert self._reason(raw("any caption"), slot="list") == "list_roundup"

    def test_a_tourism_board_naming_a_place_is_about_that_place(self):
        post = raw("the best tacos in town", author_handle="visitlongbeach")
        assert self._reason(post) == "tourism_account"                       # nothing named: a promo
        assert self._reason(post, places=["Long Beach"]) is None            # a named place: keep
        assert self._reason(post, venue="Casa Loma", slot="bare_mention") is None

    def test_lock_it_down_is_not_hype(self):
        """In a group chat "lock it down" means "we're going", not an ad."""
        assert self._reason(raw("tacos tonight, lock it down")) is None
        assert self._reason(raw("tacos tonight, link in bio")) == "hype_teaser"


def test_calibration_script_runs_on_train_and_refuses_test(capsys):
    import sys
    from pathlib import Path

    import pytest

    sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
    import calibrate_place_gate

    with pytest.raises(SystemExit):
        calibrate_place_gate.main(["--split", "test"])
    capsys.readouterr()
    assert calibrate_place_gate.main([]) == 0
    out = capsys.readouterr().out
    assert "PLACE-OR-NOT GATE — train" in out and "calibrated cutoff" in out
    assert "dropped real place" in out or "precision       : 100" in out
