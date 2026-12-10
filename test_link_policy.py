"""Feature #14 safe-link policy. Every test is offline; no URL is fetched."""

import ast
import pathlib

import pytest
from fastapi.testclient import TestClient

from src.ingestion.extractors.base import select_extractor
from src.ingestion.serving import admin, link_policy


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/reel/ABCDE12345/",
    "https://instagram.com/p/ABCDE12345/?igsh=tracking",
    "https://m.instagram.com/reels/ABCDE12345/",
    "https://instagr.am/tv/ABCDE12345/",
    "https://www.tiktok.com/@user.name/video/7301234567890123456",
    "https://www.tiktok.com/t/ZMabcDEF/",
    "https://www.tiktok.com/v/7301234567890123456/",
    "https://vm.tiktok.com/ZMabcDEF/",
    "https://vt.tiktok.com/ZMabcDEF/",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "https://m.youtube.com/shorts/aBc123XyZ_9?si=tracking",
])
def test_exact_platform_link_shapes_are_allowed(url):
    assert link_policy.refusal_reason(url) is None
    assert select_extractor(url).name == link_policy.platform(url).lower()


@pytest.mark.parametrize("url, words", [
    ("https://bit.ly/3xYz9", "shortened"),
    ("https://youtu.be/dQw4w9WgXcQ", "shortened"),
    ("https://example.com/reel/ABCDE", "only reads"),
    ("https://instagram.com.evil.test/reel/ABCDE", "only reads"),
    ("https://evilinstagram.com/reel/ABCDE", "only reads"),
    ("https://evil.instagram.com/reel/ABCDE", "only reads"),
    ("https://youtube.com.evil.test/shorts/dQw4w9WgXcQ", "only reads"),
    ("https://www.instagram.com/someprofile/", "profile"),
    ("https://www.instagram.com/reel/x/extra", "reel or post"),
    ("https://www.tiktok.com/@user", "profile"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "Shorts"),
    ("https://www.youtube.com/shorts/too-short", "Shorts"),
    ("https://www.instagram.com/spotbot-dm/18000000000000001/", "verified webhook"),
    ("javascript:alert(1)", "public http"),
    ("file:///etc/passwd", "public http"),
    ("https://user@www.instagram.com/reel/ABCDE/", "public http"),
    ("https://www.instagram.com:8443/reel/ABCDE/", "public http"),
    ("http:///nohost", "public http"),
    ("https:///www.instagram.com/reel/ABCDE/", "public http"),
    ("https://www.instagram.com/other/../reel/ABCDE/", "reel or post"),
    ("https://www.instagram.com/%2E%2E/reel/ABCDE/", "reel or post"),
    ("https://www.insta\tgram.com/reel/ABCDE/", "public http"),
    ("https://www.instagram.com./reel/ABCDE/", "public http"),
    ("https://[bad/reel/ABCDE/", "public http"),
    ("https://www.m.youtube.com/shorts/dQw4w9WgXcQ", "only reads"),
    ("https://www.tiktok.com/@user/video/١٢٣", "video link"),
])
def test_deceptive_malformed_and_unsupported_links_are_refused(url, words):
    reason = link_policy.refusal_reason(url)
    assert reason and words.lower() in reason.lower()
    assert select_extractor(url).name == "generic"


@pytest.mark.parametrize("path", ["/api/ingest", "/api/jobs"])
@pytest.mark.parametrize("url", [
    "https://instagram.com.evil.test/reel/ABCDE",
    "https:///www.instagram.com/reel/ABCDE/",
    "https://www.instagram.com/other/../reel/ABCDE/",
    "https://www.insta\tgram.com/reel/ABCDE/",
    "https://[bad/reel/ABCDE/",
])
def test_both_capture_endpoints_refuse_before_any_processing(path, url, monkeypatch):
    """A bad paste cannot reach DNS, the browser, pipeline, or queue."""
    from src.ingestion.browser import ig_embed, url_guard
    from src.ingestion.browser.session_manager import SocialSessionManager
    from src.ingestion.pipeline import transcriber

    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("unsupported input reached capture processing")

    class NoQueue:
        find_active = forbidden
        submit = forbidden

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(ig_embed.httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(transcriber.httpx, "stream", forbidden)
    monkeypatch.setattr(SocialSessionManager, "fetch", forbidden)
    monkeypatch.setattr(SocialSessionManager, "__aenter__", forbidden)
    monkeypatch.setattr(admin, "_run_ingest", forbidden)
    monkeypatch.setattr(admin, "_jobs", NoQueue())

    response = TestClient(admin.app).post(path, json={"urls": [url]})
    assert response.status_code == 400
    assert "refusing to capture" in response.json()["detail"]
    assert calls == []


def test_capture_refusal_omits_login_and_query_values(monkeypatch):
    events = []
    monkeypatch.setattr(admin._security, "record", lambda kind, **event: events.append(event))
    marker = "mock-private-value"
    url = f"https://reader:{marker}@www.instagram.com/reel/ABCDE/?tracking={marker}"
    response = TestClient(admin.app).post("/api/ingest", json={"urls": [url]})
    assert response.status_code == 400
    assert marker not in response.json()["detail"]
    assert len(events) == 1 and marker not in events[0]["reason"]


def test_bot_mirror_matches_the_server_shortener_list():
    """app/cards.py can't import src/, so its small mirror must stay in step."""
    tree = ast.parse((pathlib.Path(__file__).parent / "app" / "cards.py").read_text(encoding="utf-8"))
    mirror = next(
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SHORTENER_HOSTS"
    )
    assert frozenset(ast.literal_eval(mirror.args[0])) == link_policy.SHORTENER_HOSTS


def test_admin_page_checks_the_guard_before_its_api_request():
    block = admin._PAGE.split("async function addUrls()", 1)[1].split("async function vote", 1)[0]
    assert block.index("captureRefusal(u)") < block.index("fetch('/api/ingest'")
