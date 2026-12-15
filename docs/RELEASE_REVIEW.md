# RELEASE_REVIEW — the security review before a staging release (Track D #13)

`scripts/deploy.py` deploys a tag only if its message has a `Security-Review: <name>`
line (Track N #11). This page is what that name vouches for: run the checklist, record
the findings, and sign at the bottom. One review per release tag.

## 1. Automated checks — all must pass

Run from the repo root on the commit being tagged:

| # | Check | Command | Pass when |
|---|---|---|---|
| A1 | Offline suite | `python -m pytest -k "not live" -q` | 0 failed |
| A2 | Attack report | `python scripts/bench_security_attacks.py` | "K got through" is 0 |
| A3 | Tenant auth bench | `python scripts/bench_admin_authz.py` | every forged request refused, every authentic one accepted |
| A4 | Secret scan | `python scripts/scan_secrets.py` | 0 findings |
| A5 | Dependency audit | `pip-audit -r requirements.txt` | no known vulnerability, or each one accepted below with a reason |
| A6 | Staging ports and proxy routes | `python -m pytest test_staging.py test_gate.py -q` | passes |
| A7 | Abuse alert fires | `python scripts/simulate_abuse.py` | prints an alert, exit 0 |

CI runs A1–A5 on every push (`.github/workflows/ci.yml`); a green CI run on the tagged
commit covers them. A6–A7 are quick enough to run by hand.

## 2. Manual checks — a person answers each

| # | Question | How to check |
|---|---|---|
| M1 | Do the admin app and the recommend service only listen where they should? | On the host: `ss -tlnp` (Linux) — `:8010`/`:8003` on `127.0.0.1` or the compose network only (THREAT_MODEL T8) |
| M2 | Is `SPOTBOT_SIGNING_KEY` set, the same for all three services, and not the one from laptops? | RUNBOOK "Secrets"; rotate with `--grace` before the first staging deploy |
| M3 | Is the revocation list present? | `data/revoked_tokens.json` exists (missing = every call 503s, by design) |
| M4 | Are capture limits on? | `/dash` → Limits shows 10 / 60 / 300 (or the numbers this release chose) |
| M5 | Does an alert reach a person? | `SECURITY_ALERT_WEBHOOK` set to the team's private channel, or someone owns watching /dash |
| M6 | Did anything new start taking a `guild_id`? | `git diff <last tag>.. -- src/ingestion/serving` — every new endpoint calls `authorize(...)` and has a case in `test_admin_authz.py` (AGENTS.md) |
| M7 | Did anything new start fetching a URL? | Same diff — it goes through `link_policy` and `url_guard` |
| M8 | Do the runbooks still match the code? | Skim `docs/INCIDENT_RUNBOOK.md` and RUNBOOK "Secrets" against this release's changes |

## 3. Findings

Every finding gets an owner and a date, and ends **closed** (with the commit) or
**accepted** (with the reason). Open findings block the release unless accepted.

### Review of `sprint/491a7-finish` (2026-11-30, draft — not yet signed)

Automated checks run on the branch before merge: A1 1459+ passed, A2 129 attacks / 129
refused / 0 through, A3 all forged refused / 36 of 36 authentic accepted, A4 0 findings,
A6 73 passed, A7 alert printed. A5 (pip-audit) runs in CI on the next push; M1–M8 need
the staging host.

| ID | Finding | Source | Owner | Date | Status |
|---|---|---|---|---|---|
| R1 | Chromium re-requests a redirect chain after the guard checked it; a server answering differently could still redirect inward | THREAT_MODEL T3 | Track A | 2026-11-30 | **accepted** — first URL must be Instagram/TikTok/Shorts, so it needs an open redirect there |
| R2 | A captured token replays until it expires (≤ 5 min per-call, ≤ 30 days link) | T2 | Track D | 2026-11-08 | **accepted** — expiry + revocation; nonces would need state on every call |
| R3 | Queue depth 50 is deeper than the bot's 900 s wait (~15) | T5 | Nick | 2026-11-30 | open — Nick decides `INGEST_MAX_QUEUED` |
| R4 | Rate counters and security counts are in memory and reset on restart | T5, T12 | Nick | 2026-11-30 | **accepted** — one admin process; a restart is visible on /dash |
| R5 | No time-based retention of capture data | T6 | Track C | 2026-11-30 | open — `/api/forget` covers deletion on request |
| R6 | Desktop/systemd host binds `0.0.0.0:8010` | T8 | Nick | 2026-09-15 | open until staging replaces it (M1) |
| R7 | Injected caption text can still *appear* on a card | T4 | Track B | 2026-09-15 | **accepted** — display only; Remove fixes it |
| R8 | chromadb ≤ 1.5.9: four advisories on Chroma's HTTP server (CVE-2026-45829 pre-auth code execution via `trust_remote_code`; -45830/-45831 cross-tenant access; -45833 code execution with UPDATE_COLLECTION). No fix released | T6 | Nick | 2026-11-30 | **accepted for SpotBot** — the bot and admin embed Chroma (`PersistentClient`) and expose no Chroma API. CI ignores these four IDs only (Nick, 2026-11-30); any other advisory still fails. **Open for the team DB** (`docker-compose.teamdb.yml`): it *is* a Chroma 1.5.7 server, behind Caddy logins, so any teammate login can reach the code-execution path. Stop it when the demo is over, and bump chromadb + drop the CI ignores when a fix ships |
| R9 | `rotate_signing_key.py` can't write `data/key-backups/` on staging (`data/` belongs to uid 10001); it stops before changing `.env` | T6 | Nick | 2026-12-09 | **closed** — RUNBOOK step creates the folder first; rotation then ran on staging |
| R10 | `rpcbind` (port 111) listens on all interfaces on the staging VM (Ubuntu image default) | T8 | Nick | 2026-12-09 | **accepted** — host firewall rejects every new inbound connection except SSH (22); Oracle's security list does too |
| R11 | orjson 3.13.0 (installed by chromadb): four advisories, PYSEC-2026-4403 to -4406 (key-hash collision and use-after-free in `loads`, two heap overflows in `dumps`). 3.13.0 is the newest release; no fix yet | T6 | Nick | 2026-12-14 | **accepted for SpotBot** — checked on staging 2026-12-14: the bot container has no orjson; admin, recommend and ig-webhook have it, but only Chroma's HTTP client and server call it and we embed Chroma (`PersistentClient`). CI ignores these four IDs only. **Still exposed:** a bot run from a full `requirements.txt` install (discord.py uses orjson when it is there), and the team DB, which is a Chroma server (see R8). Drop the ignores when a fixed orjson ships |

### Review of `v0.2.0` on staging (2026-12-09, draft — needs Track D's signature)

`v0.2.0` is main at `ea98aab5`, the same commit the automated checks above ran on, deployed
to the Oracle VM on 2026-12-09 (`deploy.py`, `--skip-review` logged pending this sign-off).

| Check | Result on staging |
|---|---|
| M1 | Pass. 8010/8011/8080/8090 on 127.0.0.1 only; public traffic reaches the share proxy only through Tailscale Funnel (443, and 8443 for the team DB); host firewall rejects new inbound except 22. R10 accepted |
| M2 | Pass. One key, identical in admin, recommend and bot (compared by hash); rotated with `--grace` on 2026-12-09, previous key held by the API until `--end-grace` |
| M3 | Pass. `data/revoked_tokens.json` present (created at deploy) |
| M4 | Pass. `/api/stats` limits 10 / 60 / 300 |
| M5 | **Open.** `SECURITY_ALERT_WEBHOOK` not set yet (the bot can't create webhooks; Nick makes one). Alerts reach `/dash` and the admin log meanwhile |
| M6 | Pass. No new routes since v0.1.0; changed endpoints still call `authorize(...)` (A3 36/36) |
| M7 | Pass. No new URL fetches outside `link_policy`/`url_guard` |
| M8 | Pass after R9's RUNBOOK fix |

Evidence on staging: a captured reel became a card in 35 s, took a vote, and was deleted with
`/api/forget`; 25 forged tokens raised the `auth_refused` alert within 0.2 s and the
security log held no token text; an old-key link answered 200 after the graced rotation;
load numbers in `docs/results/platform-load-staging-2026-12-09.json`. R3: real captures take
~30 s on one worker, so ~30 waiting captures fit in the bot's 900 s wait;
`INGEST_MAX_QUEUED=25` would refuse early instead of timing out (Nick decides).

## 4. Sign-off

```
Release tag:        v____
Reviewed by:        ____________ (Track D)      Date: ________
Automated checks:   all pass / exceptions: ____
Open findings:      none blocking / accepted: ____
```

Then tag with the reviewer's name on its own line of the tag message (that's what
`deploy.py` looks for):

```bash
git tag -a v0.1 -m "v0.1: first staging release" -m "Security-Review: <name>"
```
