# Track A — Capture & Data Sources

**Specialist:** [Member 2 full name] · **Directed by:** Nick (Architecture & Platform)
**Points:** 460 across 6 features · **Demo-day claim:** *"I raised capture success on real
posts and recovered reels whose venue lives only in the comments."*

You own the front door. Everything downstream — accuracy, cards, votes, events — is
worthless if the reel never gets fetched. Your job is to make capture work on posts nobody
hand-picked, and to make it fail safely when it can't.

---

## 1. Handoff — what already exists

**The path a pasted link takes:** `app/cards.py` sends the URL to the ingestion service →
`src/ingestion/pipeline/orchestrator.py` runs the stages → fetch → transcribe → extract →
geo → temporal → save. Your area is the fetch stage and everything that feeds it.

| File | What it is |
|---|---|
| `src/ingestion/sources/ig_authed.py` | The logged-in Instagram fetch path (uses `IG_USERNAME` / `IG_PASSWORD` from `.env`) |
| `src/ingestion/pipeline/orchestrator.py` | `IngestionPipeline`, `RunReport`, the stage callbacks |
| `scripts/seed_corpus.py` | Batch-runs a list of URLs through capture — the seed of your harness |
| `scripts/pull_dm_reels.py`, `scripts/watch_dm_reels.py` | Where reel URLs come from |
| `test_ig_authed.py`, `test_ig_embed.py`, `test_tiktok.py`, `test_ig_live.py` | Existing coverage (`test_ig_live.py` is a live test — deselected by `-k "not live"`) |

**Honest numbers you inherit:** the only recorded live capture result is **13/13 on a
curated list** (July 2026) — a list somebody picked, on reels that were public at the
time. There is **no measured pass rate on random reels**, and the login wall has moved
since. Treat 13/13 as "it can work," not as a rate. Producing the real number is your
Phase 1 feature, and it is the number the whole semester's reliability story rests on.

**Traps that have already bitten people:**
- Instagram's `og:video` tag is often missing/wrong — the working mp4 comes from the
  `video_versions` JSON. Don't "fix" that back.
- The video download is the slow part. Timeouts here look like extraction failures.
- Reels where the venue is only in the comments are **not** capture failures — they are
  feature #15. Sort them as their own failure class from day one.
- Never commit `.env`, a session cookie, or anything under `data/`.

---

## 2. Your features

| # | Feature | Need | Pts | Phase |
|---|---|---|---|---|
| 1 | Live capture reliability harness | Must | 60 | 1 |
| 3 | Capture input hardening — SSRF + download safety 🔒 | Must | 60 | 1 |
| 2 | Authenticated capture + fallback chain | Must | 100 | 2 |
| 15 | Gatekept-reel recovery ★ | Should | 100 | 3 |
| 14 | Safe-link guard | Should | 40 | 4 |
| 33 | TikTok + YouTube Shorts capture | Nice | 100 | 4 |

★ unique to SpotBot · 🔒 your security feature

---

## 3. To-do list

### Phase 1 — Sep 15 – Oct 3 (120 pts)

**#1 Live capture reliability harness (60)**
- [x] Collect 50+ reel URLs nobody hand-picked (`scripts/pull_dm_reels.py`, or a random
      slice of `fixtures/labels.jsonl` URLs).
- [x] Write `scripts/capture_harness.py`: runs the batch unattended, one row per URL.
- [x] Record for every URL: outcome, elapsed seconds, and a failure class —
      `login_wall`, `no_video`, `timeout`, `no_venue`, `not_a_place`, `other`.
- [x] Emit a summary table + a JSON/CSV artifact that Nick's dashboard can read later.
- [x] **Done when:** you can state the pass rate on 50+ random reels with the failure
      breakdown, and re-run it with one command. (Oct 17: 50 random reels, **68% pass**;
      misses 13 no venue, 3 not a place: `docs/results/capture-harness-2026-10-17.json`.)

**#3 Capture input hardening — SSRF + download safety (60) 🔒**
- [x] Resolve the host before fetching; refuse private/loopback/link-local ranges
      (127/8, 10/8, 172.16/12, 192.168/16, 169.254/16, ::1, fc00::/7) **and** any
      redirect that lands on one.
- [x] Cap download size (hard byte limit, enforced while streaming, not after) and check
      the content type before writing a file.
- [x] Tests: an internal URL, a redirect to an internal URL, an oversized body, and a
      wrong content type are each refused — with no file written.
- [x] **Done when:** those four tests pass in CI and a pasted `http://169.254.169.254/...`
      is refused before any network call. This is threat-model **T3**. **Done Nov 8**
      (`browser/url_guard.py`, `test_capture_download_safety.py`; review: Blessie).

### Phase 2 — Oct 6 – Oct 24 (100 pts)

**#2 Authenticated capture + fallback chain (100)**
- [x] Define one fetch interface so any source can be swapped (incl. a paid lookup later).
      *(`sources.CaptureSource`: `fetch_url(url) -> RawPostSnapshot | None`; the authed
      client and the DM-share store both meet it, `test_capture_harness.py` checks.)*
- [x] Order the chain: logged-in → public page → embed page → "add it manually."
      *(`IngestionPipeline._capture`, recorded per URL as `capture_path`.)*
- [x] Retry only temporary errors (timeout, 5xx, rate limit) with backoff; never retry a
      login wall or a deleted post. *(`serving/jobs.py::retryable_urls`, Track N #26.)*
- [ ] Re-run the Phase 1 harness and report the pass rate **before vs after**. *(Ready:
      rows now record the rung, and `--compare BEFORE AFTER` prints both pass rates and
      each recovered reel with its rung. Still to do: the live run, on a machine allowed to
      contact Instagram — `python scripts/capture_harness.py --output
      docs/results/capture-harness-<date>.json`, then compare with the Oct 17 report.)*
- [ ] **Done when:** the harness number goes up and you can show which fallback rung
      rescued each recovered reel.

### Phase 3 — Oct 27 – Nov 14 (100 pts)

**#15 Gatekept-reel recovery ★ (100)**
- [x] Pull the top ~10 comments for a reel whose caption has no venue.
      *(`extractors/comments.py::comments_from_html`: the first 10 distinct comments the
      captured page embeds, from any JSON key with "comment" in it. No extra request.
      Logged-out pages often carry none, so expect this to fire mostly on logged-in captures.)*
- [x] Feed comment text into the extraction input as a *separate, clearly-labeled*
      field — Track B's grounding guard (#7) needs to know it came from comments.
      *(`RawPostSnapshot.comments: list[PostComment]` (author, text); corpus rows can
      carry `input.comments` in the same shape. It never joins the caption, never sets
      the category, and is never sent to the LLM. The parser reads it only when the post
      itself names no place (`normalizer.comment_venue`, slot `comments`, confidence 0.45),
      and only a name two different commenters agree on, or the poster says in a reply.)*
- [x] Split the outcome: "a real place with no name yet" (ask the group) vs "not a place"
      (reject). Never silently drop a real place. *(Already two failure classes in
      `serving/failures.py`: `no_venue` → "I read it, but couldn't tell which place it's
      about. If you know, add it yourself." and `not_a_place` → the 💭 list. Both keep the
      reel's gist, so neither is a silent drop.)*
- [ ] **Done when:** at least one comments-only reel from the corpus captures with the
      right venue, and the 16 `needs_review` rows in `fixtures/labels.jsonl` are re-run
      to see how many are now recoverable. *(`python scripts/recover_gatekept.py` re-runs
      them — 16 `needs_recapture` rows plus real places with no labeled venue: 40 rows, 22
      train/dev. Today it reports 0 with comments: the corpus never stored any. Still to
      do, on a teammate's machine: capture those reels with comments and run
      `python scripts/recover_gatekept.py --comments caps.jsonl`.)*

### Phase 4 — Nov 17 – Dec 11 (140 pts)

**#14 Safe-link guard (40)**
- [x] Allow only Instagram, TikTok and YouTube link shapes; reject everything else
      before any network call, with a plain-language message. *(`serving/link_policy.py`:
      Instagram, TikTok, YouTube Shorts only; shorteners named as such. The bot answers a
      bit.ly paste with `cards.SHORT_LINK_REPLY`.)*
- [x] **Done when:** a pasted non-supported link is refused instantly, with a test.
      *(`test_link_policy.py`, `app/test_bot.py::test_shortened_link_is_refused_with_a_reason`.)*

**#33 TikTok + YouTube Shorts capture (100)**
- [x] Move the TikTok extractor from test pages to live pages (`test_tiktok.py` is your
      starting point). It now reads the record live pages embed
      (`__UNIVERSAL_DATA_FOR_REHYDRATION__`, older `SIGI_STATE`): full caption, handle,
      place tag; og: tags stay the fallback.
- [x] Add YouTube Shorts as a third source behind the same fetch interface from #2
      (`extractors/youtube.py`; the bot picks up `youtube.com/shorts/…` links).
- [ ] **Done when:** one TikTok and one Short each produce a spot card end to end. Offline
      this passes on fixture pages (`test_youtube_shorts.py`); still to do is one real
      TikTok and one real Short pasted into Discord, on a teammate's machine. The fixture
      page shapes are written from the current markup and need that live check.

---

## 4. Commands you live in

```bash
pytest -k "not live" -q
```
```bash
python scripts/seed_corpus.py reels.txt --skip-existing --out fixtures/labels.batchN.jsonl
```
```bash
python scripts/smoke_ingest.py
```

### Live capture reliability harness

Run the Phase 1 measurement from the repository root on a Mac with home Wi-Fi:

```bash
.venv/bin/python scripts/capture_harness.py \
  --source fixtures/labels.jsonl \
  --sample-size 50 \
  --seed 20261017 \
  --output docs/results/capture-harness-2026-10-17.json
```

The seed selects the same 50 unique `/reel/` URLs from the sorted corpus URL
pool every time; labels and expected outcomes do not affect selection. The JSON
also records the corpus SHA-256 and the exact selected URLs.

This is the public, logged-out baseline: browser fetch and the embed fallback,
then the existing heuristic extractor and validator. Ollama, authenticated
sessions, transcription/video downloads, OCR, geocoding, temporal resolution,
raw-page snapshots, JSONL storage, and ChromaDB are disabled. The report in
`docs/results/` is the run's only persistent output. Review it for 50 result
rows and no sensitive data, then commit it as the Phase 1 evidence artifact.

---

## 5. Handoffs you owe, and receive

**You owe Track B (Accuracy)** — by **end of Phase 1**: the failure taxonomy from #1.
B's numbers are only meaningful once "the extractor was wrong" is separated from "the
video never downloaded." Give them the failure-class field name and the artifact path.

**You owe Track B again** — during **Phase 3**: tell them the moment comment text starts
entering the extraction input (#15), and with what field name. Comment text is attacker-
controlled; their grounding guard (#7) must treat it as hostile and must know it exists.

**You owe Track D (Cybersecurity)** — by **mid-Phase 1**: a list of every outbound fetch
your code can make. D's simulated attack (#12) targets exactly those.

**You owe Track C (Experience)** — by **Phase 2**: the final failure-class names, so
their "clear failure messages" (#19) say the right thing per class.

**You receive from Nick** — Phase 2: capture moves to a background job (#27). Your fetch
path must report stage progress through the `on_stage` callback in `orchestrator.py`
rather than assuming it runs inline.

**You receive from Track D** — Phase 1: the attack run will probe your fetch path. Fix
what it finds; don't argue with it.

---

## 6. Where to ask

Post in the team channel with: the URL class you're on, the command you ran, and the
output. Nick reviews every PR — tag him. If a capture question is really an accuracy
question (the fetch worked, the venue is wrong), it belongs to Track B.
