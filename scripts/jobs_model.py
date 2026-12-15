"""A model of the capture job queue, checked in every possible order (ADR-0004/0005).

Tests try the orders someone thought of. This tries all of them: it writes
`serving/jobs.py::JobQueue` down as a small state machine — pastes, the worker
picking a job, each capture attempt's outcome, retry back-off, a graceful stop
or a hard kill followed by `recover()`, the hourly `sweep()`, and
`forget_guild()` — and walks every state those steps can reach (breadth-first,
so any failure comes back as the shortest sequence of steps that causes it).

In every reachable state it checks the queue's promises:

  * a link is never captured twice at once            (submit's docstring)
  * a job runs at most (1 + max_retries) times per pickup, and is recovered
    after a restart at most once, so at most (1+R)(1+M) times in all
  * only network-type errors are retried               (feature #26)
  * what is in memory is also in the store, so a restart loses nothing
  * the cleanup never deletes a capture that has not finished
  * a deleted server's captures never come back        (#21)
  * every queued job is in the worker's queue (no limbo), and from every state
    the queue can still drain — nothing is stuck for good

`BUGS` are mistakes planted on purpose. Each must make the check fail; if one
passes, the check is too weak to trust (`test_jobs_model.py` enforces this).
`test_jobs_model.py` also replays the model's step sequences against the real
JobQueue and compares the two after every step, so the model is the code.

Usage:
    python scripts/jobs_model.py                 # check the queue as written
    python scripts/jobs_model.py --bug no_dedup  # plant a bug, show the trace that catches it
    python scripts/jobs_model.py --all-bugs      # plant each bug in turn
"""

from __future__ import annotations

import argparse
import sys
from collections import deque
from dataclasses import dataclass, field, replace
from typing import NamedTuple, Optional

ACTIVE = ("queued", "running")
TERMINAL = ("done", "failed")

# Planted bugs. Each names a line of reasoning in jobs.py that the checks lean on.
BUGS = {
    "no_dedup": "submit() starts a new capture even when the link is already in flight",
    "retry_permanent": "every error is retried, not only network-type ones",
    "retry_off_by_one": "the retry limit is checked with > instead of >=",
    "recover_forever": "recover() requeues a job however many times it was recovered",
    "lose_queue_on_restart": "recover() marks jobs queued but never hands them to a worker",
    "forget_while_active": "forget_guild() deletes a server's jobs while one is still running",
    "skip_save_on_attempt": "an attempt starts without saving the job, so a restart undercounts its runs",
    "stale_finished": "a stop mid-capture stamps the job finished; recover() and sweep() trust "
                      "the stamp (how jobs.py behaved before 2026-12-15)",
}


class Job(NamedTuple):
    urls: tuple
    state: str = "queued"
    attempts: int = 0
    recoveries: int = 0
    finished: bool = False          # finished_at is set


class Worker(NamedTuple):
    jid: int
    phase: str                      # "run": inside the capture; "sleep": backing off
    retry: int                      # _run_with_retries' local counter
    urls: tuple                     # links this attempt captures (a retry narrows them)
    merged: bool                    # an earlier attempt already returned a result
    job: Job                        # the live object (it can outlive its place in memory)


class State(NamedTuple):
    mem: tuple                      # JobQueue._jobs, by job number (None = not there)
    store: tuple                    # the SQLite rows, by job number
    queue: tuple                    # the asyncio queue of job numbers
    worker: Optional[Worker]
    pastes: int
    restarts: int
    forgotten: frozenset


@dataclass(frozen=True)
class Config:
    links: tuple = ("a", "b")
    pastes: tuple = (("a",), ("b",), ("a", "b"))
    max_pastes: int = 3
    max_retries: int = 2            # INGEST_MAX_RETRIES default
    max_recoveries: int = 1         # recover(max_recoveries=1)
    max_queued: int = 2
    max_restarts: int = 2
    bugs: frozenset = field(default_factory=frozenset)

    @property
    def attempt_bound(self) -> int:
        return (1 + self.max_retries) * (1 + self.max_recoveries)


class Violation(NamedTuple):
    rule: str
    detail: str


# ── the transitions ─────────────────────────────────────────────────────────


def _set(t: tuple, i: int, v) -> tuple:
    t = t + (None,) * (i + 1 - len(t))
    return t[:i] + (v,) + t[i + 1:]


def _put(s: State, jid: int, job: Optional[Job], *, mem=True, store=True) -> State:
    """Write the live job object: to memory if it is still there, and to the store."""
    m, st = s.mem, s.store
    if mem and jid < len(m) and m[jid] is not None:
        m = _set(m, jid, job)
    if store:
        st = _set(st, jid, job)
    return s._replace(mem=m, store=st)


def _active(s: State):
    return [(j, job) for j, job in enumerate(s.mem) if job is not None and job.state in ACTIVE]


def _pick(cfg: Config, s: State) -> State:
    """The worker's `await queue.get()` loop: skips ids swept meanwhile, takes the next job."""
    q = s.queue
    while q:
        jid, q = q[0], q[1:]
        job = s.mem[jid] if jid < len(s.mem) else None
        if job is None:
            continue                                    # swept while waiting
        job = job._replace(state="running", attempts=job.attempts + 1)
        s = _put(s._replace(queue=q), jid, job, store="skip_save_on_attempt" not in cfg.bugs)
        return s._replace(worker=Worker(jid, "run", 0, job.urls, False, job))
    return s._replace(queue=q, worker=None)


def _finish(cfg: Config, s: State, state: str) -> State:
    w = s.worker
    job = w.job._replace(state=state, finished=True)
    s = _put(s, w.jid, job)
    return _pick(cfg, s._replace(worker=None))         # queue.get() returns at once if not empty


def _backoff(cfg: Config, s: State, w: Worker) -> State:
    w = w._replace(phase="sleep", retry=w.retry + 1)
    return _put(s._replace(worker=w), w.jid, w.job)


def _outcomes(w: Worker):
    yield "ok", ()
    yield "network error", "transient"
    yield "bad post", "permanent"
    n = len(w.urls)
    for mask in range(1, 2 ** n):                       # some links timed out while loading
        yield "timed out: " + ",".join(u for i, u in enumerate(w.urls) if mask >> i & 1), \
            tuple(u for i, u in enumerate(w.urls) if mask >> i & 1)


def _attempt_result(cfg: Config, s: State, outcome) -> State:
    """_run_with_retries after one attempt returned or raised."""
    w = s.worker
    limit_hit = (w.retry > cfg.max_retries) if "retry_off_by_one" in cfg.bugs \
        else (w.retry >= cfg.max_retries)
    if outcome in ("transient", "permanent"):
        transient = outcome == "transient" or "retry_permanent" in cfg.bugs
        if not transient or limit_hit:
            return _finish(cfg, s, "done" if w.merged else "failed")
        return _backoff(cfg, s, w)
    again = tuple(u for u in outcome if u in w.urls)
    if not again or limit_hit:
        return _finish(cfg, s, "done")
    return _backoff(cfg, s, w._replace(merged=True, urls=again))


def _restart(cfg: Config, s: State, graceful: bool) -> State:
    """Stop (graceful: the worker's `finally` runs) or kill, then the next process's recover()."""
    if graceful and s.worker is not None and "stale_finished" in cfg.bugs:
        w = s.worker                                    # finally: stamped finished, saved running
        s = _put(s, w.jid, w.job._replace(finished=True), mem=False)
    s = s._replace(mem=(), queue=(), worker=None, restarts=s.restarts + 1)
    queue = []
    for jid, job in enumerate(s.store):                 # store.unfinished(), oldest first
        if job is None or job.state not in ACTIVE:
            continue
        if job.recoveries >= cfg.max_recoveries and "recover_forever" not in cfg.bugs:
            s = _put(s, jid, job._replace(state="failed", finished=True))
            continue
        job = job._replace(state="queued", recoveries=job.recoveries + 1)
        if "stale_finished" not in cfg.bugs:
            job = job._replace(finished=False)
        s = s._replace(mem=_set(s.mem, jid, job))
        s = _put(s, jid, job)
        queue.append(jid)
    if "lose_queue_on_restart" in cfg.bugs:
        queue = []
    return s._replace(queue=tuple(queue))


def _paste(cfg: Config, s: State, urls: tuple) -> tuple[State, str]:
    s = s._replace(pastes=s.pastes + 1)
    active = _active(s)
    if "no_dedup" not in cfg.bugs:
        for _jid, job in active:
            if set(urls) <= set(job.urls):
                return s, "reused a capture in flight"
        in_flight = {u for _j, job in active for u in job.urls}
        fresh = tuple(u for u in urls if u not in in_flight)
        if not fresh:                                   # pragma: no cover - covered above
            return s, "reused a capture in flight"
        urls = fresh
    if sum(1 for _j, job in active if job.state == "queued") >= cfg.max_queued:
        return s, "queue full (429)"
    jid = max(len(s.mem), len(s.store))
    job = Job(urls)
    s = s._replace(mem=_set(s.mem, jid, job), store=_set(s.store, jid, job), queue=s.queue + (jid,))
    return s, f"new job {jid}"


def _sweep(cfg: Config, s: State) -> tuple[State, list[int]]:
    """sweep() once every finished job is past the TTL."""
    gone = []
    for jid, job in enumerate(s.mem):
        if job is None or not job.finished:
            continue
        if "stale_finished" not in cfg.bugs and job.state not in TERMINAL:
            continue
        gone.append(jid)
        s = s._replace(mem=_set(s.mem, jid, None), store=_set(s.store, jid, None))
    return s, gone


def _forget(cfg: Config, s: State) -> Optional[State]:
    if _active(s) and "forget_while_active" not in cfg.bugs:
        return None                                     # refused: a capture is in progress
    ids = {j for j, job in enumerate(s.mem) if job is not None} | \
          {j for j, job in enumerate(s.store) if job is not None}
    return s._replace(mem=tuple(None for _ in s.mem), store=tuple(None for _ in s.store),
                      forgotten=s.forgotten | frozenset(ids))


def steps(cfg: Config, s: State):
    """Every (label, next_state, violations-of-the-step) from state s."""
    if s.pastes < cfg.max_pastes:
        for urls in cfg.pastes:
            nxt, what = _paste(cfg, s, urls)
            yield f"paste {'+'.join(urls)} -> {what}", nxt, []
    w = s.worker
    if w is None and s.queue:
        nxt = _pick(cfg, s)
        yield ("worker picks job %d" % nxt.worker.jid) if nxt.worker else "worker finds nothing", nxt, []
    if w is not None and w.phase == "run":
        for label, outcome in _outcomes(w):
            nxt = _attempt_result(cfg, s, outcome)
            bad = []
            if outcome == "permanent" and nxt.worker is not None and nxt.worker.jid == w.jid \
                    and nxt.worker.phase == "sleep":
                bad.append(Violation("only network errors are retried",
                                     f"job {w.jid} is retrying after a bad post"))
            yield f"job {w.jid} attempt: {label}", nxt, bad
    if w is not None and w.phase == "sleep":
        job = w.job._replace(attempts=w.job.attempts + 1)
        nxt = _put(s, w.jid, job, store="skip_save_on_attempt" not in cfg.bugs) \
            ._replace(worker=w._replace(phase="run", job=job))
        yield f"job {w.jid} back-off ends, tries again", nxt, []
    if s.restarts < cfg.max_restarts:
        yield "service stops (deploy), restarts, recover()", _restart(cfg, s, True), []
        yield "service killed, restarts, recover()", _restart(cfg, s, False), []
    nxt, gone = _sweep(cfg, s)
    if gone:
        bad = [Violation("cleanup never deletes an unfinished capture",
                         f"job {j} was {s.mem[j].state} when swept") for j in gone
               if s.mem[j].state not in TERMINAL]
        yield "an hour passes; sweep() drops finished jobs", nxt, bad
    nxt = _forget(cfg, s)
    if nxt is None:
        yield "server asks to delete its data -> refused, a capture is in progress", s, []
    elif nxt != s:
        yield "server asks to delete its data", nxt, []


# ── the promises ────────────────────────────────────────────────────────────


def check_state(cfg: Config, s: State) -> list[Violation]:
    out = []
    active = _active(s)
    for i, (a, ja) in enumerate(active):
        for b, jb in active[i + 1:]:
            both = set(ja.urls) & set(jb.urls)
            if both:
                out.append(Violation("a link is never captured twice at once",
                                     f"jobs {a} and {b} both capture {','.join(sorted(both))}"))
    for jid, job in enumerate(s.mem):
        if job is None:
            continue
        if job.attempts > cfg.attempt_bound:
            out.append(Violation("attempts stay within (1+R)(1+M)",
                                 f"job {jid} ran {job.attempts} times > {cfg.attempt_bound}"))
        if job.recoveries > cfg.max_recoveries:
            out.append(Violation("a job is recovered at most once",
                                 f"job {jid} recovered {job.recoveries} times"))
        stored = s.store[jid] if jid < len(s.store) else None
        if stored != job:
            out.append(Violation("memory and store agree, so a restart loses nothing",
                                 f"job {jid}: memory {job} vs store {stored}"))
        if job.state == "queued" and jid not in s.queue:
            out.append(Violation("a queued job is in the worker's queue",
                                 f"job {jid} is queued but nothing will run it"))
        if job.state == "running" and (s.worker is None or s.worker.jid != jid):
            out.append(Violation("a running job is the one the worker holds",
                                 f"job {jid} is running but no worker has it"))
    if s.worker is not None and s.worker.retry > cfg.max_retries:
        out.append(Violation("attempts stay within (1+R)(1+M)",
                             f"job {s.worker.jid} is on retry {s.worker.retry} > {cfg.max_retries}"))
    for jid in s.forgotten:
        if (jid < len(s.mem) and s.mem[jid] is not None) or \
                (jid < len(s.store) and s.store[jid] is not None):
            out.append(Violation("a deleted server's captures never come back",
                                 f"job {jid} was deleted and is back"))
    return out


def _quiet(s: State) -> bool:
    return s.worker is None and not any(j is not None and j.state in ACTIVE for j in s.mem) \
        and not any(j is not None and j.state in ACTIVE for j in s.store)


@dataclass
class Result:
    states: int
    edges: int
    violations: list            # [(Violation, trace)]
    stuck: list                 # traces to states that can never drain
    max_attempts: int
    parents: dict

    @property
    def ok(self) -> bool:
        return not self.violations and not self.stuck


def initial() -> State:
    return State((), (), (), None, 0, 0, frozenset())


def trace_to(parents: dict, s: State) -> list[str]:
    out = []
    while parents[s] is not None:
        s, label = parents[s]
        out.append(label)
    return out[::-1]


def check(cfg: Config = Config(), *, first_only: bool = False) -> Result:
    """Walk every reachable state; return what broke, each with its shortest trace."""
    start = initial()
    parents: dict = {start: None}
    succ: dict = {}
    todo = deque([start])
    violations, seen_rules, edges, max_attempts = [], set(), 0, 0
    while todo:
        s = todo.popleft()
        for v in check_state(cfg, s):
            if v.rule not in seen_rules:
                seen_rules.add(v.rule)
                violations.append((v, trace_to(parents, s)))
        if violations and first_only:
            break
        succ[s] = []
        for label, nxt, bad in steps(cfg, s):
            edges += 1
            succ[s].append(nxt)
            for v in bad:
                if v.rule not in seen_rules:
                    seen_rules.add(v.rule)
                    violations.append((v, trace_to(parents, s) + [label]))
            if nxt not in parents:
                parents[nxt] = (s, label)
                todo.append(nxt)
        for job in s.mem:
            if job is not None:
                max_attempts = max(max_attempts, job.attempts)
    stuck = []
    if not (violations and first_only):
        # Liveness: which states can reach a quiet one (nothing queued or running)?
        pred: dict = {}
        for s, nxts in succ.items():
            for n in nxts:
                pred.setdefault(n, []).append(s)
        can = {s for s in succ if _quiet(s)}
        todo = deque(can)
        while todo:
            n = todo.popleft()
            for p in pred.get(n, ()):
                if p not in can:
                    can.add(p)
                    todo.append(p)
        never = [s for s in succ if s not in can]
        if never:
            shortest = min(never, key=lambda s: len(trace_to(parents, s)))
            stuck.append(trace_to(parents, shortest))
    return Result(len(parents), edges, violations, stuck, max_attempts, parents)


def report(cfg: Config, res: Result, out=sys.stdout) -> None:
    planted = ", ".join(sorted(cfg.bugs)) or "none"
    print(f"checked {res.states} states, {res.edges} steps (bugs planted: {planted})", file=out)
    print(f"most attempts by one job: {res.max_attempts} "
          f"(bound (1+R)(1+M) = {cfg.attempt_bound})", file=out)
    for v, trace in res.violations:
        print(f"\nVIOLATED: {v.rule}\n  {v.detail}\n  shortest trace:", file=out)
        for i, step in enumerate(trace, 1):
            print(f"    {i:2}. {step}", file=out)
    for trace in res.stuck:
        print("\nSTUCK: the queue can never drain after:", file=out)
        for i, step in enumerate(trace, 1):
            print(f"    {i:2}. {step}", file=out)
    if res.ok:
        print("all promises hold in every reachable state", file=out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--bug", action="append", choices=sorted(BUGS), default=[])
    ap.add_argument("--all-bugs", action="store_true", help="plant each bug in turn")
    ap.add_argument("--retries", type=int, default=Config.max_retries,
                    help="max_retries (default %(default)s, the service's default)")
    ap.add_argument("--restarts", type=int, default=Config.max_restarts,
                    help="restarts to explore (default %(default)s)")
    args = ap.parse_args(argv)
    sizes = dict(max_retries=args.retries, max_restarts=args.restarts)
    if args.all_bugs:
        caught = 0
        for name, what in BUGS.items():
            res = check(Config(bugs=frozenset([name]), **sizes), first_only=True)
            hit = not res.ok
            caught += hit
            first = (res.violations[0][0].rule if res.violations else "queue can get stuck") if hit else "-"
            print(f"{'caught' if hit else 'MISSED':6}  {name:22} {first}")
        print(f"\n{caught}/{len(BUGS)} planted bugs caught")
        return 0 if caught == len(BUGS) else 1
    cfg = Config(bugs=frozenset(args.bug), **sizes)
    res = check(cfg)
    report(cfg, res)
    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
