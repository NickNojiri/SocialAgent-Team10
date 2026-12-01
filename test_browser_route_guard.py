"""T3's last gap: a redirect or sub-request *inside* the browser to an internal address.

guard_route is driven with fake Playwright route objects — no browser, no network. DNS
is never consulted: every host here is a literal address or an internal name, except
one public name whose lookup is stubbed.
"""

import asyncio

import pytest

from src.ingestion.browser import url_guard
from src.ingestion.browser.url_guard import guard_route


class FakeResponse:
    def __init__(self, status=200, location=None):
        self.status = status
        self.headers = {"location": location} if location else {}


class FakeRoute:
    def __init__(self, url, resource_type="document", response=None, fetch_error=None):
        self.request = type("Req", (), {"url": url, "resource_type": resource_type})()
        self._response = response or FakeResponse()
        self._fetch_error = fetch_error
        self.outcome = None

    async def continue_(self):
        self.outcome = "continue"

    async def abort(self, reason="failed"):
        self.outcome = f"abort:{reason}"

    async def fetch(self, url=None, max_redirects=None):
        assert max_redirects == 0, "redirects must be walked one hop at a time"
        if self._fetch_error:
            raise self._fetch_error
        if url is None:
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
    real = url_guard.socket.getaddrinfo

    def fake(host, *args, **kwargs):
        if host == "reel.example":
            return [(None, None, None, None, ("93.184.216.34", 0))]
        return real(host, *args, **kwargs)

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
    assert run(route) == "fulfill:301"           # the whole chain is safe: Chromium may follow it


def test_a_later_hop_to_an_internal_address_is_caught():
    route = FakeRoute("https://reel.example/p/1", response=FakeResponse(302, "https://reel.example/p/2"))
    route.hops = {"https://reel.example/p/2": FakeResponse(302, "http://10.0.0.5/admin")}
    assert run(route) == "abort:blockedbyclient"


def test_an_endless_redirect_chain_is_refused():
    route = FakeRoute("https://reel.example/a", response=FakeResponse(302, "/a"))
    route.hops = {"https://reel.example/a": FakeResponse(302, "/a")}
    assert run(route) == "abort:blockedbyclient"


def test_public_pages_and_resources_go_through():
    assert run(FakeRoute("https://reel.example/p/1")) == "fulfill:200"
    assert run(FakeRoute("https://cdn.reel.example/a.js", resource_type="script")) == "continue"


def test_non_http_schemes_and_fetch_failures_are_left_to_the_browser():
    assert run(FakeRoute("data:text/plain,hi")) == "continue"
    assert run(FakeRoute("file:///C:/fixture.html")) == "continue"
    assert run(FakeRoute("https://reel.example/p/1", fetch_error=OSError("reset"))) == "continue"


# ── the same rule in a real Chromium, against a local server ──────────────────

def test_real_browser_redirect_hop_is_checked(monkeypatch):
    """Chromium must send the hop after a fulfilled redirect back through guard_route.
    The local server stands in for the internet; /secret stands in for an internal
    address (the patched rule blocks only that path), so the test needs no network."""
    import http.server
    import threading

    from src.ingestion.browser import session_manager
    from src.ingestion.browser.session_manager import SocialSessionManager
    from src.ingestion.config import IngestionSettings

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            hops = {"/start": "/middle", "/middle": "/secret"}
            if self.path in hops:
                self.send_response(302)
                self.send_header("Location", hops[self.path])
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>internal</body></html>")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def only_secret(url, *, resolve=True):
        return "internal address" if "/secret" in url else None

    monkeypatch.setattr(url_guard, "blocked_reason", only_secret)
    monkeypatch.setattr(session_manager, "blocked_reason", only_secret)

    async def go():
        async with SocialSessionManager(IngestionSettings()) as session:
            ok = await session.fetch(f"http://127.0.0.1:{port}/page")
            await session.fetch(f"http://127.0.0.1:{port}/start")
            return ok

    try:
        ok = asyncio.run(go())
    finally:
        server.shutdown()
    assert "internal" in (ok.html or "")             # an allowed page still loads
    # /start → /middle is allowed and handed to Chromium; Chromium's next hop came back
    # through the guard, which saw /middle point at /secret and stopped it.
    assert hits == ["/page", "/start", "/middle"]