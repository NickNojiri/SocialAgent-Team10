"""Cross-tenant authorization tests for the catalog API (:8010) and the
recommend service (:8003).

Before signed tenant keys, `guild_id` was a plain request field: anything that
could reach the ports could read, wipe, or stuff votes in any guild's catalog by
naming its id. These tests pin that shut, endpoint by endpoint
(docs/THREAT_MODEL.md T2).

The Chroma store is stubbed out — this is about the authorization gate, so a
test must fail on a 200, not on whether the database happened to be reachable.
"""

import ast
import hmac
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.ingestion.serving.admin as admin
import src.ingestion.serving.app as serving_app
from src.ingestion.serving.capture_limits import CaptureRateLimiter
from src.ingestion.serving.feedback import FeedbackStore
from src.ingestion.serving.gists import GistStore
from src.ingestion.serving.guild_settings import GuildSettingsStore
from src.ingestion.serving.jobs import JobQueue
from src.ingestion.serving.imports import ImportBacklog
from src.ingestion.serving.match import MatchRooms
from src.ingestion.serving.time_to_card import TimeToCardLog
from src.ingestion.serving.tenant_auth import (
    ACCEPT_V1_ENV_VAR, ENV_VAR, KIND_CALL, KIND_LINK, SCOPE_GUEST, SCOPE_READ, mint_token, verify_token,
)
from src.ingestion.sources.ig_webhook import SharedPost, SharedPostStore, dm_key_url

KEY = "0" * 64
MINE = "111111111111111111"
THEIRS = "222222222222222222"
ME = "user-me"
YOU = "user-you"
EVENT = "abc123"

# Explicit inventory for the tenant-auth attack suite. Keep this in sync with
# scripts/bench_admin_authz.py whenever a protected route is added or removed.
PROTECTED_ROUTES = {
    ("GET", "/api/events"),
    ("POST", "/api/ingest"),
    ("POST", "/api/jobs"),
    ("GET", "/api/jobs"),
    ("GET", "/api/jobs/{job_id}"),
    ("POST", "/api/manual"),
    ("POST", "/api/events/{event_id}/edit"),
    ("POST", "/api/events/{event_id}/lock"),
    ("GET", "/api/followups"),
    ("POST", "/api/events/{event_id}/went"),
    ("GET", "/api/nights"),
    ("GET", "/api/settings"),
    ("PUT", "/api/settings"),
    ("POST", "/api/feedback"),
    ("POST", "/api/survey"),
    ("GET", "/api/survey"),
    ("POST", "/api/time-to-card"),
    ("POST", "/api/forget"),
    ("DELETE", "/api/events/{event_id}"),
    ("POST", "/api/events/{event_id}/vote"),
    ("GET", "/api/gists"),
    ("POST", "/api/events/{event_id}/not-a-place"),
    ("POST", "/api/gists/{gid}/restore"),
    ("POST", "/api/events/{event_id}/rsvp"),
    ("POST", "/api/events/{event_id}/poll"),
    ("POST", "/api/events/{event_id}/poll/vote"),
    ("POST", "/api/invite"),
    ("POST", "/api/import"),
    ("GET", "/api/import"),
    ("POST", "/api/match"),
    ("GET", "/api/match/{room}"),
    ("POST", "/api/match/{room}/{step}"),
    ("POST", "/recommend"),
    ("POST", "/plan"),
    ("GET", "/share"),
}
INTENTIONALLY_UNSCOPED_ROUTES = {
    ("GET", "/api/stats"),  # Operator counts; documented local-bind carve-out (T8).
}


def test_protected_route_inventory_matches_apps():
    """New tenant-scoped routes must be added to the attack inventory."""
    admin_routes = {
        (method, route.path)
        for route in admin.app.routes
        for method in getattr(route, "methods", set())
        if method in {"GET", "POST", "PUT", "DELETE"}
        and route.path.startswith(("/api/", "/share"))
    }
    serving_routes = {
        (method, route.path)
        for route in serving_app.app.routes
        for method in getattr(route, "methods", set())
        if method in {"GET", "POST", "PUT", "DELETE"}
        and route.path in {"/recommend", "/plan"}
    }
    assert admin_routes | serving_routes == PROTECTED_ROUTES | INTENTIONALLY_UNSCOPED_ROUTES


def test_every_protected_route_has_a_benchmark_attack_case():
    benchmark_path = Path(__file__).parent / "scripts" / "bench_admin_authz.py"
    benchmark = ast.parse(benchmark_path.read_text(encoding="utf-8"))
    run_function = next(
        node for node in benchmark.body
        if isinstance(node, ast.FunctionDef) and node.name == "run"
    )
    forged_assignment = next(
        node for node in run_function.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "forged" for target in node.targets)
    )

    attack_routes = set()
    for case in forged_assignment.value.elts:
        assert isinstance(case, ast.Tuple) and len(case.elts) == 4
        assert isinstance(case.elts[2], ast.Constant) and isinstance(case.elts[2].value, str)
        assert isinstance(case.elts[3], ast.Lambda)
        attack_routes.add((ast.literal_eval(case.elts[0]), ast.literal_eval(case.elts[1])))

    uncovered = PROTECTED_ROUTES - attack_routes
    assert not uncovered, f"protected routes without benchmark attack cases: {sorted(uncovered)}"


class StubCollection:
    """Just enough Chroma for the endpoints to return 200 when authorized."""

    def get(self, ids=None, include=None):
        meta = {"venue_name": "Stub", "votes": 0, "category": "other"}
        if ids is not None:
            return {"ids": list(ids), "metadatas": [dict(meta)], "documents": ["d"]}
        return {"ids": [EVENT], "metadatas": [dict(meta)], "documents": ["d"]}

    def delete(self, ids=None):
        return None

    def update(self, **kwargs):
        return None

    def add(self, **kwargs):
        return None


class StubSink:
    def __init__(self):
        self.collection = StubCollection()

    def embedder(self, texts):
        return [[0.0] * 4 for _ in texts]

    def add(self, record):
        return "new-id"

    def write(self, result):
        # Only reached if an ingest gets past the gate — which is the bug this
        # suite exists to prevent.
        return None


async def _never_ingest(urls, guild_id, on_stage):
    raise AssertionError("an unauthorized capture reached the pipeline")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_VAR, KEY)
    monkeypatch.setattr(admin, "_sink_for", lambda guild_id="", **_: StubSink())
    monkeypatch.setattr(admin, "_purge_catalog", lambda guild_id: {"spots": 0})
    monkeypatch.setattr(admin, "_jobs", JobQueue(_never_ingest))
    monkeypatch.setattr(admin, "_capture_limits", CaptureRateLimiter())
    monkeypatch.setattr(admin, "_guild_settings", GuildSettingsStore(tmp_path / "settings"))
    monkeypatch.setattr(admin, "_feedback", FeedbackStore(tmp_path / "feedback"))
    monkeypatch.setattr(admin, "_geocode_city", lambda city: None)      # never the network
    monkeypatch.setattr(admin, "_time_to_card", TimeToCardLog(tmp_path / "ttc.jsonl"))
    monkeypatch.setattr(admin, "_gists", GistStore(tmp_path / "gists"))
    monkeypatch.setattr(admin, "_TAPS", tmp_path / "taps.jsonl")
    monkeypatch.setattr(admin, "describe_post", lambda *a, **k: None)   # never Ollama
    monkeypatch.setattr(admin, "_imports", ImportBacklog())
    monkeypatch.setattr(admin, "_matches", MatchRooms())
    with TestClient(admin.app) as c:
        yield c


def hdr(token):
    return {"X-Tenant-Token": token} if token else {}


# ── read ─────────────────────────────────────────────────────────────────────


def test_read_with_valid_token(client):
    r = client.get(f"/api/events?guild_id={MINE}", headers=hdr(mint_token(MINE)))
    assert r.status_code == 200


def test_read_with_read_scoped_token(client):
    token = mint_token(MINE, scope=SCOPE_READ)
    assert client.get(f"/api/events?guild_id={MINE}", headers=hdr(token)).status_code == 200


def test_read_without_token_rejected(client):
    assert client.get(f"/api/events?guild_id={MINE}").status_code == 403


def test_read_with_other_guilds_token_rejected(client):
    """The core bug: a token for my guild must not open yours."""
    r = client.get(f"/api/events?guild_id={THEIRS}", headers=hdr(mint_token(MINE)))
    assert r.status_code == 403


def test_dm_stash_is_a_tenant_too(client):
    """DM captures live under 'dm-<user id>' — not the open legacy catalog."""
    assert client.get("/api/events?guild_id=dm-42").status_code == 403
    assert client.get("/api/events?guild_id=dm-42", headers=hdr(mint_token("dm-42"))).status_code == 200


def test_nights_requires_token(client):
    assert client.get(f"/api/nights?guild_id={MINE}").status_code == 403
    assert client.get(f"/api/nights?guild_id={MINE}", headers=hdr(mint_token(MINE))).status_code == 200


# ── delete ───────────────────────────────────────────────────────────────────


def test_delete_with_valid_token(client):
    r = client.delete(f"/api/events/{EVENT}?guild_id={MINE}", headers=hdr(mint_token(MINE)))
    assert r.status_code == 200


def test_delete_without_token_rejected(client):
    assert client.delete(f"/api/events/{EVENT}?guild_id={MINE}").status_code == 403


def test_delete_with_other_guilds_token_rejected(client):
    r = client.delete(f"/api/events/{EVENT}?guild_id={THEIRS}", headers=hdr(mint_token(MINE)))
    assert r.status_code == 403


def test_delete_with_read_scoped_token_rejected(client):
    """A share link must never be able to wipe a catalog."""
    token = mint_token(MINE, scope=SCOPE_READ)
    r = client.delete(f"/api/events/{EVENT}?guild_id={MINE}", headers=hdr(token))
    assert r.status_code == 403


# ── vote / went: signed over the acting user ────────────────────────────────


def vote(client, token, *, guild=MINE, user_id=ME, delta=1):
    return client.post(
        f"/api/events/{EVENT}/vote?guild_id={guild}",
        json={"delta": delta, "user_id": user_id, "user_name": user_id},
        headers=hdr(token),
    )


def test_vote_as_self(client):
    assert vote(client, mint_token(MINE, user_id=ME)).status_code == 200


def test_vote_as_another_user_rejected(client):
    """Token signed for ME must not authorize a vote claiming to be YOU."""
    assert vote(client, mint_token(MINE, user_id=ME), user_id=YOU).status_code == 403


def test_unvote_as_another_user_rejected(client):
    """Same guard on delta=-1 — otherwise you could strip someone's vote."""
    assert vote(client, mint_token(MINE, user_id=ME), user_id=YOU, delta=-1).status_code == 403


def test_vote_without_token_rejected(client):
    assert vote(client, None).status_code == 403


# ── the "not a place" list ───────────────────────────────────────────────────


def test_gists_read_needs_this_servers_token(client):
    url = f"/api/gists?guild_id={MINE}"
    assert client.get(url, headers=hdr(mint_token(MINE, scope=SCOPE_READ))).status_code == 200
    assert client.get(url).status_code == 403
    assert client.get(url, headers=hdr(mint_token(THEIRS))).status_code == 403


def not_a_place(client, token, *, guild=MINE, user_id=ME):
    return client.post(f"/api/events/{EVENT}/not-a-place?guild_id={guild}",
                       json={"user_id": user_id}, headers=hdr(token))


def test_not_a_place_is_signed_over_the_acting_user(client):
    assert not_a_place(client, None).status_code == 403
    assert not_a_place(client, mint_token(MINE)).status_code == 403            # no user in the token
    assert not_a_place(client, mint_token(MINE, user_id=ME), user_id=YOU).status_code == 403
    assert not_a_place(client, mint_token(MINE, user_id=ME), guild=THEIRS).status_code == 403
    assert not_a_place(client, mint_token(MINE, user_id=ME)).status_code == 200


def test_restore_is_signed_over_the_acting_user(client):
    gid = not_a_place(client, mint_token(MINE, user_id=ME)).json()["id"]
    url = f"/api/gists/{gid}/restore?guild_id={MINE}"
    assert client.post(url, json={"user_id": ME}).status_code == 403
    assert client.post(url, json={"user_id": YOU}, headers=hdr(mint_token(MINE, user_id=ME))).status_code == 403
    assert client.post(f"/api/gists/{gid}/restore?guild_id={THEIRS}", json={"user_id": ME},
                       headers=hdr(mint_token(MINE, user_id=ME))).status_code == 403
    assert client.post(url, json={"user_id": ME}, headers=hdr(mint_token(MINE, user_id=ME))).status_code == 200


def went(client, token, *, user_id=ME, happened=True):
    return client.post(
        f"/api/events/{EVENT}/went?guild_id={MINE}",
        json={"user_id": user_id, "user_name": user_id, "happened": happened},
        headers=hdr(token),
    )


def test_went_as_self(client):
    assert went(client, mint_token(MINE, user_id=ME)).status_code == 200


def test_went_as_another_user_rejected(client):
    """Two confirmations from different people make a night — no confirming as someone else."""
    assert went(client, mint_token(MINE, user_id=ME), user_id=YOU).status_code == 403
    assert went(client, mint_token(MINE, user_id=ME), user_id=YOU, happened=False).status_code == 403


# ── writes that name the tenant in the body ─────────────────────────────────


@pytest.mark.parametrize(
    "path, body",
    [
        ("/api/manual", {"venue": "Casa Loma", "theme": "birria tacos"}),
        (f"/api/events/{EVENT}/edit", {"venue": "Casa Loma", "theme": "birria tacos"}),
        (f"/api/events/{EVENT}/lock", {"channel_id": "1", "end_epoch": 1_800_000_000}),
    ],
)
def test_body_tenant_writes(client, path, body):
    assert client.post(path, json={**body, "guild_id": MINE}).status_code == 403
    assert client.post(path, json={**body, "guild_id": THEIRS}, headers=hdr(mint_token(MINE))).status_code == 403
    read_only = mint_token(MINE, scope=SCOPE_READ)
    assert client.post(path, json={**body, "guild_id": MINE}, headers=hdr(read_only)).status_code == 403
    assert client.post(path, json={**body, "guild_id": MINE}, headers=hdr(mint_token(MINE))).status_code == 200


def test_settings_writes_are_tenant_scoped(client):
    """/setup saves a server's drop channel and home city (Track C #8)."""
    body = {"guild_id": MINE, "home_city": "Long Beach, CA"}
    assert client.put("/api/settings", json=body).status_code == 403
    assert client.put("/api/settings", json={**body, "guild_id": THEIRS},
                      headers=hdr(mint_token(MINE))).status_code == 403
    assert client.put("/api/settings", json=body,
                      headers=hdr(mint_token(MINE, scope=SCOPE_READ))).status_code == 403
    assert client.put("/api/settings", json=body, headers=hdr(mint_token(MINE))).status_code == 200


def test_settings_reads_need_the_full_token(client):
    """A share link goes to people outside the server; it doesn't get the settings."""
    url = f"/api/settings?guild_id={MINE}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers=hdr(mint_token(THEIRS))).status_code == 403
    assert client.get(url, headers=hdr(mint_token(MINE, scope=SCOPE_READ))).status_code == 403
    assert client.get(url, headers=hdr(mint_token(MINE))).status_code == 200


@pytest.mark.parametrize("path, body", [
    ("/api/feedback", {"kind": "idea", "text": "a map view"}),
    ("/api/survey", {"answers": [3] * 10, "participant": "P1"}),
    ("/api/time-to-card", {"seconds": 42.0, "outcome": "card"}),
])
def test_feedback_and_survey_writes_are_tenant_scoped(client, path, body):
    """#20: nobody can stuff another server's survey results or feedback."""
    assert client.post(path, json={**body, "guild_id": MINE}).status_code == 403
    assert client.post(path, json={**body, "guild_id": THEIRS}, headers=hdr(mint_token(MINE))).status_code == 403
    read_only = mint_token(MINE, scope=SCOPE_READ)
    assert client.post(path, json={**body, "guild_id": MINE}, headers=hdr(read_only)).status_code == 403
    assert client.post(path, json={**body, "guild_id": MINE}, headers=hdr(mint_token(MINE))).status_code == 200


def test_survey_results_need_the_full_token(client):
    url = f"/api/survey?guild_id={MINE}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers=hdr(mint_token(THEIRS))).status_code == 403
    assert client.get(url, headers=hdr(mint_token(MINE, scope=SCOPE_READ))).status_code == 403
    assert client.get(url, headers=hdr(mint_token(MINE))).status_code == 200


def test_deleting_a_servers_data_is_tenant_scoped(client):
    """#21's one-command delete: the most destructive call in the API."""
    def forget(guild, token):
        return client.post("/api/forget", json={"guild_id": guild, "confirm": guild}, headers=hdr(token))

    assert forget(MINE, None).status_code == 403
    assert forget(THEIRS, mint_token(MINE)).status_code == 403
    assert forget(MINE, mint_token(MINE, scope=SCOPE_READ)).status_code == 403
    assert forget(MINE, mint_token(MINE)).status_code == 200


def test_followups_needs_write_scope(client):
    """It marks events as prompted — a read-only share token must not swallow them."""
    url = f"/api/followups?guild_id={MINE}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers=hdr(mint_token(MINE, scope=SCOPE_READ))).status_code == 403
    assert client.get(url, headers=hdr(mint_token(MINE))).status_code == 200


# ── capture: sync and async ─────────────────────────────────────────────────


def test_ingest_without_token_rejected(client):
    r = client.post(
        "/api/ingest",
        json={"urls": ["https://www.instagram.com/reel/test1"], "guild_id": MINE, "user_id": ME},
    )
    assert r.status_code == 403


def test_ingest_with_other_guilds_token_rejected(client):
    r = client.post(
        "/api/ingest",
        json={"urls": ["https://www.instagram.com/reel/test1"], "guild_id": THEIRS, "user_id": ME},
        headers=hdr(mint_token(MINE, user_id=ME)),
    )
    assert r.status_code == 403


def test_job_submit_requires_token(client):
    body = {"urls": ["https://www.instagram.com/reel/test1"], "guild_id": MINE, "user_id": ME}
    assert client.post("/api/jobs", json=body).status_code == 403
    assert client.post(
        "/api/jobs",
        json={**body, "guild_id": THEIRS},
        headers=hdr(mint_token(MINE, user_id=ME)),
    ).status_code == 403


def test_capture_user_identity_is_signed(client):
    """Changing user_id must invalidate the token instead of selecting a fresh counter."""
    body = {"urls": ["https://www.instagram.com/reel/test1"], "guild_id": MINE, "user_id": YOU}
    response = client.post(
        "/api/jobs", json=body, headers=hdr(mint_token(MINE, user_id=ME))
    )
    assert response.status_code == 403


@pytest.mark.parametrize("endpoint", ["/api/ingest", "/api/jobs"])
def test_capture_authentication_precedes_url_validation(client, monkeypatch, endpoint):
    calls = []
    monkeypatch.setattr(admin, "_ingest_urls", lambda *a, **kw: calls.append("validation"))
    monkeypatch.setattr(admin._jobs, "find_active", lambda *a: calls.append("queue"))
    monkeypatch.setattr(admin, "_run_ingest", lambda *a: calls.append("pipeline"))
    body = {"urls": ["https:///www.instagram.com/reel/ABCDE/"], "guild_id": MINE, "user_id": ME}
    assert client.post(endpoint, json=body).status_code == 403
    assert calls == []


def test_only_verified_webhook_identity_can_submit_a_stored_synthetic_url(client, monkeypatch, tmp_path):
    synthetic = dm_key_url("18000000000000001")
    store = SharedPostStore(tmp_path / "shared")
    store.put(SharedPost(synthetic, "sender", "ig_reel", "Best tacos", "18000000000000001",
                         "https://lookaside.fbsbx.com/video.mp4"))
    monkeypatch.setattr(admin, "_shared_posts", store)

    async def fake_ingest(urls, guild_id, on_stage=None):
        return {"added": 1, "rejected": 0, "unreadable": 0, "events": [], "log": []}

    monkeypatch.setattr(admin, "_run_ingest", fake_ingest)
    monkeypatch.setattr(admin._jobs, "_run", fake_ingest)
    webhook_user = "ig:0123456789abcdef"
    body = {"urls": [synthetic], "guild_id": MINE, "user_id": webhook_user}
    token = mint_token(MINE, user_id=webhook_user, kind=KIND_CALL)
    assert client.post("/api/ingest", json=body, headers=hdr(token)).status_code == 200
    assert client.post("/api/jobs", json=body, headers=hdr(token)).status_code == 202

    public_body = {**body, "user_id": ME}
    refused = client.post("/api/ingest", json=public_body, headers=hdr(mint_token(MINE, user_id=ME)))
    assert refused.status_code == 400 and "verified webhook" in refused.json()["detail"]

    missing = {**body, "urls": [dm_key_url("not-stored")]}
    refused = client.post("/api/ingest", json=missing, headers=hdr(token))
    assert refused.status_code == 400 and "verified webhook" in refused.json()["detail"]

    monkeypatch.setenv(ACCEPT_V1_ENV_VAR, "1")
    legacy_payload = f"v1\nrw\n{MINE}\n{webhook_user}".encode()
    legacy = hmac.digest(KEY.encode(), legacy_payload, "sha256").hex()
    for endpoint in ("/api/ingest", "/api/jobs"):
        assert client.post(endpoint, json={**body, "guild_id": ""}).status_code == 400
        member = mint_token(MINE, user_id=webhook_user, kind=KIND_LINK)
        assert client.post(endpoint, json=body, headers=hdr(member)).status_code == 400
        assert client.post(endpoint, json=body, headers=hdr(legacy)).status_code == 400
        expired = mint_token(MINE, user_id=webhook_user, kind=KIND_CALL, now=0)
        assert client.post(endpoint, json=body, headers=hdr(expired)).status_code == 403
        assert client.post(endpoint, json=missing, headers=hdr(token)).status_code == 400


@pytest.mark.asyncio
async def test_synthetic_post_that_disappears_after_admission_stops_before_the_pipeline(monkeypatch, tmp_path):
    url = dm_key_url("test-share")
    store = SharedPostStore(tmp_path / "shared")
    saved = store.put(SharedPost(url, "sender", "ig_reel", "Best tacos"))
    monkeypatch.setattr(admin, "_shared_posts", store)
    body = admin.IngestBody(urls=[url], guild_id=MINE)
    assert admin._ingest_urls(body, trusted_webhook=True) == [url]
    saved.unlink()

    calls = []
    monkeypatch.setattr(admin, "IngestionPipeline", lambda *a, **kw: calls.append("pipeline"))
    monkeypatch.setattr(admin, "_sink_for", lambda *a: calls.append("catalog"))
    result = await admin._run_ingest([url], MINE)
    assert calls == []
    assert "no longer available" in result["log"][0]
    assert result["retryable_urls"] == []


def test_job_status_only_readable_by_its_tenant(client, monkeypatch):
    """A finished job carries that guild's new spots."""
    async def fake(urls, guild_id, on_stage):
        return {"added": 1, "events": [{"id": "secret-spot"}]}

    monkeypatch.setattr(admin, "_jobs", JobQueue(fake))
    resp = client.post(
        "/api/jobs",
        json={"urls": ["https://www.instagram.com/reel/test1"], "guild_id": MINE, "user_id": ME},
        headers=hdr(mint_token(MINE, user_id=ME)),
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    for _ in range(100):
        r = client.get(f"/api/jobs/{job_id}", headers=hdr(mint_token(MINE)))
        if r.json()["state"] == "done":
            break
        time.sleep(0.02)
    assert r.status_code == 200 and r.json()["state"] == "done"

    assert client.get(f"/api/jobs/{job_id}").status_code == 403
    assert client.get(f"/api/jobs/{job_id}", headers=hdr(mint_token(THEIRS))).status_code == 403


def _submit_capture(client, url: str, user_id: str = ME, guild_id: str = MINE):
    return client.post(
        "/api/jobs",
        json={"urls": [url], "guild_id": guild_id, "user_id": user_id},
        headers=hdr(mint_token(guild_id, user_id=user_id)),
    )


def test_per_user_capture_limit_returns_retry_after(client, monkeypatch, caplog):
    monkeypatch.setattr(
        admin,
        "_capture_limits",
        CaptureRateLimiter(user_limit=1, user_window_s=600),
    )
    token = mint_token(MINE, user_id=ME)

    assert _submit_capture(client, "https://www.instagram.com/reel/test1").status_code == 202
    response = _submit_capture(client, "https://www.instagram.com/reel/test2")

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "600"
    assert f"guild={MINE} user={ME} limit=user" in caplog.text
    assert token not in caplog.text


def test_per_server_capture_limit_returns_retry_after(client, monkeypatch):
    monkeypatch.setattr(
        admin,
        "_capture_limits",
        CaptureRateLimiter(server_limit=1, server_window_s=3600),
    )

    assert _submit_capture(client, "https://www.instagram.com/reel/test1", ME).status_code == 202
    response = _submit_capture(client, "https://www.instagram.com/reel/test2", YOU)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "3600"
    assert response.json()["detail"] == "capture rate limit exceeded (server)"


def test_daily_server_capture_limit_returns_retry_after(client, monkeypatch):
    monkeypatch.setattr(
        admin,
        "_capture_limits",
        CaptureRateLimiter(daily_limit=1, daily_window_s=86400),
    )

    assert _submit_capture(client, "https://www.instagram.com/reel/test1", ME).status_code == 202
    response = _submit_capture(client, "https://www.instagram.com/reel/test2", YOU)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "86400"
    assert response.json()["detail"] == "capture rate limit exceeded (daily)"


def test_one_servers_flood_cannot_spend_another_servers_limit(client, monkeypatch):
    """The server counter is tenant-scoped: a capped flood leaves room for a
    different signed guild to enter the same bounded queue."""
    import asyncio

    gate = asyncio.Event()

    async def stuck(urls, guild_id, on_stage):
        await gate.wait()
        return {"added": 0, "events": []}

    queue = JobQueue(stuck, max_queued=3)
    monkeypatch.setattr(admin, "_jobs", queue)
    monkeypatch.setattr(admin, "_capture_limits", CaptureRateLimiter(server_limit=2))

    flood = [
        _submit_capture(client, f"https://www.instagram.com/reel/tflood{i}", guild_id=MINE).status_code
        for i in range(3)
    ]
    neighbor = _submit_capture(client, "https://www.instagram.com/reel/tneighbor", guild_id=THEIRS)

    assert flood == [202, 202, 429]
    assert neighbor.status_code == 202
    assert queue.active_for(MINE) == 2 and queue.active_for(THEIRS) == 1


def test_a_duplicate_paste_does_not_use_up_a_slot(client, monkeypatch):
    """Retry and a second paste of the same reel join the running capture (#25), so
    they must not count against the limit — or Retry would lock people out."""
    import asyncio

    async def slow(urls, guild_id, on_stage):
        await asyncio.sleep(0.5)
        return {"added": 1, "events": []}

    monkeypatch.setattr(admin, "_jobs", JobQueue(slow))
    monkeypatch.setattr(admin, "_capture_limits", CaptureRateLimiter(user_limit=1))

    first = _submit_capture(client, "https://www.instagram.com/reel/test1")
    again = _submit_capture(client, "https://www.instagram.com/reel/test1")
    assert (first.status_code, again.status_code) == (202, 202)
    assert again.json()["duplicate"] is True
    assert _submit_capture(client, "https://www.instagram.com/reel/test2").status_code == 429   # the one real slot


def test_a_full_queue_does_not_use_up_a_slot(client, monkeypatch):
    """Refused because the queue is full → the user's quota is untouched."""
    import asyncio

    gate = asyncio.Event()

    async def stuck(urls, guild_id, on_stage):
        await gate.wait()
        return {"added": 0, "events": []}

    monkeypatch.setattr(admin, "_jobs", JobQueue(stuck, max_queued=1))
    limits = CaptureRateLimiter(user_limit=10)
    monkeypatch.setattr(admin, "_capture_limits", limits)

    codes = [_submit_capture(client, f"https://www.instagram.com/reel/test{i}").status_code for i in range(4)]
    assert codes[:2] == [202, 202] and codes[2:] == [429, 429]
    # only the two accepted captures were charged
    assert len(limits._users[(MINE, ME)]) == 2


def test_a_server_capture_must_name_its_user(client):
    body = {"urls": ["https://www.instagram.com/reel/test1"], "guild_id": MINE}
    assert client.post("/api/jobs", json=body, headers=hdr(mint_token(MINE))).status_code == 400
    assert client.post("/api/ingest", json=body, headers=hdr(mint_token(MINE))).status_code == 400


def test_the_sync_path_is_rate_limited_too(client, monkeypatch):
    async def fake_ingest(urls, guild_id, on_stage=None):
        return {"added": 1, "events": []}

    monkeypatch.setattr(admin, "_run_ingest", fake_ingest)
    monkeypatch.setattr(admin, "_capture_limits", CaptureRateLimiter(user_limit=1))
    body = {"urls": ["https://www.instagram.com/reel/test1"], "guild_id": MINE, "user_id": ME}
    token = hdr(mint_token(MINE, user_id=ME))
    assert client.post("/api/ingest", json=body, headers=token).status_code == 200
    refused = client.post("/api/ingest", json=body, headers=token)
    assert refused.status_code == 429 and refused.headers["Retry-After"]


def test_failed_job_list_only_readable_by_its_tenant(client):
    """The failed-job list names a guild's pasted links (feature #26)."""
    assert client.get(f"/api/jobs?guild_id={MINE}", headers=hdr(mint_token(MINE))).status_code == 200
    assert client.get(f"/api/jobs?guild_id={MINE}").status_code == 403
    assert client.get(f"/api/jobs?guild_id={MINE}", headers=hdr(mint_token(THEIRS))).status_code == 403
    assert client.get(f"/api/jobs?guild_id={THEIRS}", headers=hdr(mint_token(MINE))).status_code == 403


# ── share links ──────────────────────────────────────────────────────────────


def test_share_link_requires_token(client):
    """The IDOR that started this: ?guild_id=<any> used to render any catalog."""
    assert client.get(f"/share?guild_id={MINE}").status_code == 403


def test_share_link_with_valid_read_token(client):
    token = mint_token(MINE, scope=SCOPE_READ)
    r = client.get(f"/share?guild_id={MINE}&t={token}")
    assert r.status_code == 200 and token in r.text


def test_share_token_does_not_transfer_to_another_guild(client):
    token = mint_token(MINE, scope=SCOPE_READ)
    assert client.get(f"/share?guild_id={THEIRS}&t={token}").status_code == 403


def test_share_page_never_injects_non_hex(client):
    """The legacy page is open, and ?t= is echoed into a <script> — only hex survives."""
    r = client.get('/share?t=";alert(1)//')
    assert r.status_code == 200
    assert "alert(1)" not in r.text


# ── recommend service (:8003) ───────────────────────────────────────────────


class _StubService:
    def recommend(self, *a, **k):
        from src.ingestion.serving.recommender import RecommendationResult

        return RecommendationResult(recommendations=[], suppressed=True, reason="stub")

    def plan(self, *a, **k):
        from src.ingestion.serving.recommender import PlanResult

        return PlanResult(request={}, query="", recommendations=[])


@pytest.fixture
def rec_client(monkeypatch):
    monkeypatch.setenv(ENV_VAR, KEY)
    monkeypatch.setattr(serving_app, "get_service", lambda guild_id="": _StubService())
    return TestClient(serving_app.app)


@pytest.mark.parametrize(
    "path, body",
    [
        ("/recommend", {"channel_id": "c", "message": "tacos", "mode": "command"}),
        ("/plan", {"channel_id": "c", "transcript": "a: tacos?"}),
    ],
)
def test_recommend_service_is_tenant_scoped(rec_client, path, body):
    assert rec_client.post(path, json={**body, "guild_id": MINE}).status_code == 403
    assert rec_client.post(path, json={**body, "guild_id": THEIRS}, headers=hdr(mint_token(MINE))).status_code == 403
    assert rec_client.post(path, json={**body, "guild_id": MINE}, headers=hdr(mint_token(MINE))).status_code == 200
    assert rec_client.post(path, json=body).status_code == 200          # legacy "" catalog


# ── key handling ─────────────────────────────────────────────────────────────


def test_missing_signing_key_fails_closed(client, monkeypatch):
    """No key must mean no access — never a silent fallback to trusting callers."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    r = client.get(f"/api/events?guild_id={MINE}", headers=hdr("a" * 64))
    assert r.status_code == 503


def test_legacy_empty_tenant_still_open(client):
    """Documented carve-out: the local single-tenant web UI keeps working."""
    assert client.get("/api/events").status_code == 200


def test_bot_and_api_mint_identical_tokens(monkeypatch):
    """app/tenant_auth.py is a hand-kept mirror (the bot image can't import src/);
    if the payload format drifts, every real call fails. Pin them together."""
    import importlib.util
    from pathlib import Path

    monkeypatch.setenv(ENV_VAR, KEY)
    spec = importlib.util.spec_from_file_location(
        "bot_tenant_auth", Path(__file__).parent / "app" / "tenant_auth.py"
    )
    bot_side = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot_side)

    jti, now = "0123456789abcdef0123456789abcdef", 1_800_000_000      # a shared test vector
    for guild, user, scope in [(MINE, "", "rw"), (MINE, ME, "rw"), ("dm-7", "", "r"), (MINE, "", "g")]:
        assert bot_side.mint_token(guild, scope=scope, user_id=user, jti=jti, now=now) == \
            mint_token(guild, scope=scope, user_id=user, jti=jti, now=now)
    assert bot_side.tenant_headers("") == {}
    token = bot_side.tenant_headers(MINE, user_id=ME)["X-Tenant-Token"]
    assert token.startswith("v2.c.")                  # a vote is a 5-minute per-call token, not a link
    assert verify_token(token, MINE, user_id=ME, kinds=("c",))


# ── guest invite links (ADR-0008): read + RSVP/poll votes, nothing else ──────


def _guest():
    return mint_token(MINE, scope=SCOPE_GUEST)


def test_guest_link_can_read_and_rsvp(client):
    assert client.get(f"/api/events?guild_id={MINE}", headers=hdr(_guest())).status_code == 200
    r = client.post(f"/api/events/{EVENT}/rsvp", headers=hdr(_guest()),
                    json={"guild_id": MINE, "rsvp_id": "rsvp-12345678", "name": "Sam", "state": "going"})
    assert r.status_code == 200 and r.json()["rsvps"]["going"] == ["Sam"]


@pytest.mark.parametrize("method, path, body", [
    ("post", "/api/manual", {"venue": "Casa Loma", "theme": "birria tacos"}),
    ("post", f"/api/events/{EVENT}/edit", {"venue": "X", "theme": "y z"}),
    ("post", f"/api/events/{EVENT}/poll", {"slots": ["2026-11-06T19:00", "2026-11-07T12:00"]}),
    ("post", "/api/invite", {}),
    ("post", "/api/import", {"user_id": ME, "urls": ["https://www.instagram.com/reel/ABCDE12345/"]}),
    ("post", "/api/jobs", {"urls": ["https://www.instagram.com/reel/test1"], "user_id": ME}),
    ("post", "/api/forget", {"confirm": MINE}),
    ("put", "/api/settings", {"home_city": "Long Beach, CA"}),
])
def test_guest_link_cannot_write(client, method, path, body):
    r = getattr(client, method)(path, headers=hdr(_guest()), json={"guild_id": MINE, **body})
    assert r.status_code == 403


def test_guest_link_cannot_delete_or_vote_as_a_member(client):
    assert client.delete(f"/api/events/{EVENT}?guild_id={MINE}", headers=hdr(_guest())).status_code == 403
    r = client.post(f"/api/events/{EVENT}/vote?guild_id={MINE}", headers=hdr(_guest()),
                    json={"delta": 1, "user_id": ME, "user_name": ME})
    assert r.status_code == 403


def test_share_link_cannot_rsvp(client):
    r = client.post(f"/api/events/{EVENT}/rsvp", headers=hdr(mint_token(MINE, scope=SCOPE_READ)),
                    json={"guild_id": MINE, "rsvp_id": "rsvp-12345678", "name": "Sam", "state": "going"})
    assert r.status_code == 403


def test_invite_mints_a_guest_token_for_that_guild_only(client):
    token = client.post("/api/invite", headers=hdr(mint_token(MINE)), json={"guild_id": MINE}).json()["token"]
    assert token.startswith("v2.l.") and verify_token(token, MINE, scope=SCOPE_GUEST)
    assert client.get(f"/api/events?guild_id={THEIRS}", headers=hdr(token)).status_code == 403


def test_member_app_token_acts_only_as_its_user(client):
    """The /app link's user token can poll and invite as that user, never delete or forget."""
    mine = mint_token(MINE, user_id=ME)
    ok = client.post("/api/invite", headers=hdr(mine), json={"guild_id": MINE, "user_id": ME})
    assert ok.status_code == 200
    assert client.post("/api/invite", headers=hdr(mine), json={"guild_id": MINE, "user_id": YOU}).status_code == 403
    assert client.post("/api/forget", headers=hdr(mine), json={"guild_id": MINE, "confirm": MINE}).status_code == 403
    assert client.delete(f"/api/events/{EVENT}?guild_id={MINE}", headers=hdr(mine)).status_code == 403


# ── Instagram import (ADR-0008): signed for the user, like a capture ─────────

REEL = "https://www.instagram.com/reel/ABCDE12345/"


def test_import_as_myself_queues_links_and_status_reads_them(client):
    r = client.post("/api/import", headers=hdr(mint_token(MINE, user_id=ME)),
                    json={"guild_id": MINE, "user_id": ME, "urls": [REEL, REEL, "https://evil.test/x"]})
    assert r.status_code == 202
    assert r.json() == {"added": 1, "duplicates": 1, "rejected": 1, "pending": 1}
    assert client.get(f"/api/import?guild_id={MINE}", headers=hdr(_guest())).json()["pending"] == 1


def test_import_refuses_another_user_another_guild_and_no_token(client):
    mine = mint_token(MINE, user_id=ME)
    body = {"guild_id": MINE, "user_id": YOU, "urls": [REEL]}
    assert client.post("/api/import", headers=hdr(mine), json=body).status_code == 403
    assert client.post("/api/import", headers=hdr(mine), json={**body, "guild_id": THEIRS, "user_id": ME}).status_code == 403
    assert client.post("/api/import", json={**body, "user_id": ME}).status_code == 403
    assert client.get(f"/api/import?guild_id={THEIRS}", headers=hdr(_guest())).status_code == 403


def test_forget_drops_the_import_backlog(client):
    client.post("/api/import", headers=hdr(mint_token(MINE, user_id=ME)),
                json={"guild_id": MINE, "user_id": ME, "urls": [REEL]})
    r = client.post("/api/forget", headers=hdr(mint_token(MINE)), json={"guild_id": MINE, "confirm": MINE})
    assert r.status_code == 200 and r.json()["import_links"] == 1


# ── Match rooms (private set intersection): guest scope, one server only ────


def test_match_room_belongs_to_one_server(client):
    room = client.post("/api/match", headers=hdr(_guest()), json={"guild_id": MINE, "name": "Nick"}).json()["room"]
    assert client.get(f"/api/match/{room}?guild_id={MINE}", headers=hdr(_guest())).status_code == 200
    theirs = mint_token(THEIRS, scope=SCOPE_GUEST)
    assert client.get(f"/api/match/{room}?guild_id={THEIRS}", headers=hdr(theirs)).status_code == 404
    assert client.get(f"/api/match/{room}?guild_id={MINE}", headers=hdr(theirs)).status_code == 403
    assert client.get(f"/api/match/{room}?guild_id={MINE}").status_code == 403
    assert client.post("/api/match", json={"guild_id": MINE}).status_code == 403
    assert client.post("/api/match", headers=hdr(mint_token(MINE, scope=SCOPE_READ)), json={"guild_id": MINE}).status_code == 403
