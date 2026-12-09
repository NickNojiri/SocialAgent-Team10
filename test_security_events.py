"""Use case 33: security events are logged (never token material), a spike raises one
alert inside the 5-minute window, and /api/stats shows the counts."""

import json

import pytest
from fastapi.testclient import TestClient

from src.ingestion.serving import admin, security_events
from src.ingestion.serving.security_events import SecurityMonitor


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def test_threshold_raises_one_alert_per_window_and_notifies(tmp_path):
    clock, sent = Clock(), []
    mon = SecurityMonitor(thresholds={"auth_refused": 3}, log_path=tmp_path / "sec.jsonl",
                          notify=sent.append, clock=clock)
    assert mon.record("auth_refused", guild_id="g1") is None
    assert mon.record("auth_refused", guild_id="g1") is None
    alert = mon.record("auth_refused", guild_id="g1")
    assert alert and alert["count"] == 3 and alert["threshold"] == 3
    assert len(sent) == 1 and "auth_refused" in sent[0] and "INCIDENT_RUNBOOK" in sent[0]
    # A sustained attack inside the same window is one alert, not one per request.
    for _ in range(10):
        clock.now += 1
        assert mon.record("auth_refused") is None
    # After the window passes, a new spike alerts again.
    clock.now += security_events.WINDOW_S + 1
    for _ in range(3):
        last = mon.record("auth_refused")
    assert last is not None and len(sent) == 2


def test_events_outside_the_window_do_not_count(tmp_path):
    clock = Clock()
    mon = SecurityMonitor(thresholds={"blocked_host": 2}, clock=clock)
    mon.record("blocked_host")
    clock.now += security_events.WINDOW_S + 1
    assert mon.record("blocked_host") is None          # the first one has aged out
    counts = mon.summary()["counts"]["blocked_host"]
    assert counts["last_5m"] == 1 and counts["last_1h"] == 2


def test_log_lines_are_short_and_carry_no_token(tmp_path):
    path = tmp_path / "sec.jsonl"
    mon = SecurityMonitor(thresholds={}, log_path=path)
    mon.record("blocked_host", guild_id="g1", path="capture", reason="evil.test: refused\n" + "x" * 500)
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert set(line) == {"ts", "kind", "guild_id", "path", "reason"}
    assert len(line["reason"]) <= 120 and "\n" not in line["reason"]


def test_a_broken_alert_channel_never_breaks_the_api():
    def boom(text):
        raise RuntimeError("webhook down")

    mon = SecurityMonitor(thresholds={"capture": 1}, notify=boom)
    assert mon.record("capture") is not None             # alert still recorded


def test_unknown_kind_is_a_bug():
    with pytest.raises(ValueError):
        SecurityMonitor().record("nope")


def test_env_thresholds_and_off_switch(monkeypatch):
    monkeypatch.setenv("SECURITY_ALERT_AUTH_REFUSED", "0")
    monkeypatch.setenv("SECURITY_ALERT_CAPTURE", "7")
    monkeypatch.setenv("SECURITY_LOG", "off")
    mon = security_events.from_env()
    assert mon.thresholds["auth_refused"] == 0 and mon.thresholds["capture"] == 7
    assert mon.log_path is None and mon.notify is None


# ── Through the admin API ────────────────────────────────────────────────────

@pytest.fixture()
def monitored(monkeypatch, tmp_path):
    monkeypatch.setenv("SPOTBOT_SIGNING_KEY", "test-key-for-security-events")
    sent = []
    mon = SecurityMonitor(thresholds={"auth_refused": 5, "blocked_host": 3, "rate_limited": 2, "capture": 0},
                          log_path=tmp_path / "sec.jsonl", notify=sent.append)
    monkeypatch.setattr(admin, "_security", mon)
    return mon, sent, tmp_path / "sec.jsonl"


def test_simulated_abuse_run_raises_an_alert(monitored):
    """The 'done when' of Track D #32: a scripted run of bad tokens trips the alert."""
    mon, sent, path = monitored
    client = TestClient(admin.app)
    for _ in range(6):
        r = client.get("/api/events?guild_id=123", headers={"X-Tenant-Token": "forged-token-abc"})
        assert r.status_code == 403
    assert len(sent) == 1
    summary = client.get("/api/stats").json()["security"]
    assert summary["counts"]["auth_refused"]["last_5m"] == 6
    assert summary["alerts"][0]["kind"] == "auth_refused"
    assert "123" not in client.get("/api/stats").text.split('"security"')[1]   # no server ids on the open stats
    assert "forged-token-abc" not in path.read_text(encoding="utf-8")


def test_simulate_abuse_script_fires_on_a_fresh_clone(tmp_path):
    """scripts/simulate_abuse.py must raise its alert even with no data/revoked_tokens.json
    (a fresh clone): without the list every request is a 503, never the counted 403."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    # As on a fresh clone: no signing key and no revocation list configured.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPOTBOT_")}
    env["SECURITY_LOG"] = "off"
    repo = Path(__file__).resolve().parent
    done = subprocess.run([sys.executable, str(repo / "scripts" / "simulate_abuse.py")], cwd=tmp_path,
                          env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr[-500:]
    assert "auth_refused" in done.stdout


def test_blocked_links_are_counted_by_host_only(monitored, monkeypatch):
    mon, sent, path = monitored
    client = TestClient(admin.app)
    for _ in range(3):
        client.post("/api/ingest", json={"urls": ["https://bit.ly/secret-path?token=abc"]})
    assert mon.summary()["counts"]["blocked_host"]["last_5m"] == 3 and len(sent) == 1
    text = path.read_text(encoding="utf-8")
    assert "bit.ly" in text and "secret-path" not in text and "token=abc" not in text
