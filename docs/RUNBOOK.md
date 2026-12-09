# RUNBOOK — operating SpotBot

Rewritten 2026-09-15 to match what actually runs. Topology and ports:
[`docs/ARCHITECTURE.md`](ARCHITECTURE.md) §1. First-time install:
[`docs/SETUP_GUIDE.md`](SETUP_GUIDE.md) or [`docs/RUN_AT_WORK.md`](RUN_AT_WORK.md).

## Start everything (Windows)

```powershell
.\scripts\run_local.ps1                # admin :8010 + recommend :8003 + the bot
.\scripts\run_local.ps1 -InsecureSsl   # networks that intercept TLS (campus/corporate)
```

Ollama must already be running (`ollama serve`, or the installed service). `Ctrl+C`
stops the bot; the two uvicorn windows stay up until you close them.

## Start by hand (any OS)

Three processes, three terminals, from the repo root with the venv active:

```bash
uvicorn src.ingestion.serving.admin:app --port 8010    # capture + catalog + web pages
uvicorn src.ingestion.serving.app:app --port 8003      # /recommend + /plan
python app/bot.py                                      # the Discord bot
```

Set `INGEST_URL=http://localhost:8010` and `RECOMMEND_URL=http://localhost:8003` for
the bot when running on the host (`run_local.ps1` does this; `.env.example` carries the
Docker-oriented defaults).

## Instagram: reels DM'd to SpotBot (ADR-0007)

People DM a reel to SpotBot's Instagram **professional** account; Meta's webhook delivers it
and it's captured like a pasted link. No burner, no logged-in scraping.

**One-time setup (by hand: accounts and secrets):**

1. Instagram app: create SpotBot's account → Settings → *Account type and tools* →
   *Switch to professional account* (Creator or Business).
2. developers.facebook.com → *Create app* (Business) → add the **Instagram** product →
   *API setup with Instagram login* → *Add account* and log in as SpotBot.
3. Same page: copy the **Instagram app secret** into `.env` as `IG_APP_SECRET`; optionally
   *Generate access token* → `IG_ACCESS_TOKEN` (lets SpotBot reply "got it").
4. *App roles* → add each teammate/tester as an **Instagram tester**; each accepts in the
   Instagram app (Settings → Website permissions → Apps and websites → Tester invites).
   Until App Review, Meta delivers messages from these people only.
5. App settings → Basic: privacy-policy URL (`docs/PRIVACY.md` on GitHub works); switch the
   app to **Live** (needed to receive webhooks at all).

**Every time:**

```powershell
.\scripts\run_local.ps1        # admin :8010 + recommend :8003 + bot (another window)
.\scripts\run_instagram.ps1    # webhook :8011 + tunnel; prints and copies the callback URL
```

First run only, and after each restart (a quick tunnel's address changes): dashboard →
*Configure webhooks* → paste the callback URL and the `IG_WEBHOOK_VERIFY_TOKEN` from `.env` →
*Verify and save* → subscribe to **messages**. Then:

```bash
python scripts/check_instagram.py --public https://<the-tunnel>.trycloudflare.com
```

It checks the secrets are set (never prints them), the token and account type, that the
webhook refuses unsigned and accepts signed deliveries, the handshake through the tunnel, and
the admin app. Deliveries are logged with hashed ids to `data/ig_webhook/events.jsonl`.
`cloudflared` is a one-time install: `winget install --id Cloudflare.cloudflared`.

## SpotBot Control: the desktop launcher and phone link

One double-click starts everything on your computer and opens a control window.

1. Once: `.\scripts\setup.ps1`, then `winget install Cloudflare.cloudflared` (for phones on
   other networks), then `powershell -ExecutionPolicy Bypass -File .\scripts\install_shortcut.ps1`.
   That puts **SpotBot Control** on the desktop and in the Start menu.
2. Double-click it. It starts the catalog service (:8010), plans and search (:8003), the
   **gatekeeper** (:8080), a Cloudflare quick tunnel to the gatekeeper, and the bot. Ollama is
   the one thing you open yourself.
3. The window shows the phone link (`https://….trycloudflare.com/app`), what needs attention,
   counts from `/api/stats`, each service with Start/Stop/Restart, its log, your servers and
   capture health. Logs are also written to `data/logs/`.
4. In Discord, `/app` sends your personal link on that address. Phones open it from school
   Wi-Fi, cell data, anywhere; over `https` they can install it and share reels to it.

What's private: everything runs and is stored on your computer. The tunnel only relays
traffic to the gatekeeper (`serving/gate.py`), which lets through `/app`, the share page and
the token-checked calls those pages make, each naming a server. The dashboard, `/api/stats`,
the admin UI, the open legacy catalog and every operator write get a 404 there
(`test_gate.py`). The control window itself listens on 127.0.0.1 only and needs a key that
changes every launch.

The quick-tunnel address changes each time the tunnel starts; Control restarts the bot so
new `/app` links use it (send `/app` again for a fresh link). If school Wi-Fi blocks the
tunnel, put the computer on a phone hotspot. `--no-tunnel` (or
`install_shortcut.ps1 -NoTunnel`) keeps SpotBot on this computer only. Closing the window
leaves SpotBot running; **Quit** stops everything.

**Self-healing and the chaos monkey.** A service that dies on its own is restarted after
2, 4, 8 … 60 s; after 5 crashes in 5 minutes Control stops trying and lists it under
"Needs attention" (Start clears it). The 🐒 card's switch kills one running service at
random every 3 minutes, and **Kill one now** does it once; the table shows how long each
took to be healthy again (health checks: `/health` on :8010 and :8003, `/app` through the
gatekeeper, a new link for the tunnel). Control runs capture jobs with `JOB_STORE=sqlite`,
so a kill mid-capture requeues the job (ADR-0005) instead of losing it. First live run,
2026-11-02, without the tunnel: 4 kills (catalog twice, gatekeeper twice), all back in
2.0–2.5 s.

## Always on: the desktop as SpotBot's home

`powershell -ExecutionPolicy Bypass -File .\scripts\desktop_always_on.ps1` (once; it asks for
admin rights) makes the desktop stay up: no sleep or hibernate while plugged in, SpotBot Control
starts at every sign-in with no window, and, when the Claude CLI is installed, `claude
remote-control` starts in the repo folder so the folder shows up in the Claude app and you can
ask Claude to fix things from anywhere. Run `claude remote-control` by hand once first to sign in
and approve it. Windows must be signed in: turn on Settings > Accounts > Sign-in options > "Use my
sign-in info to automatically finish setting up after an update". `-Undo` puts it all back.

## Docker

`docker compose up --build` runs **only** the bot and the recommend service. The admin
app stays on the host (it drives Chromium and Whisper) and the containers reach it and
Ollama through `host.docker.internal`. Binding the admin app to anything other than
`127.0.0.1` for that purpose is a security decision — see `THREAT_MODEL.md` T8.

The containers read `SPOTBOT_SIGNING_KEY` from `.env`; the host-run admin app must get
the **same** value (for a systemd unit: `EnvironmentFile=` pointing at that `.env`).

## Check it is healthy — no Discord needed

```bash
python -m pytest -k "not live" -q                       # offline suite, ~2 min
python -m src.ingestion.eval --offline --split test     # extractor scorecard
curl http://localhost:8003/health                       # recommend up
curl http://localhost:8010/api/stats                    # admin up, catalog counts
```

Open `http://localhost:8010/dash` for the live operations page (captures, services,
per-guild counts).

## Environment variables that change behaviour

| Variable | Effect |
|---|---|
| `TRANSCRIBE_ENABLED=0` | skip Whisper — biggest speed win on CPU-only machines |
| `WHISPER_MODEL=tiny\|base\|small` | speed vs. venue-name accuracy (default `base`) |
| `OCR_ENABLED=1` | read on-screen text from the cover image (needs `rapidocr-onnxruntime`) |
| `CAPTURE_BUDGET_S` | hard per-link budget for post-fetch stages (default 180) |
| `SETTLE_TIMEOUT_MS` | how long the browser waits for the page (default 8000) |
| `EMBED_MODEL` | must match what the catalog was written with (default `mxbai-embed-large`) |
| `SPOTBOT_SIGNING_KEY` | **required** — signs every catalog call; the same value must reach the admin app, the recommend service and the bot. `python scripts/ensure_signing_key.py` creates it (setup and `run_local.ps1` do this) |
| `IG_USERNAME` / `IG_PASSWORD` | enable the authenticated fetch path (burner account only) |
| `BOT_INSECURE_SSL=1` | skip TLS verification on intercepting proxies |
| `SPOT_QUORUM` | votes before "Lock it in" appears (default 3) |
| `IMPORT_BATCH` / `IMPORT_INTERVAL_S` / `IMPORT_MAX_ACTIVE` | Instagram import drip: links per batch (3), seconds between batches (20), and captures that may already be running before a batch waits (1) |
| `PLACE_PICKER_MODEL` | folder of the trained M2 place picker (e.g. `data/models/reranker_v5_tune_e5_frac1.0`); needs `pip install torch transformers`. Unset = rules only. Check it first: `python -m src.ingestion.pipeline.place_picker --model <folder> --split dev` |
| `IMPORT_DB` | where waiting import links are kept (default `data/imports.json`; `off` keeps them in memory only) |
| `SECURITY_ALERT_<KIND>` / `SECURITY_LOG` / `SECURITY_ALERT_WEBHOOK` | security-spike thresholds per 5 minutes, the event log, and an optional Discord webhook for alerts — see [INCIDENT_RUNBOOK.md](INCIDENT_RUNBOOK.md) |

Full list: `README.md` → Configuration.

## Secrets — where they live, and rotating the signing key

Threat model T6. One leaked `SPOTBOT_SIGNING_KEY` lets whoever holds it read, change
or wipe **any** server's catalog, so it gets the most care.

**Where secrets live, and nowhere else:**

| Secret | Lives in | Notes |
|---|---|---|
| `SPOTBOT_SIGNING_KEY` | `.env` | Same value for the admin app, recommend service and bot |
| `DISCORD_TOKEN` | `.env` | Reset in the Discord developer portal if leaked |
| `IG_USERNAME` / `IG_PASSWORD` | `.env` | Burner account only; change the password on Instagram if leaked |
| Instagram session cookie | `data/ig_session.json` | Delete the file to force a fresh login |
| Old `.env` copies from rotation | `data/key-backups/` | Delete once you're sure you won't roll back |

Rules: never in the repo, never in a log line, never in a test fixture, never pasted
into Codex, Claude or any chat. `.env`, every `.env.*` copy and all of `data/` are
gitignored — only `.env.example`, which holds no values, is tracked. Check with
`git status` before every commit. On Windows, `.env` is protected only by your user
profile's folder permissions; don't keep the repo in a shared or synced folder.

**When to rotate the signing key:** you think it leaked (pasted somewhere, committed,
on a lost laptop), someone who had `.env` leaves the team, or you're about to deploy to
staging for the first time with a key that's lived on laptops.

**How to rotate:**

1. Preview — changes nothing:
   ```bash
   python scripts/rotate_signing_key.py
   ```
2. Rotate:
   ```bash
   python scripts/rotate_signing_key.py --confirm
   ```
   It backs up `.env` to `data/key-backups/`, writes a new key, and prints what to do
   next. It never prints either key.
3. Restart **all three**, admin app and recommend service first, then the bot. Until the
   bot restarts, every call it makes is refused (403), because it's still signing with
   the old key. With `run_local.ps1`: stop it and start it again.
4. Tell your servers their share links broke. Every `/share` link ever issued was
   signed with the old key and now shows an error; running `/share` again makes a new one.
5. Once everything works, delete the backup in `data/key-backups/`. It holds the old key.

**Undo** (only before the new key is in use anywhere): copy the backup back over `.env`
and restart all three.

**Planned rotation, with nothing broken yet (`--grace`).** Use this for the routine
cases, such as a teammate leaving or the first staging deploy. Never use it after a leak:
a leaked key has to stop working at once.

1. ```bash
   python scripts/rotate_signing_key.py --grace --confirm
   ```
   This writes the new key and keeps the old one as `SPOTBOT_SIGNING_KEY_PREVIOUS`. The
   admin app and the recommend service accept both; the bot signs with the new one only.
2. Restart the admin app and recommend service first, then the bot. Nothing is refused
   in between, because the old key still verifies.
3. Tell your servers the date their share links stop working, and that `/share` makes a
   new one.
4. On that date:
   ```bash
   python scripts/rotate_signing_key.py --end-grace --confirm
   ```
   then restart the admin app and recommend service. Old share links now show an error.
5. Delete the backups in `data/key-backups/`. They hold the old key.

A rotation without `--grace` also removes any `SPOTBOT_SIGNING_KEY_PREVIOUS` still in
`.env`, so a leak found during a grace period is handled by the plain `--confirm` steps.

**What rotation does not do:** it can't kill one leaked token while keeping the rest —
it kills all of them. For one token, revoke it instead (below). Recommended grace period:
**30 days**, the longest link lifetime, so no link breaks before its own expiry.

### Tokens expire, and one can be revoked (#30)

Tokens are `v2.<kind>.<id>.<exp>.<sig>` (contract on GitHub #13). The bot's per-call
tokens last 5 minutes; `/app` and `/share` links 30 days, guest invites 14. A link can't
forget a server, delete a spot or change settings.

- **Revoke one token or link:** `python scripts/revoke_token.py <token or id>`. Works on
  the next request, no restart; other tokens keep working. **All links for one server:**
  `python scripts/revoke_token.py --guild <id>` (links the admin app and
  `make_share_link.py` minted are listed in `data/minted_links.jsonl`; the bot's /share
  and /app links aren't, so revoke those by token or rotate).
- **`data/revoked_tokens.json` must exist.** `scripts/ensure_signing_key.py` creates it as
  `{}` (setup, `run_local.ps1` and SpotBot Control run it). Missing or broken means every
  tenant request gets 503 on purpose, so deleting it can't un-revoke anything. On the
  staging host, run that script once before `docker compose up` (the container reads the
  host's `./data`).
- **Upgrading from v1 tokens:** old `/share` and `/app` links stop working. Ask people to
  run `/share` or `/app` again, or set `SPOTBOT_ACCEPT_V1_TOKENS=1` for one release.

## Team database: the class's central database (CECS 491A, Submission 1)

The assignment needs one database everyone saves to and reads from with code in their IDE.
It's SpotBot's own engine, ChromaDB (same version as the app), on the Oracle VM, behind
Caddy: HTTPS, one login per teammate, only the Chroma API (`docker-compose.teamdb.yml`,
`deploy/Caddyfile.teamdb`). It holds demo records only (collection `team_demo`), never a
server's real catalog. Chroma itself publishes no port; `test_teamdb.py` pins that.

**On the VM, once** (after the Oracle setup: Docker installed, ports 80 and 443 open):

```bash
# DuckDNS answers for db.<name>.duckdns.org too, so no new DNS record is needed
echo "TEAMDB_SITE=db.spotbot-nick.duckdns.org" >> .env
sudo apt-get install -y python3-bcrypt
python3 scripts/teamdb_users.py add nojiri  "Nicholas Nojiri"
python3 scripts/teamdb_users.py add gabat   "Blessie Gabat"
python3 scripts/teamdb_users.py add mojarro "Valeria Mojarro"
python3 scripts/teamdb_users.py add reyes   "Kimberly Reyes"
docker compose -f docker-compose.teamdb.yml up -d
```

Each `add` prints that person's password once: send it to them in a Discord DM. Caddy gets
the certificate by itself on first start. It uses ports 80 and 443, so if the staging stack
later runs on the same VM with its own domain, give staging a tunnel instead (see Staging).

**On each teammate's computer** (VS Code, repo open, `.venv` active), add to `.env`:
`TEAMDB_URL=https://db.spotbot-nick.duckdns.org`, `TEAMDB_USER=…`, `TEAMDB_PASSWORD=…`, then:

```bash
python scripts/teamdb_demo.py check
python scripts/teamdb_demo.py save --name "Your Full Name" --note "Tim Ho Wan, Irvine"
python scripts/teamdb_demo.py list
```

`list` shows everyone's records with who saved them: that's the proof it's one shared
database. A wrong password says "refused your login"; a VM that's down says "can't reach".

## Staging — the always-on instance (#11)

`docker-compose.staging.yml` runs the whole stack in containers: the admin app
(Chromium and Whisper included), the recommend service, the bot, Ollama with its
models, and **share-proxy**, the only thing anyone outside can reach. It forwards
just the share page and the one call that page makes (`deploy/Caddyfile`);
`/dash`, the admin UI, `/api/stats` and every write get a 404. The admin app is also
published on the host's `127.0.0.1:8010`, so you can open `/dash` over SSH.
`test_staging.py` fails if any of this changes.

**What the host needs:** Docker with Compose v2.24 or newer; x86-64 or ARM64; about
**8 GB RAM** and 4 cores with `OLLAMA_MODEL=llama3.2:3b` and `WHISPER_MODEL=base`;
about 25 GB of disk; outbound internet. It needs no inbound port unless you choose
the own-domain option below.

### First time

1. Clone the repo on the host, then `cp .env.example .env` and fill in
   `DISCORD_TOKEN`, `OLLAMA_MODEL=llama3.2:3b` and `SHARE_BASE_URL` (step 2). Make a
   **new** signing key for staging instead of reusing one that has lived on laptops:
   `python3 scripts/ensure_signing_key.py`. Then `chmod 600 .env`. Leave `OLLAMA_URL`
   alone; the compose file sets it.
2. Choose how share links get HTTPS:

   | Option | Needs | Opens on the host |
   |---|---|---|
   | **Tailscale Funnel** | A free Tailscale account. Run `sudo tailscale funnel --bg 8080` and use the `https://<host>.<tailnet>.ts.net` it prints as `SHARE_BASE_URL` | nothing |
   | **Cloudflare Tunnel** | A domain on Cloudflare. Tunnel `https://spots.<domain>` to `http://127.0.0.1:8080` | nothing |
   | **Own domain, this host** | A DNS A record pointing at the host. Set `SHARE_SITE=spots.<domain>` and `SHARE_BASE_URL=https://spots.<domain>` and deploy with `--domain`. Caddy gets the certificate itself | 80 and 443 |

3. Tag the release with Track D's sign-off (#13) on its own line, and push it:
   ```bash
   git tag -a v0.1.0 -m "First staging release" -m "Security-Review: <name>"
   git push origin v0.1.0
   ```
4. Check the release, then deploy it. The first run builds the images and pulls the
   models, which takes about 10–20 minutes.
   ```bash
   python3 scripts/deploy.py v0.1.0 --dry-run
   python3 scripts/deploy.py v0.1.0
   ```

### Deploying and rolling back

`python3 scripts/deploy.py vX.Y.Z` deploys only **annotated release tags** that
carry a `Security-Review:` line. It checks `.env`, checks the compose file, checks out
the tag, rebuilds, and waits up to 10 minutes for health. If the new release doesn't
come up healthy, it **puts the previous tag back by itself** and says so.

`python3 scripts/deploy.py --rollback` goes back to the previous tag on purpose.
Running it again goes forward again. Every attempt is recorded in `deploy/deploys.log`,
and `deploy/state.json` holds which tag is live. Both files stay on the host.

In a real emergency, `--skip-review "<reason>"` deploys without the sign-off and
writes the reason to the log. Tell Track D.

### The "done when" check: from another network, with the laptop closed

Use a phone off the home Wi-Fi:

- Discord: paste a reel, and a card comes back. Run `/share`, and the link opens over
  **HTTPS** and shows the catalog.
- These must all return **404** from outside: `https://<public>/dash`,
  `/api/stats`, `/`, `/share` without `&t=`, and `/api/events?guild_id=`.
- On the host, `docker compose -f docker-compose.staging.yml ps` should show
  `admin` and `recommend` healthy and every other service running (the two one-shot
  jobs show as exited 0).

### Day to day

- **Logs:** `docker compose -f docker-compose.staging.yml logs -f admin bot`
- **Ops dashboard:** run `ssh -L 8010:127.0.0.1:8010 <host>` on your laptop, then
  open `http://localhost:8010/dash`.
- **Backups:** `tar czf ~/spotbot-data-$(date +%F).tgz data/`, run nightly from cron,
  keeping 7 days. Keep `.env` in a password manager, not in the backup. A backup still
  holds a server that `/privacy` has since deleted, until the backup ages out.
- **Rotating the signing key on staging:** run `python3 scripts/rotate_signing_key.py
  --confirm` on the host, then
  `docker compose -f docker-compose.staging.yml up -d`, which recreates admin,
  recommend and the bot with the new key. Captures pause for the ~30 seconds those
  three take to come back, and every old `/share` link stops working. Announce it, and
  have people run `/share` again.
  For a planned rotation, use `--grace --confirm` instead and recreate admin and
  recommend before the bot (`up -d admin recommend`, then `up -d bot`). Nothing is
  refused and old links keep working; end it later with `--end-grace --confirm` and
  `up -d admin recommend`.
  `data/` belongs to the containers' user (10001), so the script can't create its backup
  folder there and stops before touching `.env`. First run
  `sudo install -d -o ubuntu -g ubuntu -m 700 data/key-backups`. (Done on staging on
  2026-12-09; the graced rotation then kept an old-key link working.)
- **Moving laptop data to staging:** stop the stack, copy the laptop's `data/` into the
  host's `data/`, and deploy again. `data-init` fixes the file ownership.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `deploy.py` says a tag has no Security-Review line | The tag is lightweight, or its message lacks the line | Re-tag with `git tag -a … -m "Security-Review: <name>"` (delete the old tag first) |
| Staging `admin` never turns healthy | First start still downloading Chromium or Whisper, or out of memory | Check `docker compose -f docker-compose.staging.yml logs admin`; set `TRANSCRIBE_ENABLED=0` or a smaller `OLLAMA_MODEL` on a small host |
| Staging captures are all "private or needs a login" | Instagram often walls datacenter IP addresses | Use the authed path (`IG_USERNAME`/`IG_PASSWORD`, burner account), or host at home behind a tunnel |
| Every command or card says *"couldn't reach the catalog"*; admin log shows `403` or `503` | `SPOTBOT_SIGNING_KEY` missing (503) or different between processes (403) | `python scripts/ensure_signing_key.py`, then restart all three so they load the same `.env` |
| A `/share` link says *"no longer valid"* | the signing key was changed | run `/share` again for a fresh link |
| Bot online, cards say *"couldn't reach the catalog service"* | admin app not running, or the bot's `INGEST_URL` points at Docker's `host.docker.internal` while running on the host | start `:8010`; set `INGEST_URL=http://localhost:8010` |
| `/plan` and `/events` always empty, admin log shows `dimension` errors | recommend service embedding with a different model than the catalog | same `EMBED_MODEL` for both; re-embed from `data/inspirations.jsonl` if the model changed |
| Capture works but no 📝 description | Ollama down, or `llama3.1:8b` not pulled | `ollama serve`; `ollama pull llama3.1:8b` (optional feature) |
| Every capture "unreadable" | Instagram login wall on this network, or Chromium not installed | `python -m playwright install chromium`; try a hotspot; the `/embed/` fallback runs automatically |
| First capture takes ~40 s | Whisper model download (~145 MB) on first use | one-time |
| `UnicodeDecodeError` reading `labels.jsonl` | fixed 2026-09-15 (`c659c88c`) — pull `main` | — |
| Nominatim / geocoding "unresolved" | geocoding is off in the admin capture path by design; the CLI path needs a non-intercepting network | expected |
| `git push` fails with a certificate error | TLS-intercepting network | `git -c http.sslVerify=false push` |
