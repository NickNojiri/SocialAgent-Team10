# SpotBot

**Turn the Instagram reels your friends already share into places you actually go.**

[![CI](https://github.com/NickNojiri/SocialAgent-Team10/actions/workflows/ci.yml/badge.svg)](https://github.com/NickNojiri/SocialAgent-Team10/actions/workflows/ci.yml)
&nbsp;·&nbsp; Local-first (Ollama + OpenStreetMap) &nbsp;·&nbsp; 1,398 offline tests passing

Your group chat is full of "we should go here!" reels that nobody ever acts on.
SpotBot reads those reels — **caption *and* spoken audio** — figures out the venue,
time, and location with a local LLM, and turns each one into a **votable card** in
Discord. When you're ready to actually go out, `/plan` reads the recent chat and
puts together an outing the group can vote on.

No spreadsheets. No copy-paste. Paste a link, get a plan.

> **CECS 456 grader:** the machine-learning project (the M2 place picker) and how to run it are in
> [docs/CECS456_PROJECT.md](docs/CECS456_PROJECT.md).

![A captured reel rendered as a spot card with vote buttons](docs/images/discord_spot_card.png)

---

## Highlights

- 🎬 **Paste-and-go capture** — drop an Instagram reel/post link in a DM, an
  `@mention`, or a designated drop channel. No command required.
- 🗣️ **Hears what the caption doesn't say** — reels often *say* the venue out loud.
  SpotBot transcribes the audio locally (Whisper) and feeds it to the LLM alongside
  the caption, so a spot mentioned only in speech still gets captured.
- 🗳️ **One shared catalog** — every spot is a card with persistent vote buttons.
  Votes from Discord and the web admin land in the same store and survive restarts.
- 🧭 **Group planning** — `/plan` infers the vibe / area / time from recent chat and
  opens a thread with picks to vote on.
- 🔒 **Local-first & private** — the LLM (Ollama) and geocoding (OpenStreetMap) run
  locally or on free open APIs. Post text never leaves your machine.
- 🌐 **Web admin + API** — a FastAPI catalog UI and a recommend/plan service share the
  same data, so the bot and the browser are always in sync.

---

## What it looks like

**Capture → card.** Paste a reel; SpotBot replies with a spot card — thumbnail, map
link, and who's in. 👍 *Want to go*, 👎 *Not for me*, ✨ *Add suggestions* (posts
similar spots as their own votable cards), or *Remove* it. When enough people are
in (default 3), SpotBot offers to **lock it in as a Discord Scheduled Event**.

![Spot card](docs/images/discord_spot_card.png)

**Plan the outing — `/plan`.** It reflects back what it heard, then drops picks to vote on.

![/plan card](docs/images/discord_plan_card.png)

**First-time nudge.** A DM with no link gets a friendly onboarding card.

![Onboarding card](docs/images/discord_welcome_card.png)

> These are mockups rendered straight from the bot's embed/button code
> (`app/cards.py`, `app/bot.py`) via `python scripts/gen_ui_mockups.py`.

---

## How it works

```
Instagram reel ──► Discord (DM / @mention / drop channel)
                        │
                        ▼
                 ┌──────────────┐   Playwright fetch → caption + mp4
                 │  Ingestion   │   Whisper → spoken transcript
                 │   pipeline   │   Slot parser (+ optional local LLM) → venue · category
                 │              │   OpenStreetMap → coordinates
                 │              │   Time parser → schedule
                 └──────┬───────┘
                        ▼
                 ChromaDB catalog  ◄──►  Web admin (:8010)
                        │
                        ▼
        Spot card with vote buttons  +  /events · /plan recommendations
```

The capture pipeline degrades gracefully at every stage: no audio → caption only;
no LLM → keyword heuristics; no geocoder → "location unresolved". A reel never
hard-fails a run. Full architecture: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**
(processes, data, trust boundaries) and **[docs/PIPELINE.md](docs/PIPELINE.md)** (stage
internals); decisions are recorded in **[docs/adr/](docs/adr/README.md)**.

---

## Quick start

> 🎓 **Joining the capstone team?** Start at [docs/KICKOFF.md](docs/KICKOFF.md) — setup,
> the honest state of the project, tracks, and your first task.
>
> 📗 **Step-by-step with troubleshooting:** [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)
> — from `git clone` to your first spot card, every step with a "how do I know it
> worked?" check. For server members, hand out **[docs/USER_GUIDE.md](docs/USER_GUIDE.md)**.

### Prerequisites

- **Python 3.12**
- **[Ollama](https://ollama.com/download)** running locally, with a model pulled
  (`ollama pull llama3.1:8b`)
- A **Discord bot token** with the *Message Content* intent enabled
  ([Discord Developer Portal](https://discord.com/developers/applications))
- **Docker** (for the containerized path) — or just Python for the local path
- *Optional, for reel-audio transcription:* `ffmpeg` + `pip install faster-whisper`

### 1. Configure

```bash
cp .env.example .env
# then edit .env and set DISCORD_TOKEN=...
```

### 2a. Run with Docker (recommended)

```bash
docker compose up --build
```

This starts the bot, the LLM service, the database, and the recommend service.
Ollama runs on the host and is reached via `host.docker.internal`.

### 2b. Run locally (Windows-friendly)

```powershell
.\scripts\setup.ps1        # one-time: venv + dependencies
.\scripts\run_local.ps1    # starts admin (:8010) + recommend (:8003) + the bot
```

On networks that intercept TLS (campus / corporate) and break the bot's
connection to Discord, add `-InsecureSsl` (or set `BOT_INSECURE_SSL=1`).

### 3. Invite the bot and try it

Invite the bot to your server, then **paste an Instagram reel link in a DM** — or run
`/dropchannel` in a channel and paste links there. You'll get a spot card back.

---

## Using the bot

**The main loop needs no commands — or setup:** paste an Instagram link in *any*
channel the bot can read (or a DM) and SpotBot captures it and posts a card,
with a live status message while it works (~30s). If a capture fails, the reply
carries **Retry** and **Add manually** buttons so a paste is never wasted.
Channels where you don't want capture: `/mute`.

Slash commands fill in the rest:

| Command | What it does |
|---|---|
| `/setup` | How the bot works + this channel's settings (ephemeral). |
| `/plan` | Read the recent chat and plan an outing together (opens a thread with picks). |
| `/events <vibe>` | Find spots matching a vibe, e.g. `/events late night tacos`. |
| `/browse [category]` | Flip through saved spots — by category or everything, as votable cards. |
| `/catalog` | Show the top-voted spots in the catalog. |
| `/digest` | Quick summary: spot count, top-voted, nights out, still-unplanned. |
| `/share` | The link to this server's public catalog page. |
| `/mute` | Toggle reel capture off/on in the current channel. |
| `/suggestions on|off` | Toggle automatic spot suggestions in the current channel. |
| `/help` | How to save spots with the bot. |

On a spot card: **Want to go** (👍) and **Not for me** (👎) vote — the card shows
*who's* in, not just a count · **Add suggestions** (✨) posts similar spots as their
own votable cards · **Edit** (✏️) opens a pre-filled form to fix the venue or vibe ·
**Remove** deletes it (requires *Manage Messages* in a server).
At **quorum** (`SPOT_QUORUM`, default 3) the bot offers a 📅 **Lock it in** button
that creates a Discord Scheduled Event (the spot's resolved time, or next Friday
7pm) with the map link as its location.

Every Discord server gets its **own catalog** (DM captures go to your personal
stash), and each catalog has a read-only **share page** — get the link with `/share`
(it carries a read-only token, so it can't be used to see other servers or change
anything) — safe to send to friends who don't have the bot yet.

---

## Configuration

All settings come from `.env` (see `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `DISCORD_TOKEN` | — | **Required.** Your Discord bot token. |
| `SPOTBOT_SIGNING_KEY` | — | **Required.** Secret that signs every catalog request, so no one can read or change another server's spots. Created by `setup.ps1` / `python scripts/ensure_signing_key.py`. |
| `SPOTBOT_SIGNING_KEY_PREVIOUS` | unset | Set only by `scripts/rotate_signing_key.py --grace` during a planned rotation: the old key, still accepted until `--end-grace`. See RUNBOOK "Secrets". |
| `OLLAMA_URL` | `http://host.docker.internal:11434` | Where Ollama is reachable. |
| `OLLAMA_MODEL` | `llama3.2` | Local model for extraction. |
| `BOT_CHANNEL_ID` | `0` | Limit the bot to one channel, or `0` for anywhere. |
| `LLM_URL` / `DB_URL` / `RECOMMEND_URL` | internal `:8001` / `:8002` / `:8003` | Service URLs. |
| `INGEST_URL` / `ADMIN_URL` | `http://host.docker.internal:8010` | Catalog/admin app. |
| `CHROMA_PATH` | `data` | Path to the Chroma vector store. |
| `SPOT_QUORUM` | `3` | "Want to go" votes needed before the bot offers to lock in an event. |
| `BOT_TZ` | `America/Los_Angeles` | Timezone for the default event time (next Friday 7pm). |
| `IG_USERNAME` / `IG_PASSWORD` | unset | Optional burner account for the authed IG fetch path (`pip install instagrapi`). |
| `BOT_INSECURE_SSL` | unset | Set to `1` to skip TLS verification on intercepting proxies. |

Services and ports: **bot** (Discord) · **llm** `:8001` · **db** `:8002` ·
**recommend** `:8003` · **admin** `:8010`.

---

## Testing

```bash
pip install -r requirements.txt
pytest -k "not live"          # full offline suite — 143 passing
```

`live`-marked tests need real network access plus Ollama and are skipped offline.
CI runs the offline ingestion suite on every push. To validate the live
reel transcribe + summarize path end-to-end, follow
**[docs/REEL_TRANSCRIBE_TEST_PLAN.md](docs/REEL_TRANSCRIBE_TEST_PLAN.md)**.

---

## Privacy & guardrails

- **Local LLM** — captions and transcripts are processed by Ollama on your machine;
  nothing is sent to a third-party model API.
- **Public content only** — SpotBot fetches the URLs you give it, one at a time, with
  per-domain throttling. No login automation, no captcha bypass, no crawling. A
  login-walled URL is reported as such, never circumvented.
- **You own the data** — the catalog is a local ChromaDB store; remove any spot from
  Discord or the web admin at any time.

Intended for small-scale personal and educational use.

---

## Project structure

```
SocialAgent-Team10/
├── app/                # Discord bot
│   ├── bot.py              # paste-and-go capture, /plan, /events, drop channels
│   └── cards.py            # spot embeds + persistent vote / similar / remove buttons
├── src/ingestion/      # Capture → LLM → geo → time → Chroma pipeline
│   ├── pipeline/           # incl. transcriber.py (reel audio → text)
│   ├── browser/            # Playwright session manager + IG embed fallback
│   └── serving/            # admin web UI (:8010) + recommend/plan API (:8003)
├── llm/  ·  db/  ·  recommend/   # containerized services
├── scripts/            # setup.ps1 / run_local.ps1, demos, gen_ui_mockups.py
├── docs/               # PIPELINE.md, RUNBOOK.md, test plans, UI mockups
├── test_*.py           # offline test suite (pytest -k "not live")
└── docker-compose.yml  # bot + llm + db + recommend
```

---

## Roadmap

The full product plan — hosted bot + OSS core, Discord UX phases, capture sources,
web companion, and the growth playbook — lives in
**[docs/PRODUCT_ROADMAP.md](docs/PRODUCT_ROADMAP.md)**.

Shipped from the first slice: ✅ spot card v2 (thumbnails + map links) ·
✅ per-server catalogs (multi-tenant foundation) · ✅ who's-in votes + quorum →
Discord Scheduled Events · ✅ read-only share page (`/share`) · ✅ authed IG
source (offline foundation). Next up:

- **Measure capture reliability live** with a burner account — see
  [docs/IG_AUTH_INGESTION_PLAN.md](docs/IG_AUTH_INGESTION_PLAN.md).
- **TikTok / YouTube Shorts capture** and the job queue for hosted scale.
- **`/setup` wizard**, weekly digests, and the map view on the share page.

---

## Tech stack

Discord.py · Playwright · Ollama (local LLM) · faster-whisper (speech-to-text) ·
OpenStreetMap (Nominatim/Overpass) · ChromaDB · FastAPI · Docker.
