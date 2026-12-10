"""T3's last gap: a redirect or sub-request *inside* the browser to an internal address.

guard_route is driven with fake Playwright route objects — no browser, no network. DNS
is never consulted: every host here is a literal address or an internal name, except
one public name whose lookup is stubbed.
"""

import asyncio
from types import SimpleNamespace

import pytest

from src.ingestion.browser import url_guard
from src.ingestion.browser.url_guard import MAX_REDIRECTS, guard_route


class FakeResponse:
    def __init__(self, status=200, location=None, body=""):
        self.body = body
        self.status = status
        self.headers = {"location": location} if location else {}


class FakeRoute:
    def __init__(self, url, resource_type="document", response=None, fetch_error=None, *,
                 method="GET", body=None, headers=None):
        self.request = SimpleNamespace(
            url=url, resource_type=resource_type, method=method, post_data_buffer=body,
            headers=headers or {},
        )
        self._response = response or FakeResponse()
        self._fetch_error = fetch_error
        self.outcome = None
        self.requests = []
        self.fetches = []

    async def continue_(self):
        self.outcome = "continue"

    async def abort(self, reason="failed"):
        self.outcome = f"abort:{reason}"

    async def fetch(self, *, url, method, post_data, headers, max_redirects):
        assert max_redirects == 0, "redirects must be walked one hop at a time"
        self.requests.append(url)
        self.fetches.append((url, method, post_data, headers))
        if self._fetch_error:
            raise self._fetch_error
        if url == self.request.url:
            return self._response
        return self.hops.get(url, FakeResponse())

    hops: dict = {}

    async def fulfill(self, response):
        self.outcome = f"fulfill:{response.status}"


def run(route):
    asyncio.run(guard_route(route))
    return route.outcome


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    """reel.example resolves to a public address; nothing else is looked up."""
    def fake(host, *args, **kwargs):
        return [(None, None, None, None, ("93.184.216.34", 0))]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8010/api/forget", "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/", "http://10.0.0.1/", "http://localhost:8003/plan", "http://router.lan/",
])
def test_requests_to_internal_addresses_are_aborted(url):
    assert run(FakeRoute(url)) == "abort:blockedbyclient"
    assert run(FakeRoute(url, resource_type="image")) == "abort:blockedbyclient"


def test_a_redirect_to_an_internal_address_is_stopped_before_the_hop():
    route = FakeRoute("https://reel.example/p/1", response=FakeResponse(302, "http://169.254.169.254/x"))
    assert run(route) == "abort:blockedbyclient"


def test_a_relative_redirect_is_resolved_before_checking():
    route = FakeRoute("http://reel.example/p/1", response=FakeResponse(301, "/p/2"))
    assert run(route) == "fulfill:200"
    assert route.requests == ["http://reel.example/p/1", "http://reel.example/p/2"]


def test_a_later_hop_to_an_internal_address_is_caught():
    route = FakeRoute("https://reel.example/p/1", response=FakeResponse(302, "https://reel.example/p/2"))
    route.hops = {"https://reel.example/p/2": FakeResponse(302, "http://10.0.0.5/admin")}
    assert run(route) == "abort:blockedbyclient"


def test_an_endless_redirect_chain_is_refused():
    route = FakeRoute("https://reel.example/a", response=FakeResponse(302, "/a"))
    route.hops = {"https://reel.example/a": FakeResponse(302, "/a")}
    assert run(route) == "abort:blockedbyclient"
    assert len(route.requests) == MAX_REDIRECTS + 1


@pytest.mark.parametrize("original", [
    "https://www.instagram.com/reel/ABCDE/",
    "https://www.tiktok.com/t/ZMabcDEF/",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
])
def test_platform_redirect_refuses_unsupported_destination_before_dns_or_fetch(monkeypatch, original):
    dns = []
    monkeypatch.setattr(url_guard, "blocked_reason", lambda url: dns.append(url))
    route = FakeRoute(original, response=FakeResponse(302, "https://other.example/video/1"))
    assert run(route) == "abort:blockedbyclient"
    assert route.requests == dns == [original]


def test_tiktok_short_link_checks_each_hop_and_serves_the_final_response():
    original = "https://vm.tiktok.com/ZMabcDEF/"
    middle = "https://www.tiktok.com/@user/video/7301234567890123456"
    route = FakeRoute(original, response=FakeResponse(302, middle))
    route.hops = {middle: FakeResponse(302, "/@user/profile")}
    assert run(route) == "abort:blockedbyclient"
    assert route.requests == [original, middle]

    route = FakeRoute(original, response=FakeResponse(302, middle))
    assert run(route) == "fulfill:200"
    assert route.requests == [original, middle]


@pytest.mark.parametrize("status, original_method, final_method", [
    (301, "POST", "GET"), (302, "POST", "GET"), (302, "PUT", "PUT"),
    (303, "POST", "GET"), (303, "PATCH", "GET"), (303, "GET", "GET"),
    (303, "HEAD", "HEAD"), (307, "POST", "POST"), (308, "POST", "POST"),
])
def test_redirect_method_and_body_match_browser_semantics(status, original_method, final_method):
    original = "https://cdn.example/form"
    final = "https://cdn.example/result"
    body = None if original_method in ("GET", "HEAD") else b"field=value"
    headers = {"Accept": "*/*"}
    if body:
        headers.update({"Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))})
    route = FakeRoute(
        original, resource_type="fetch", response=FakeResponse(status, final),
        method=original_method, body=body, headers=headers,
    )
    assert run(route) == "fulfill:200"
    expected_headers = {"Accept": "*/*"} if final_method != original_method else headers
    assert route.fetches == [
        (original, original_method, body or b"", headers),
        (final, final_method, b"" if final_method != original_method else body or b"", expected_headers),
    ]


def test_later_hops_keep_the_rewritten_method_and_never_fetch_an_unsupported_destination():
    original = "https://www.instagram.com/reel/ABCDE/"
    middle = "https://www.instagram.com/reel/FGHIJ/"
    last = "https://www.instagram.com/reel/KLMNO/"
    route = FakeRoute(original, response=FakeResponse(303, middle), method="POST", body=b"field=value")
    route.hops = {middle: FakeResponse(307, last), last: FakeResponse(308, "https://other.example/page")}
    assert run(route) == "abort:blockedbyclient"
    assert [(url, method, body) for url, method, body, _ in route.fetches] == [
        (original, "POST", b"field=value"), (middle, "GET", b""), (last, "GET", b""),
    ]


def test_cross_origin_redirect_drops_origin_bound_request_headers():
    original = "https://cdn.example/start"
    final = "https://other.example/file"
    route = FakeRoute(original, resource_type="fetch", response=FakeResponse(307, final),
                      method="POST", body=b"field=value",
                      headers={"Host": "cdn.example", "Authorization": "sample", "Content-Type": "text/plain"})
    assert run(route) == "fulfill:200"
    assert route.fetches[-1] == (final, "POST", b"field=value", {"Content-Type": "text/plain"})


def test_failed_dns_check_never_fetches_or_continues(monkeypatch):
    def failed(*args):
        raise OSError("mock DNS failure")

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", failed)
    route = FakeRoute("https://www.instagram.com/reel/ABCDE/")
    assert run(route) == "abort:blockedbyclient"
    assert route.requests == []


def test_public_pages_and_resources_go_through():
    assert run(FakeRoute("https://reel.example/p/1")) == "fulfill:200"
    assert run(FakeRoute("https://cdn.reel.example/a.js", resource_type="script")) == "fulfill:200"


def test_non_http_resources_pass_and_fetch_failures_abort():
    assert run(FakeRoute("data:text/plain,hi")) == "continue"
    assert run(FakeRoute("file:///C:/fixture.html")) == "continue"
    route = FakeRoute("https://reel.example/p/1", fetch_error=OSError("reset"))
    assert run(route) == "abort:blockedbyclient"
    assert route.requests == ["https://reel.example/p/1"]


# ── the same rule in Chromium, with mocked responses ──────────────────────────

@pytest.mark.parametrize("login_wall", [False, True])
def test_real_browser_redirect_hop_is_checked(monkeypatch, login_wall):
    """A real Chromium navigation uses only mocked site responses, including the final page."""
    from playwright.async_api import Route
    from src.ingestion.browser.session_manager import SocialSessionManager
    from src.ingestion.config import IngestionSettings
    from src.ingestion.schemas.results import FetchStatus

    if login_wall:
        original = "https://www.instagram.com/reel/ABCDE/"
        final = "https://www.instagram.com/accounts/login/"
    else:
        original = "https://vm.tiktok.com/ZMabcDEF/"
        final = "https://www.tiktok.com/@user/video/7301234567890123456"
    hits = []
    original_fulfill = Route.fulfill

    async def fake_fetch(self, *, url, method, post_data, headers, max_redirects):
        assert max_redirects == 0 and method == "GET" and post_data == b""
        hits.append(url)
        if url == original:
            return FakeResponse(302, final)
        assert url == final
        return FakeResponse(body="<html><body>checked response</body></html>")

    async def fulfill(self, response):
        # Playwright receives the mocked response as a normal HTTP document.
        await original_fulfill(self, status=response.status, headers=response.headers,
                               body=response.body, content_type="text/html")

    monkeypatch.setattr(Route, "fetch", fake_fetch)
    monkeypatch.setattr(Route, "fulfill", fulfill)

    async def go():
        async with SocialSessionManager(IngestionSettings(settle_timeout_ms=1)) as session:
            return await session.fetch(original)

    result = asyncio.run(go())
    if login_wall:
        assert result.status == FetchStatus.LOGIN_WALL
        assert hits == [original]
    else:
        assert result.final_url == final
        assert "checked response" in (result.html or "")
        assert hits == [original, final]
