"""Keep capture away from internal addresses (docs/THREAT_MODEL.md T3, Track A #3).

A pasted link, or a redirect it leads to, must never make SpotBot's machine fetch
something on its own network: 127.0.0.1, the router, a cloud metadata address. The
admin API already refuses such links when they're pasted (serving/admin.py); this guards
the fetches themselves:

  - `blocked_reason(url)` checks a URL before the browser opens it. A hostname is looked
    up, and any private, loopback, link-local or reserved answer blocks it.
  - `get_following` / `stream_following` follow redirects one hop at a time and check
    every hop, instead of letting the HTTP client follow them blindly.

A failed DNS lookup stops the request.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from contextlib import contextmanager
from typing import Iterator, Optional
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx

from src.ingestion.serving import link_policy

MAX_REDIRECTS = 5
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_NUMERIC_HOST = re.compile(r"^(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+)){0,3}$", re.I)


class BlockedURL(Exception):
    """A fetch was stopped because it pointed at an internal address."""


def _bad_ip(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


def _literal_ip(host: str) -> Optional[ipaddress._BaseAddress]:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if _NUMERIC_HOST.match(host):          # 127.1, 0x7f.0.0.1 and 2130706433 all mean 127.0.0.1
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    return None


def blocked_reason(url: str, *, resolve: bool = True) -> Optional[str]:
    """Why `url` must not be fetched, or None when it's a public http(s) address."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "malformed URL"
    if parts.scheme not in ("http", "https"):
        return "only http and https links are fetched"
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return "no host"
    if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
        return "internal hostname"
    ip = _literal_ip(host)
    if ip is not None:
        return "internal address" if _bad_ip(ip) else None
    if not resolve:
        return None
    try:
        answers = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return "hostname could not be resolved"
    if not answers:
        return "hostname could not be resolved"
    for *_, sockaddr in answers:
        try:
            if _bad_ip(ipaddress.ip_address(sockaddr[0].split("%")[0])):
                return "resolves to an internal address"
        except ValueError:
            return "unreadable address"
    return None


def _redirect_url(url: str, location: str, *, social: bool = False) -> str:
    if re.search(r"[\s\x00-\x1f\x7f-\x9f\\]", location):
        raise BlockedURL("malformed redirect")
    target = urlsplit(location)
    if social and (
        location.startswith("///")
        or (target.scheme and not target.netloc)
        or re.search(r"(?:^|/)(?:\.|%2e){1,2}(?:/|$)", target.path, re.I)
    ):
        raise BlockedURL("malformed post redirect")
    return urldefrag(urljoin(url, location)).url


async def guard_route(route, *, social_document=None, on_redirect=None, on_refusal=None) -> None:
    """Fetch checked HTTP hops ourselves and only deliver the terminal response."""
    request = route.request
    url = request.url
    try:
        scheme = urlsplit(url).scheme
        if scheme in ("data", "blob", "file", "about"):
            await route.continue_()
            return
        if social_document is None:
            social_document = (
                request.resource_type == "document" and link_policy.refusal_reason(url) is None
            )
        method = request.method
        body = request.post_data_buffer
        headers = request.headers
        for redirects in range(MAX_REDIRECTS + 1):
            # For post documents the pure allowlist runs before DNS.
            if social_document and link_policy.refusal_reason(url):
                if redirects and on_refusal is not None:
                    on_refusal(url)
                break
            if blocked_reason(url):
                break
            response = await route.fetch(
                url=url, method=method, max_redirects=0,
                # Playwright inherits the intercepted body and headers unless
                # given explicit overrides, even when the target URL changes.
                post_data=body if body is not None else b"",
                headers=headers or {"accept": "*/*"},
            )
            location = response.headers.get("location")
            if not (300 <= response.status < 400 and location):
                if redirects and on_redirect is not None:
                    # The session will navigate to this checked URL and consume
                    # this response from memory, so relative resources use its origin.
                    on_redirect(url, response)
                    await route.abort("aborted")
                else:
                    await route.fulfill(response=response)
                return
            destination = _redirect_url(url, location, social=social_document)
            changes_to_get = (
                (response.status in (301, 302) and method == "POST")
                or (response.status == 303 and method not in ("GET", "HEAD"))
            )
            if changes_to_get:
                method, body = "GET", None
                headers = {
                    name: value for name, value in headers.items()
                    if not name.lower().startswith("content-")
                    and name.lower() not in {"expect", "trailer", "transfer-encoding"}
                }
            if urlsplit(url)[:2] != urlsplit(destination)[:2]:
                headers = {
                    name: value for name, value in headers.items()
                    if name.lower() not in {"authorization", "cookie", "host", "proxy-authorization"}
                }
            url = destination
    except Exception:
        # Any DNS, parsing, or route-fetch error closes the route.
        pass
    await route.abort("blockedbyclient")


def _next_hop(resp: httpx.Response, url: str, *, social: bool = False) -> Optional[str]:
    if resp.is_redirect and resp.headers.get("location"):
        return _redirect_url(url, resp.headers["location"], social=social)
    return None


async def get_following(client: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
    """GET `url`, following up to MAX_REDIRECTS redirects, each checked before it's requested."""
    for _ in range(MAX_REDIRECTS + 1):
        resp = await client.get(url, follow_redirects=False, **kw)
        nxt = _next_hop(resp, url, social=True)
        if nxt is None:
            return resp
        reason = link_policy.refusal_reason(nxt) or blocked_reason(nxt)
        if reason:
            raise BlockedURL(f"redirect refused: {reason}")
        url = nxt
    raise BlockedURL("too many redirects")


@contextmanager
def stream_following(url: str, **kw) -> Iterator[httpx.Response]:
    """httpx.stream("GET", …) with the same per-hop check, for downloads."""
    for _ in range(MAX_REDIRECTS + 1):
        with httpx.stream("GET", url, follow_redirects=False, **kw) as resp:
            nxt = _next_hop(resp, url)
            if nxt is None:
                yield resp
                return
        reason = blocked_reason(nxt)
        if reason:
            raise BlockedURL(f"redirect refused: {reason}")
        url = nxt
    raise BlockedURL("too many redirects")
