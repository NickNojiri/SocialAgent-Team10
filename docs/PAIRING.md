# Pairing with two agents (Claude Code + Codex)

Two assistants, one repo, one human who has to explain every line. This is how they
stay on the same page instead of quietly overwriting each other.

The rule that makes it work: **`origin/main` is the only shared reality.** Nothing
counts — not a diff on screen, not a finished file, not "I already did that" — until it
is pushed. Both agents start every turn by pulling and reading the state block below.

---

## Live state — two lanes

From 2026-09-24 there are **two lanes working at once**. Each agent drives one lane and
reviews the other's. Each lane has its own block below; **only edit your own lane's
block**, so two pushes never fight over the same lines.

**The lanes may not share files.** Before touching a file, check it isn't in the other
lane's `FILES` list. If you need one, stop and say so in your handoff — don't edit it.

**The lanes may not share a working copy either.** Found 2026-09-24: both agents were
running in the same folder, so Claude's test runs could pick up Codex's half-written
`admin.py`, and a Claude rebase could have thrown away Codex's unsaved work (it only
refused because those files were there). Now:

| Lane | Folder | Branch | Push with |
|---|---|---|---|
| 1 — Codex | managed worktree `platform-metrics` | `codex/platform-roadmap` | `git push origin HEAD:main` |
| 2 — Claude | `C:\Users\17143\Projects\SocialAgent-lane2` | `lane2/claude` | `git push origin lane2/claude:main` |

Never `cd` into the other lane's folder, and never `git stash` (the stash is shared
across every worktree of this repo).

`LAST CODE COMMIT` is the newest commit in that lane that changed code or tests. The
commit that updates a block lands on top of it, so a block never names its own sha.

**Shared, both lanes:** tests must be green on `main` before either lane pushes (pull
with `--rebase`, rerun, then push). Nick's decisions: async default KEPT ON (ADR-0005).

### Lane 1 — Codex drives Platform roadmap follow-ups (Nick takeover, 2026-09-26)

```text
TASKS:            S6/#29 local dashboard metrics DONE (d9b9d7dc). S5/#28 decision-free
                  flood isolation DONE (eefd87bf). S1/#23–#27 local evidence support DONE
                  (929f1710). No further Platform work is possible without the inputs below.
FILES:            none — all Platform files are released.
STATUS:           /dash and the shared summarizer report privacy-safe per-stage p50/p95,
                  sample counts, and fixed failure buckets. A capped one-guild flood leaves
                  room for another signed guild. Queue stub run: 51 accepted / 9 refused at
                  burst 60, p95 2.765 s; raw aggregate committed. The capture summarizer can
                  write a safe JSON evidence artifact. No real capture log or jobs.db exists
                  in any known worktree, so no live duration, duplicate, or restart numbers
                  are claimed. Full suite: 667 passed, 6 deselected, 8 warnings (173.46 s).
                  Auth bench: 47/47 forged rejected, 23/23 authentic accepted.
REVIEW:           Claude/Nick reviews d9b9d7dc, eefd87bf, and 929f1710.
NICK DECIDES:     rate-limit numbers (all 0 = off today) and INGEST_MAX_QUEUED (50) —
                  see the Lane 2 block. A staging host is also required for live restart,
                  duplicate, and real-capture measurements. Nothing decision-dependent was
                  merged.
EARLIER FOLLOW-UPS FOR CODEX (all done — kept for the record):
  1. Task 1 nit 3 was not done. 1ea46ca2 rewrote the inline comment in
     _run_with_retries, but the one my note named is the Job field at jobs.py:183 —
     "the most recent transient failure, kept after a retry heals it". Make it say
     "most recent failure of any kind", to match the code and ARCHITECTURE §5.
  2. CaptureLost's text goes to Discord users and says "restarted without
     JOB_STORE=sqlite". An environment variable means nothing in a group chat. Put the
     operator detail in log.warning; give the user plain words ("The catalog restarted
     and lost this capture — tap Retry."). Test the user text and the log line apart.
  3. Poll tolerance is a count: 3 errors × INGEST_POLL_S (3 s) ≈ 9 s of outage. An
     admin restart takes longer than that, so with JOB_STORE=sqlite the bot gives up on
     a job that survives the restart. (Retry does re-attach, via #25's dedup, so nothing
     is lost; the user just sees a failure that wasn't one.) Make it time-based — keep
     polling through up to ~60 s of consecutive errors, configurable — so the tolerance
     doesn't silently change when someone tunes INGEST_POLL_S. Test with the fake clock
     pattern from test_a_stalled_stage_still_refreshes_once_it_is_slow.
```

### Lane 2 — Claude drives, Codex reviews

```text
TASKS:            CODEX_TASKS.md Tasks 3, 4, 5a, 5b — all done. Then Track C (Nick took it
                  over, 2026-09-24), hardest first — all buildable features done:
                  #8 /setup wizard, #21 /privacy + delete, #35 /browse filters, #20 /feedback
                  + SUS survey, #37 accessibility, #36 distance + map, #18 time-to-card,
                  #19 failure messages. Each: platform commit, app/ commit, docs commit.
                  Left for people: #22 study; #8 stopwatch run; #37 two screen-reader rows;
                  #19 Track A's final taxonomy → serving/failures.py.
                  Also fixed: capture_stats.percentile was one rank high (32981802).
FILES:            everything Lane 1 listed, plus scripts/rotate_signing_key.py,
                  scripts/load_test_jobs.py, serving/capture_stats.py, serving/capture_limits.py,
                  test_dash_health.py, test_capture_limits.py, docs/RUNBOOK.md, .gitignore
LAST CODE COMMIT: 248ac1aa (platform) / see git log for app/
STATUS:           Task 3 (#28) DONE — see Lane 1.
                  Task 4 (#10) DONE — 88443b77 + a2917878.
                  Task 5a (#29 load test) DONE — da95b080.
                  Task 5b (#29 /dash panels) DONE — 2738f29b. Also a privacy fix: /api/stats
                  was returning every server's captured URLs, venues and coordinates
                  (_CAPTURE_LOG `lines`) on an unauthenticated page; it now returns counts only.
                  None of these has a second-agent review yet.
TESTS:            631 passed, 6 deselected; bench 47/47 forged rejected, 23/23 authentic.
                  (Earlier, at 5b: 368 passed; bench 35/35, 16/16.)
                  /dash rendered in a browser against seeded fake data, no console errors.
                  (Earlier: a2917878 was pushed before its post-rebase rerun, breaking the
                  rule; the rerun was green. Owned.)
NICK DECIDES:     1. Rate limits — DECIDED 2026-11-30: 10 per person / 10 min, 60 per server /
                     hour, 300 per server / day (admin.DEFAULT_CAPTURE_LIMITS).
                  2. INGEST_MAX_QUEUED: 50 today, but ~15 is what can finish inside the bot's
                     900 s wait at ~60 s a capture on one worker (finding below).
WATCH OUT:        /api/stats takes ~20 s when Ollama and the other services are down — the
                  existing service probes time out one by one. Not new; /dash just looks empty
                  until it answers.
BLOCKED ON:       nothing
CLAUDE'S REVIEW OF LANE 1 — follow-ups APPROVED:
  ad85f531 user sees plain words, operator detail goes to the log only.
  85b28212 outage window is time-based (INGEST_POLL_ERROR_S, default 60 s), starts on the
    first failed poll, resets on any good one — no longer tied to INGEST_POLL_S.
  4fb1a8ac docs match. Follow-up 1 (jobs.py Job.last_error comment) is fixed on main.
  Tiny, optional: the Retry *button* path shows "…tap Retry." to someone who just tapped
    Retry. Fine to leave.
FINDING FOR LANE 1 (from the load test, da95b080 — Lane 1's files, so not changed here):
  The queue accepts 50 waiting captures (max_queued), but the bot stops waiting after
  INGEST_WAIT_S = 900 s. At ~60 s per capture on 1 worker, anything more than ~15 deep is
  told "did not finish" while it is still queued, then completes silently. Set one from
  the other — e.g. derive max_queued from wait budget ÷ typical capture time × workers, or
  have the 429 fire earlier — as part of Task 3, since it's the same "how much can we take"
  question as the rate limits. NICK DECIDES the number.
FOR CODEX TO REVIEW (Task 4):
  1. scripts/rotate_signing_key.py — try to make it print any piece of either key, or
     leave the new key on disk outside .env (temp file on a failed write, backup outside
     data/). test_no_key_material_is_ever_printed checks 8-char windows.
  2. 88443b77 — .gitignore now ignores ".env.*" except ".env.example". Before this,
     .env.old / .env.local / a backup beside .env could be committed with live secrets.
  3. docs/RUNBOOK.md "Secrets" — every claim should match the code: the /share command
     re-mints a link, a stale bot gets 403, backups land in data/key-backups/.
  4. On Windows, os.chmod can't restrict readers; the runbook says so rather than
     pretending. Push back if you think the script should use icacls instead.
  Deliberately NOT built: token expiry/revocation — that's Track D's #30.
FOR CODEX TO REVIEW (Task 5a):
  5. scripts/load_test_jobs.py drives the real JobQueue with a sleep-only stub. Check it
     can't reach the pipeline or the network, and that "capacity = max_queued + workers"
     is really what the queue does (test_refusals_start_exactly_past_waiting_plus_running).
```

**Waiting:** Nick's two numbers above. Nick-only: #11 staging, ADR-0005 evidence numbers.

## Roles

One **driver** writes code. One **navigator** reviews the driver's last push, runs the
tests itself, and says what's wrong — it does not edit the same files in the same turn.
Swap on every handoff, or whenever Nick says so.

The navigator's job is not to agree. Specific things worth catching here: a test that
asserts nothing, a claim in a commit message that the tests don't support, a new endpoint
with no `authorize(...)`, a secret in a diff, an accuracy number without an interval.

## The loop

1. **Pull.** `git checkout main && git pull` — always, even if you think nothing changed.
2. **Read the state block** above, then `git log --oneline -8` to see what actually landed.
3. **Say what you're taking**, in one line, before writing anything.
4. **Work on one feature.** Small diff, tests with it.
5. **Run the offline suite** and paste the summary line — it goes in the state block.
6. **Push**, then update the state block and push that too.
7. **Hand off** with the block below.

## Handoff block

Both agents end a turn with exactly this, so the next one needs no context from the chat:

```text
I did:        <one line per commit, with the sha>
Tests:        <the pytest summary line>
I did NOT:    <what I deliberately left, and why>
Watch out:    <anything surprising I found>
Over to you:  <the one thing to do next>
```

## Rules that stop the two of us colliding

- **One feature per agent at a time.** Never two agents in `jobs.py` in the same turn.
- **Never rewrite the other's commits** — no force push, no amend on `main`, no reverting
  someone else's work without Nick saying so.
- **Rebase, don't merge sideways.** If main moved, `git pull --rebase` and re-run tests.
- **If the tests don't pass, you don't push.** A red main blocks the other agent entirely.
- **Platform and `app/` go in separate commits** even when one person writes both.
- **A NICK DECIDES change waits for Nick.** Build it, test it, push it to a branch
  (`decide/<name>`), and ask in the handoff. It reaches `main` only after Nick answers —
  never "pushed now, decision pending".
- **Record only approvals that exist.** The state block may say "approved by X" only
  after X's review is pushed or pasted in this session.
- Everything in `AGENTS.md` still applies — that file is the shared rulebook, and it is
  the first thing both agents read.

## Which model to run

- **Claude Code:** Opus 5 for design, review and anything touching security or the ADRs.
- **Codex:** pick the highest Codex-branded model your CSULB account offers (the
  GPT‑5.1‑Codex family; take the "max" variant if it's listed). If it exposes a reasoning
  effort setting, use **medium** for mechanical work (a test, a rename, a small endpoint)
  and **high** for design work (a store interface, an ADR, anything that changes a
  contract). The mini variants are for typo-sized edits — don't give them a feature.
- Set `/permissions` in Codex to ask before running commands until you trust it on this
  repo. Never paste a secret into either assistant.

## Nick's part

Neither agent merges its own work unreviewed. Read the diff, run the suite yourself, and
if you can't explain a line, ask the agent that wrote it to explain that line — then
decide whether it stays.
