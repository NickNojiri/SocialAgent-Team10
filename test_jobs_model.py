"""The capture queue checked in every order, not only the ones we thought of.

`scripts/jobs_model.py` writes JobQueue down as a state machine and walks every
state it can reach. These tests hold it to three things:

  1. every promise holds in every reachable state, and the attempt bound the
     maths gives, (1 + max_retries)(1 + max_recoveries), is reached exactly —
     so the bound is both safe and tight;
  2. every planted bug is caught (a check that misses a planted bug proves nothing);
  3. the model is the code: random walks through the model are replayed on the
     real JobQueue + SqliteJobStore, and both must agree after every step.

Plus regression tests for the bug the model found on 2026-12-15: a capture
interrupted by a deploy was requeued with a stale finished_at, and the hourly
sweep() then deleted it while it was still waiting to run.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import random
import sys
import time
from pathlib import Path

import pytest

from src.ingestion.serving import jobs as jobs_mod
from src.ingestion.serving.jobs import JobQueue, QueueFull, SqliteJobStore

_spec = importlib.util.spec_from_file_location(
    "jobs_model", Path(__file__).parent / "scripts" / "jobs_model.py"
)
jm = importlib.util.module_from_spec(_spec)
sys.modules["jobs_model"] = jm           # dataclasses look their module up by name
_spec.loader.exec_module(jm)

# Big enough for every planted bug to show (recover_forever needs two restarts)
# and for a full queue (two links, room for one waiting job), small enough to
# walk in a few seconds.
CI = jm.Config(max_retries=1, max_restarts=2, max_queued=1)


@functools.lru_cache(maxsize=None)
def _walk(cfg):
    return jm.check(cfg)


# ── 1. every promise, every state; the bound is the maths' bound ──────────────


def test_every_promise_holds_in_every_reachable_state():
    res = _walk(CI)
    assert res.violations == [] and res.stuck == [], _report(CI, res)
    assert res.states > 100_000                  # the walk really covered the space


def test_the_attempt_bound_is_exact():
    # (1 + R) runs per pickup, one pickup plus M recoveries: (1+R)(1+M) runs at most.
    # The walk reaches that number, so the bound is not loose either.
    res = _walk(CI)
    assert CI.attempt_bound == (1 + 1) * (1 + 1) == 4
    assert res.max_attempts == CI.attempt_bound


def test_backoff_is_the_capped_doubling_the_docstring_promises():
    q = JobQueue(lambda *a: None, max_retries=6, backoff_base_s=5, backoff_cap_s=60)
    waits = [q.backoff_s(k) for k in range(1, 7)]
    assert waits == [min(60, 5 * 2 ** (k - 1)) for k in range(1, 7)] == [5, 10, 20, 40, 60, 60]
    # With the service's defaults (R = 2) one job waits at most 5 + 10 = 15 s between tries.
    default = JobQueue(lambda *a: None)
    assert sum(default.backoff_s(k) for k in range(1, default.max_retries + 1)) == 15


# ── 2. plant each bug; the checker must catch it ──────────────────────────────


@pytest.mark.parametrize("bug", sorted(jm.BUGS))
def test_each_planted_bug_is_caught(bug):
    res = jm.check(jm.Config(max_retries=1, max_restarts=2, max_queued=1, bugs=frozenset([bug])),
                   first_only=True)
    assert not res.ok, f"planted bug {bug!r} ({jm.BUGS[bug]}) went unnoticed"


def test_a_caught_bug_comes_with_its_shortest_trace():
    res = jm.check(jm.Config(max_retries=1, max_restarts=1, bugs=frozenset(["no_dedup"])),
                   first_only=True)
    rule, trace = res.violations[0][0].rule, res.violations[0][1]
    assert rule == "a link is never captured twice at once"
    assert trace == ["paste a -> new job 0", "paste a -> new job 1"]


# ── 3. the model is the code ────────────────────────────────────────────────


GUILD = "g"


def _real(link: str) -> str:
    return f"https://x.test/{link}"


def _link(url: str) -> str:
    return url.rsplit("/", 1)[1]


class _Clock:
    """Stands in for the `asyncio` module inside jobs.py: back-off waits for the test."""

    def __init__(self, driver):
        self._driver = driver

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, _delay):
        fut = asyncio.get_running_loop().create_future()
        self._driver.sleeping = fut
        await fut


class Driver:
    """Runs the model's steps on a real JobQueue over a real (in-memory) SQLite store."""

    def __init__(self, cfg, monkeypatch):
        self.cfg = cfg
        monkeypatch.setattr(jobs_mod, "asyncio", _Clock(self))   # this walk's back-off clock
        self.store = SqliteJobStore(":memory:")
        self.ids: list[str] = []                  # model job number -> real job id
        self.capturing = None                     # the capture the worker is inside
        self.sleeping = None                      # the back-off the worker is inside
        self.q = self._queue()

    def _queue(self):
        return JobQueue(self._run, store=self.store, max_retries=self.cfg.max_retries,
                        max_queued=self.cfg.max_queued, backoff_base_s=0)

    async def _run(self, urls, guild_id, on_stage):
        fut = asyncio.get_running_loop().create_future()
        self.capturing = fut
        return await fut

    @staticmethod
    async def settle():
        for _ in range(12):
            await asyncio.sleep(0)

    async def do(self, label: str) -> None:
        if label.startswith("paste "):
            links = label.split()[1].split("+")
            try:
                job = self.q.submit([_real(u) for u in links], GUILD)
            except QueueFull:
                assert "queue full" in label, label
                return
            if job.id not in self.ids:
                assert "new job" in label, label
                self.ids.append(job.id)
            else:
                assert "reused" in label, label
        elif label.startswith("worker "):
            await self.settle()
        elif " attempt: " in label:
            fut, self.capturing = self.capturing, None
            outcome = label.split(" attempt: ", 1)[1]
            if outcome == "network error":
                fut.set_exception(ConnectionError("connection reset"))
            elif outcome == "bad post":
                fut.set_exception(ValueError("not a place"))
            else:
                later = outcome.split(": ", 1)[1].split(",") if outcome.startswith("timed out") else []
                fut.set_result({"added": 1, "rejected": 0, "unreadable": len(later),
                                "events": [], "log": [],
                                "retryable_urls": [_real(u) for u in later]})
            await self.settle()
        elif "back-off ends" in label:
            fut, self.sleeping = self.sleeping, None
            fut.set_result(None)
            await self.settle()
        elif label.startswith("service stops"):
            self.q.shutdown()
            await self.settle()                   # the worker sees the cancellation
            self._restart()
        elif label.startswith("service killed"):
            # A killed process writes nothing more: cut its worker off from the
            # store before stopping it, so its `finally` lands nowhere.
            dead = self.q
            dead.store = jobs_mod.MemoryJobStore()
            dead.shutdown()
            await self.settle()
            self._restart()
        elif label.startswith("an hour passes"):
            self.q.sweep(now=time.time() + 10 ** 9)
        elif label.startswith("server asks"):
            if "refused" in label:
                with pytest.raises(RuntimeError):
                    self.q.forget_guild(GUILD)
            else:
                self.q.forget_guild(GUILD)
        else:                                     # pragma: no cover
            raise AssertionError(f"unknown step {label!r}")

    def _restart(self):
        self.capturing = self.sleeping = None
        self.q = self._queue()
        self.q.recover()
        self.q.start()

    def _job(self, job):
        if job is None:
            return None
        return jm.Job(tuple(_link(u) for u in job.urls), job.state, job.attempts,
                      job.recoveries, job.finished_at is not None)

    def project(self):
        """What the model tracks, read off the real objects."""
        mem = tuple(self._job(self.q._jobs.get(rid)) for rid in self.ids)
        store = tuple(self._job(self.store.load(rid)) for rid in self.ids)
        rq = list(self.q._queue._queue) if self.q._queue is not None else []
        queue = tuple(self.ids.index(rid) for rid in rq)
        phase = "run" if self.capturing is not None else "sleep" if self.sleeping is not None else None
        return mem, store, queue, phase


def _pad(t: tuple, n: int) -> tuple:
    return tuple(t) + (None,) * (n - len(t))


def _model_view(s, n):
    return (_pad(s.mem, n), _pad(s.store, n), s.queue,
            s.worker.phase if s.worker is not None else None)


KINDS = ("new job", "reused", "queue full", "worker picks", "attempt: ok", "network error",
         "bad post", "timed out", "back-off ends", "service stops", "service killed",
         "an hour passes", "server asks to delete its data -> refused",
         "server asks to delete its data")


async def _replay(cfg, walk_seed: int, length: int, monkeypatch, seen: set) -> int:
    rng = random.Random(walk_seed)
    drv, s, done = Driver(cfg, monkeypatch), jm.initial(), 0
    for _ in range(length):
        options = list(jm.steps(cfg, s))
        if not options:
            break
        label, s, _bad = rng.choice(options)
        await drv.do(label)
        seen.update(k for k in KINDS if k in label)
        done += 1
        real = drv.project()
        model = _model_view(s, len(drv.ids))
        assert real == model, f"walk {walk_seed}, step {done} ({label}):\n real  {real}\n model {model}"
    return done


@pytest.mark.asyncio
async def test_random_walks_through_the_model_match_the_real_queue(monkeypatch):
    steps, seen = 0, set()
    for seed in range(500):
        steps += await _replay(CI, seed, 40, monkeypatch, seen)
    assert steps > 4000
    assert seen == set(KINDS), f"never exercised: {set(KINDS) - seen}"

# ── regression: the bug the model found ─────────────────────────────────────


@pytest.mark.asyncio
async def test_a_stop_mid_capture_does_not_stamp_the_job_finished(tmp_path):
    store = SqliteJobStore(tmp_path / "jobs.db")
    gate = asyncio.Event()

    async def slow(urls, guild_id, on_stage):
        await gate.wait()
        return {"added": 1}

    q = JobQueue(slow, store=store)
    job = q.submit(["https://x.test/a"], "g")
    await Driver.settle()
    q.shutdown()
    await Driver.settle()
    row = store.load(job.id)
    assert row.state == "running" and row.finished_at is None


def test_recover_clears_a_stale_finish_stamp(tmp_path):
    store = SqliteJobStore(tmp_path / "jobs.db")
    q1 = JobQueue(lambda *a: None, store=store)
    job = jobs_mod.Job(id="j1", guild_id="g", urls=["https://x.test/a"], state="running",
                       attempts=1, finished_at=time.time() - 7200)   # as a pre-fix stop left it
    store.save(job)
    q1.recover()
    assert q1.get("j1").state == "queued" and q1.get("j1").finished_at is None


def test_sweep_never_drops_a_job_that_has_not_finished():
    q = JobQueue(lambda *a: None)
    job = jobs_mod.Job(id="j1", guild_id="g", urls=["https://x.test/a"], state="queued",
                       finished_at=time.time() - 7200)
    q._jobs[job.id] = job
    assert q.sweep(now=time.time() + 10 ** 9) == 0
    assert q.get("j1") is job


def _report(cfg, res) -> str:
    import io
    buf = io.StringIO()
    jm.report(cfg, res, out=buf)
    return buf.getvalue()
