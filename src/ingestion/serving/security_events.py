"""Security events and spike alerts for the admin service (use case 33).

What gets counted (THREAT_MODEL T2/T3, Track D #32):

  auth_refused   a request with a missing, wrong or under-scoped tenant token (403)
  rate_limited   a capture refused by the per-user/server/daily limits (429)
  blocked_host   a capture link refused before fetch: internal address, or not a
                 platform SpotBot reads (use case 29)
  capture        an accepted capture request, so unusual volume shows up too

Each event is a timestamp in memory (for /dash and the thresholds) and, unless
SECURITY_LOG=off, one JSON line in data/security_events.jsonl. Lines hold the kind,
the server id, the API path and a short reason — never a token, header or URL
query, so the log is safe to share with the team during an incident.

An alert fires as soon as a kind crosses its threshold inside the 5-minute window
(well inside the 5 minutes the use case allows), then stays quiet for that kind
for one window so a sustained attack is one alert, not hundreds. Alerts are logged
at WARNING and, when SECURITY_ALERT_WEBHOOK is set to a Discord webhook URL, posted
there as plain text with mentions disabled.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("ingestion.security")

WINDOW_S = 300.0               # the alert window: 5 minutes
HISTORY_S = 3600.0             # how long counts are kept for /dash
KINDS = ("auth_refused", "rate_limited", "blocked_host", "capture")

# Events per 5 minutes that count as a spike. Set SECURITY_ALERT_<KIND>=0 to turn
# one off. Defaults: a few typos never alert; a script hammering the API does.
DEFAULT_THRESHOLDS = {"auth_refused": 20, "rate_limited": 15, "blocked_host": 10, "capture": 100}


def _clean(text: str, limit: int = 120) -> str:
    """One line, no control characters, capped."""
    return " ".join(str(text or "").split())[:limit]


class SecurityMonitor:
    def __init__(
        self,
        *,
        thresholds: Optional[dict[str, int]] = None,
        log_path: Optional[Path] = None,
        notify: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.time,
    ):
        self.thresholds = dict(DEFAULT_THRESHOLDS if thresholds is None else thresholds)
        self.log_path = log_path
        self.notify = notify
        self._clock = clock
        self._events: dict[str, deque[float]] = {k: deque() for k in KINDS}
        self._last_alert: dict[str, float] = {}
        self.alerts: deque[dict] = deque(maxlen=20)
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - HISTORY_S
        for bucket in self._events.values():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

    def record(self, kind: str, *, guild_id: str = "", path: str = "", reason: str = "") -> Optional[dict]:
        """Count one event; return the alert it raised, if any."""
        if kind not in self._events:
            raise ValueError(f"unknown security event kind {kind!r}")
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._events[kind].append(now)
            recent = sum(1 for t in self._events[kind] if t > now - WINDOW_S)
            alert = self._maybe_alert(kind, recent, now, guild_id)
        self._write({"ts": round(now, 3), "kind": kind, "guild_id": _clean(guild_id, 32),
                     "path": _clean(path, 80), "reason": _clean(reason)})
        if alert:
            self._raise(alert)
        return alert

    def _maybe_alert(self, kind: str, recent: int, now: float, guild_id: str) -> Optional[dict]:
        limit = self.thresholds.get(kind, 0)
        if not limit or recent < limit:
            return None
        last = self._last_alert.get(kind)
        if last is not None and now - last < WINDOW_S:
            return None                       # one alert per kind per window
        self._last_alert[kind] = now
        alert = {"ts": round(now, 3), "kind": kind, "count": recent, "threshold": limit,
                 "window_s": int(WINDOW_S), "last_guild_id": _clean(guild_id, 32)}
        self.alerts.appendleft(alert)
        return alert

    def _raise(self, alert: dict) -> None:
        text = (f"🚨 SpotBot security alert: {alert['count']} {alert['kind']} events in the last "
                f"{alert['window_s'] // 60} minutes (threshold {alert['threshold']}). "
                f"Last server: {alert['last_guild_id'] or 'local'}. See docs/INCIDENT_RUNBOOK.md.")
        log.warning("[security] %s", text)
        self._write({"ts": alert["ts"], "kind": "ALERT", "alert": alert})
        if self.notify:
            try:
                self.notify(text)
            except Exception as exc:          # an alert channel being down must not break the API
                log.error("[security] alert notification failed: %s", type(exc).__name__)

    def _write(self, line: dict) -> None:
        if not self.log_path:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.error("[security] couldn't write the security log: %s", exc)

    def summary(self) -> dict:
        """Counts only, for /api/stats and the /dash Security panel."""
        now = self._clock()
        with self._lock:
            self._prune(now)
            counts = {
                kind: {"last_5m": sum(1 for t in b if t > now - WINDOW_S), "last_1h": len(b),
                       "threshold": self.thresholds.get(kind, 0)}
                for kind, b in self._events.items()
            }
        # /api/stats is unauthenticated and never names a server: the server id stays
        # in the log file and the alert text only.
        alerts = [{k: v for k, v in a.items() if k != "last_guild_id"} for a in list(self.alerts)[:5]]
        return {"window_s": int(WINDOW_S), "counts": counts, "alerts": alerts}


def discord_webhook_notifier(url: str) -> Callable[[str], None]:
    """Post alert text to a Discord webhook on a background thread (never blocks a request)."""
    def send(text: str) -> None:
        def post() -> None:
            try:
                import httpx

                httpx.post(url, json={"content": text[:1900], "allowed_mentions": {"parse": []}},
                           timeout=10.0)
            except Exception as exc:
                log.error("[security] webhook post failed: %s", type(exc).__name__)

        threading.Thread(target=post, daemon=True).start()

    return send


def from_env() -> SecurityMonitor:
    thresholds = {}
    for kind, default in DEFAULT_THRESHOLDS.items():
        raw = os.getenv(f"SECURITY_ALERT_{kind.upper()}", "").strip()
        try:
            thresholds[kind] = max(0, int(raw)) if raw else default
        except ValueError:
            thresholds[kind] = default
    path = os.getenv("SECURITY_LOG", "").strip() or "data/security_events.jsonl"
    webhook = os.getenv("SECURITY_ALERT_WEBHOOK", "").strip()
    return SecurityMonitor(
        thresholds=thresholds,
        log_path=None if path.lower() == "off" else Path(path),
        notify=discord_webhook_notifier(webhook) if webhook.startswith("https://") else None,
    )
