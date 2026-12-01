"""Capture timing statistics from the job queue's capture log (features #23, #29).

The queue appends one JSON line per finished job (`JobQueue.log_path`, by default
data/capture_jobs.jsonl). This turns those lines into counts and timings — the
same numbers for the `summarize_captures.py` command and the /dash operator view.

Only counts and seconds come out. The log's url_keys are hashes, used here to count
repeats and never returned, so nothing that identifies a post leaves this module.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

# The per-URL budget (IngestionSettings.capture_budget_s) and the point where a
# Discord user has usually given up.
THRESHOLDS_S = (180.0, 300.0)


def _failure_reason(row: dict) -> str:
    """A stable, non-sensitive reason for one failed job.

    Job errors can contain URLs, venue text, or exception details.  The operator
    dashboard is cross-server, so it gets only one of these fixed buckets.
    """
    detail = f"{row.get('error') or ''} {row.get('last_error') or ''}".casefold()
    if "lost when the service restarted" in detail:
        return "restart"
    if "timeout" in detail or "timed out" in detail or "capture exceeded" in detail:
        return "timeout"
    if any(word in detail for word in (
        "connection", "connecterror", "network", "net::err_", "name_not_resolved",
    )):
        return "network"
    return "internal"


def read_rows(path: Path, max_bytes: Optional[int] = None) -> list[dict]:
    """Every well-formed line; a truncated line is skipped, not fatal.

    With `max_bytes`, only the last that-many bytes are read (the log only grows,
    and /dash reloads every few seconds); the first, probably partial, line of that
    window is dropped.
    """
    path = Path(path)
    if not path.exists():
        return []
    size = path.stat().st_size
    with path.open("rb") as fh:
        if max_bytes is not None and size > max_bytes:
            fh.seek(size - max_bytes)
            fh.readline()                       # finish the line we landed inside
        data = fh.read()
    rows = []
    for line in data.decode("utf-8", errors="replace").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile: the value at rank ceil(pct/100 × n). No numpy.

    The first version rounded (pct/100 × n + 0.5), and Python rounds halves to
    even, so whenever pct/100 × n was a whole number it came out one rank high —
    p95 of 20 values was the maximum, the median of 10 was the 6th. Found by the
    #18 tests, 2026-09-24.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(pct * len(ordered) / 100.0 - 1e-9)))
    return ordered[rank - 1]


def daily_trend(capture_rows: Iterable[dict], card_rows: Iterable[dict], *, days: int = 14,
                now: Optional[float] = None) -> list[dict]:
    """The last `days` UTC days, oldest first — #29's "success rate and speed over time".

    Two sources, both already written: the capture log (#23: how long the server
    took, and whether the job failed) and the time-to-card log (#18: whether the
    person got a card, and how long they waited). Counts and seconds only. Days with
    nothing logged are kept, as zeros, so a quiet day shows as quiet.
    """
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, timezone.utc).date()
    first = today - timedelta(days=days - 1)
    buckets = {first + timedelta(days=i): {"durations": [], "failed": 0, "pastes": 0, "cards": []}
               for i in range(days)}

    def bucket(ts) -> Optional[dict]:
        try:
            return buckets.get(datetime.fromtimestamp(float(ts), timezone.utc).date())
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    for row in capture_rows:
        b = bucket(row.get("finished_at") or row.get("created_at"))
        if b is not None:
            b["durations"].append(float(row.get("duration_s") or 0.0))
            b["failed"] += row.get("state") == "failed"
    for row in card_rows:
        b = bucket(row.get("ts"))
        if b is not None:
            b["pastes"] += 1
            if row.get("outcome") == "card":
                b["cards"].append(float(row.get("seconds") or 0.0))

    out = []
    for day, b in buckets.items():
        cards = b["cards"]
        out.append({
            "day": day.isoformat(),
            "pastes": b["pastes"],
            "cards": len(cards),
            "card_rate": round(len(cards) / b["pastes"], 2) if b["pastes"] else None,
            "ttc_median_s": round(percentile(cards, 50), 1) if cards else None,
            "captures": len(b["durations"]),
            "failed": b["failed"],
            "capture_median_s": round(percentile(b["durations"], 50), 1) if b["durations"] else None,
        })
    return out


def summarize(rows: Iterable[dict]) -> dict:
    rows = list(rows)
    durations = [float(r.get("duration_s", 0.0)) for r in rows]
    states: dict[str, int] = {}
    failure_reasons: dict[str, int] = {}
    stages: dict[str, list[float]] = {}
    seen: dict[str, int] = {}
    for row in rows:
        state = row.get("state", "unknown")
        states[state] = states.get(state, 0) + 1
        if state == "failed":
            reason = _failure_reason(row)
            failure_reasons[reason] = failure_reasons.get(reason, 0) + 1
        for stage, secs in (row.get("stages") or {}).items():
            stages.setdefault(stage, []).append(float(secs))
        for key in row.get("url_keys") or []:
            seen[key] = seen.get(key, 0) + 1

    repeated = {k: n for k, n in seen.items() if n > 1}
    stage_s = {
        stage: {
            "p50": round(percentile(secs, 50), 1),
            "p95": round(percentile(secs, 95), 1),
            "samples": len(secs),
        }
        for stage, secs in sorted(stages.items())
    }
    return {
        "captures": len(rows),
        "states": states,
        "duration_s": {
            "median": round(percentile(durations, 50), 1),
            "p90": round(percentile(durations, 90), 1),
            "p95": round(percentile(durations, 95), 1),
            "max": round(max(durations), 1) if durations else 0.0,
        },
        "over_threshold": {
            f"{int(t)}s": sum(1 for d in durations if d > t) for t in THRESHOLDS_S
        },
        "stage_s": stage_s,
        # Kept for callers written before #29 gained the p95 column.
        "stage_median_s": {stage: values["p50"] for stage, values in stage_s.items()},
        "failure_reasons": dict(sorted(failure_reasons.items())),
        "duplicates": {
            "distinct_links": len(seen),
            "links_captured_more_than_once": len(repeated),
            "wasted_captures": sum(n - 1 for n in repeated.values()),
        },
    }


HARNESS_DIR = Path("docs/results")


def latest_harness(directory: Path = HARNESS_DIR) -> Optional[dict]:
    """The newest Track A harness report (#1/#2), as counts only, for /dash (#29).

    Reads docs/results/capture-harness-*.json, newest by name (they're dated). Returns
    the pass rate, the failure breakdown and which rung served the successes — never
    the URLs, which the report holds but this unauthenticated view must not.
    """
    try:
        newest = max(directory.glob("capture-harness-*.json"), default=None)
        if newest is None:
            return None
        data = json.loads(newest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    summary = data.get("summary") or {}
    return {
        "report": newest.name,
        "generated_at": data.get("generated_at"),
        "total_tested": summary.get("total_tested", 0),
        "successful": summary.get("successful", 0),
        "pass_rate": summary.get("pass_rate", 0.0),
        "failure_breakdown": summary.get("failure_breakdown") or {},
        "served_by": summary.get("served_by") or {},
    }