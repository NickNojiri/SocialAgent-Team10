"""Use case 29: SpotBot fetches only Instagram, TikTok and YouTube Shorts links, and
refuses every other link, shorteners included, before any network request."""

import pytest
from fastapi.testclient import TestClient

from src.ingestion.serving import admin, link_policy


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/reel/ABCDE12345/",
    "https://instagram.com/p/ABCDE12345/",
    "https://www.tiktok.com/@user/video/7301234567890123456",
    "https://vm.tiktok.com/ZMabcDEF/",  # TikTok's own short link only leads to TikTok
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "https://youtube.com/shorts/dQw4w9WgXcQ?si=abc",
    "https://youtu.be/dQw4w9WgXcQ",
])
def test_platform_links_are_allowed(url):
    assert link_policy.refusal_reason(url) is None


@pytest.mark.parametrize("url, words", [
    ("https://bit.ly/3xYz9", "shortened"),
    ("https://tinyurl.com/abc123", "shortened"),
    ("https://t.co/AbCdEf", "shortened"),
    ("https://example.com/reel/1", "only reads"),
    ("https://instagram.com.evil.test/reel/1", "only reads"),  # lookalike host
    ("https://notinstagram.com/reel/1", "only reads"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "Shorts"),
    ("https://www.google.com/maps/place/x", "only reads"),
    ("http:///nohost", "no host"),
])
def test_everything_else_is_refused_with_a_reason(url, words):
    reason = link_policy.refusal_reason(url)
    assert reason and words in reason


def test_api_refuses_a_shortener_before_any_capture(monkeypatch):
    """The refusal is a 400 at the API edge: the capture pipeline never runs."""
    ran = []

    async def never(*args, **kwargs):
        ran.append(args)
        return {}

    monkeypatch.setattr(admin, "_run_ingest", never)
    client = TestClient(admin.app)
    r = client.post("/api/ingest", json={"urls": ["https://bit.ly/3xYz9"]})
    assert r.status_code == 400 and "shortened" in r.json()["detail"]
    r = client.post("/api/ingest", json={"urls": ["https://example.com/x"]})
    assert r.status_code == 400 and "only reads" in r.json()["detail"]
    assert ran == []


def test_bot_mirror_matches_the_server_list():
    """app/cards.py can't import src/, so it keeps a copy; the two must agree."""
    import ast
    import pathlib

    tree = ast.parse((pathlib.Path(__file__).parent / "app" / "cards.py").read_text(encoding="utf-8"))
    mirror = next(
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SHORTENER_HOSTS"
    )
    assert frozenset(ast.literal_eval(mirror.args[0])) == link_policy.SHORTENER_HOSTS
