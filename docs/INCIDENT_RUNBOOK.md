# INCIDENT_RUNBOOK — when a security alert fires (use case 33)

The admin app (:8010) counts four kinds of security event
(`src/ingestion/serving/security_events.py`) and raises an alert as soon as one kind
crosses its threshold inside a 5-minute window:

| Kind | What it means | Default alert at (per 5 min) | Env override |
|---|---|---|---|
| `auth_refused` | a request with a missing, wrong or under-scoped tenant token (403) | 20 | `SECURITY_ALERT_AUTH_REFUSED` |
| `rate_limited` | a capture refused by the capture limits (429) | 15 | `SECURITY_ALERT_RATE_LIMITED` |
| `blocked_host` | a capture link refused before fetch: an internal address, a shortener, or a site SpotBot doesn't read | 10 | `SECURITY_ALERT_BLOCKED_HOST` |
| `capture` | an accepted capture, so unusual volume shows too | 100 | `SECURITY_ALERT_CAPTURE` |

Set a threshold to `0` to turn that alert off. Each kind alerts once per window, so a
sustained attack is one alert, not hundreds.

## Where you see it

- **/dash → Security panel** (`http://localhost:8010/dash`): counts for the last 5 minutes
  and the last hour, and the five newest alerts. The panel turns red while an alert is in it.
- **The admin app's log**: a `WARNING [security]` line per alert.
- **`data/security_events.jsonl`**: one line per event — time, kind, server id, API path
  and a short reason (for `blocked_host`, the host only). It never holds a token, header
  or URL query, so it's safe to share with the team. `SECURITY_LOG` moves it; `off` stops it.
- **Discord, optional**: set `SECURITY_ALERT_WEBHOOK` to a webhook URL (must start with
  `https://`) for a private team channel. Alerts post there with mentions disabled. The
  webhook URL is a secret: keep it in `.env` only.

Try it with nothing at risk: `python scripts/simulate_abuse.py` runs the admin app in
memory, sends a burst of forged tokens, and prints the alert.

## First 5 minutes, whatever the alert

1. Open /dash and note the kind, the count and the last server id.
2. Look at the log for the pattern:
   ```bash
   python -c "import json,collections;c=collections.Counter((l['kind'],l.get('guild_id'),l.get('path')) for l in map(json.loads,open('data/security_events.jsonl',encoding='utf-8')) if l['kind']!='ALERT');print(c.most_common(10))"
   ```
3. Post in the team channel: the kind, the count, the server id and what you're doing.
   No tokens, no `.env` values, no captions.

## Playbook by kind

### `auth_refused` spike — someone is guessing or replaying tokens

- **One server id, short burst, stops:** usually a bot restarted with an old key.
  Check every process has the same `SPOTBOT_SIGNING_KEY` (RUNBOOK → Secrets). No action
  past that.
- **Many server ids, or it keeps going:** someone is probing. They can't get in without
  the key, so the catalog is safe, but find where it comes from. If the admin port is
  reachable from outside (staging Funnel), confirm only the bot and /dash routes are
  exposed.
- **Any sign the key leaked** (pasted in a chat, committed, on a lost laptop, or requests
  that *succeed* for servers nobody on the team runs): treat it as a key leak below.

### Key leak — rotate now, no grace

A leaked `SPOTBOT_SIGNING_KEY` reads, changes or wipes **any** server's catalog.

1. `python scripts/rotate_signing_key.py --confirm` — **not** `--grace`; a leaked key
   must stop working at once.
2. Restart the admin app and recommend service, then the bot (RUNBOOK → Secrets, steps 3–5).
3. Find how it leaked and close that (remove the commit, delete the paste, revoke the laptop).
   If it was committed, rotating is the fix — rewriting git history doesn't un-leak it.
4. Announce it (below).

### `rate_limited` or `capture` spike — one server is flooding captures

1. The last server id is on /dash. Check `/api/stats` → `limits` for what's in force.
2. If the capture limits are off (`0`), set `CAPTURE_USER_LIMIT`, `CAPTURE_SERVER_LIMIT`
   and `CAPTURE_DAILY_LIMIT` in `.env` and restart the admin app.
3. If the server is abusive (spam, illegal content, harassment), remove SpotBot from it
   and delete its data: `POST /api/forget` for that `guild_id` (it removes the catalog,
   jobs, imports and match rooms). Deletion can't be undone; say so in the team channel
   first.

### `blocked_host` spike — someone is pointing SpotBot at internal addresses or other sites

The links were refused before any fetch, so nothing was reached. Check the hosts in the
log: internal addresses (`127.0.0.1`, `169.254.169.254`, `10.*`) mean someone is trying
SSRF (THREAT_MODEL); treat repeated tries from one server like a flooding server above.
Shorteners and other sites are usually just people pasting links; no action.

## Who is told, in this order

1. **Whoever is on call** — whoever saw the alert owns it until they hand it over in the team channel.
2. **Nick** (platform owner) — for any key leak, rotation, `/api/forget`, or staging change.
3. **The whole team** in the team channel, with what happened and what was done.
4. **Affected servers** — only if their data was touched or their share links break.
   Use the announcement below.
5. **The instructor** — if real user data was exposed.

## Announcing a rotation

Post in each affected server (or the SpotBot support channel):

> SpotBot rotated its security key on <date>. Spot cards and votes are unchanged. Links
> made with `/share` before <time> no longer open — run `/share` again for a new one.

For a planned `--grace` rotation, give the date old links stop instead
(RUNBOOK → Secrets → Planned rotation).

## After the incident

Write three lines in the team channel: what happened, what we changed, and what would
have caught it sooner. If a threshold was too high or too low, change its default in
`security_events.py` with a test, not just in one `.env`.
