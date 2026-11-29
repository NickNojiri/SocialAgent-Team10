"""Simulate an abuse spike and show the security alert fire (use case 33).

Runs the admin app in memory (FastAPI TestClient), so nothing real is touched: no
network, no Discord, no catalog writes, and the event log goes to a temp folder.

    python scripts/simulate_abuse.py            # 25 forged-token requests
    python scripts/simulate_abuse.py --kind links

Prints each alert and the /api/stats security summary. Exits 1 if no alert fired.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kind", choices=("tokens", "links"), default="tokens")
    ap.add_argument("--count", type=int, default=25)
    args = ap.parse_args()

    os.environ.setdefault("SPOTBOT_SIGNING_KEY", "simulate-abuse-throwaway-key")
    from fastapi.testclient import TestClient

    from src.ingestion.serving import admin, security_events

    log_path = Path(tempfile.mkdtemp(prefix="spotbot-sec-")) / "security_events.jsonl"
    alerts: list[str] = []
    admin._security = security_events.SecurityMonitor(log_path=log_path, notify=alerts.append)
    client = TestClient(admin.app)

    for i in range(args.count):
        if args.kind == "tokens":
            client.get(f"/api/events?guild_id={1000 + i % 3}", headers={"X-Tenant-Token": "forged"})
        else:
            client.post("/api/ingest", json={"urls": ["http://169.254.169.254/latest/meta-data/"]})

    for text in alerts:
        print(text)
    print(json.dumps(client.get("/api/stats").json()["security"], indent=2))
    print(f"event log: {log_path}")
    if not alerts:
        print("no alert fired", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
