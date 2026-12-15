"""Plant bugs in the real job queue and check that the tests notice each one.

A test suite earns trust by failing when the code is wrong. This edits
`src/ingestion/serving/jobs.py` one planted bug at a time, runs the queue's
tests, and puts the file back. Every bug should be "caught" (some test fails);
a "MISSED" bug is a hole in the tests, worth a new test.

It refuses to start unless jobs.py matches git (so restoring it can't lose
work), checks the tests pass on the untouched file first, and restores the file
in a `finally`, then verifies it byte for byte.

    python scripts/plant_bugs.py            # every bug
    python scripts/plant_bugs.py no_dedup   # just these

Not part of the offline suite (one pytest run per bug, about 15 s each).
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "src" / "ingestion" / "serving" / "jobs.py"
TESTS = ["test_jobs.py", "test_jobs_model.py",
         # the model-only tests never import jobs.py; skip them to save time
         "-k", "not every_promise and not planted_bug and not attempt_bound and not shortest_trace"]

# name -> (what the bug does, [(exact text, replacement), ...]). Each text must occur once.
BUGS = {
    "no_dedup": ("a double paste starts a second capture of the same link", [
        ("existing = self.find_active(guild_id, urls)", "existing = None"),
        ("fresh = [u for u in urls if capture_key(guild_id, u) not in in_flight]",
         "fresh = list(urls)"),
    ]),
    "retry_permanent": ("a bad post is retried like a network error", [
        ("final = not is_transient_error(exc) or retry >= self.max_retries",
         "final = retry >= self.max_retries"),
    ]),
    "retry_off_by_one": ("one retry too many after a network error", [
        ("final = not is_transient_error(exc) or retry >= self.max_retries",
         "final = not is_transient_error(exc) or retry > self.max_retries"),
    ]),
    "timeout_retry_off_by_one": ("one retry too many after links time out", [
        ("                if retry >= self.max_retries:\n                    if self.max_retries == 0:",
         "                if retry > self.max_retries:\n                    if self.max_retries == 0:"),
    ]),
    "recover_forever": ("recover() requeues a job however often it was recovered", [
        ("if job.recoveries >= max_recoveries:", "if False:"),
    ]),
    "lose_queue_on_restart": ("recovered jobs are marked queued but never run", [
        ("self._pending_recovered.append(job.id)", "pass"),
    ]),
    "forget_while_active": ("deleting a server's data does not wait for its running capture", [
        ("if self.active_for(gid):\n            raise RuntimeError",
         "if False:\n            raise RuntimeError"),
    ]),
    "skip_save_on_attempt": ("an attempt starts without saving, so a restart undercounts it", [
        ('job.touch("fetching")\n            self._save(job)', 'job.touch("fetching")'),
    ]),
    "stamp_finished_on_stop": ("a stop mid-capture stamps the job finished (the 2026-12-15 bug)", [
        ("                stopped = True\n", ""),
    ]),
    "recover_keeps_stamp": ("recover() keeps an old finish stamp on a requeued job", [
        ("            job.finished_at = None        # a row from before 2026-12-15 may carry a stop's stamp\n", ""),
    ]),
    "sweep_trusts_stamp": ("sweep() drops anything with a finish stamp, finished or not", [
        ('            if j.state in ("done", "failed")\n            and j.finished_at is not None',
         "            if j.finished_at is not None"),
    ]),
    "queue_bound_off_by_one": ("one more waiting job than max_queued", [
        ("if waiting >= self.max_queued:", "if waiting > self.max_queued:"),
    ]),
    "backoff_doubles_early": ("the first retry waits 2·base instead of base", [
        ("self.backoff_base_s * (2 ** max(0, retry - 1))", "self.backoff_base_s * (2 ** retry)"),
    ]),
    "worker_dies_on_error": ("one failed capture stops the worker", [
        ("            except Exception as exc:          # one bad job never stops the worker\n"
         "                log.exception",
         "            except ValueError as exc:\n                log.exception"),
    ]),
}


def _run_tests() -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider",
         "--show-capture=no", *TESTS],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    lines = [l for l in proc.stdout.splitlines() if l.startswith("FAILED") or " passed" in l
             or " failed" in l]
    return proc.returncode == 0, (lines[0] if lines else proc.stdout[-300:]).strip()


def main(argv: list[str]) -> int:
    names = argv or list(BUGS)
    unknown = [n for n in names if n not in BUGS]
    if unknown:
        print(f"unknown bug(s): {', '.join(unknown)}; known: {', '.join(BUGS)}")
        return 2
    dirty = subprocess.run(["git", "diff", "--quiet", "--", str(TARGET)], cwd=ROOT).returncode
    if dirty:
        print(f"{TARGET.relative_to(ROOT)} has uncommitted changes; commit or stash them first")
        return 2
    original = TARGET.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8")

    ok, summary = _run_tests()
    if not ok:
        print(f"the tests fail before any bug is planted: {summary}")
        return 2
    print(f"untouched code: {summary}\n")

    missed = []
    try:
        for name in names:
            what, edits = BUGS[name]
            mutated = text
            for old, new in edits:
                n = mutated.count(old)
                if n != 1:
                    raise SystemExit(f"{name}: expected the text once, found it {n} times: {old!r}")
                mutated = mutated.replace(old, new)
            TARGET.write_bytes(mutated.encode("utf-8"))
            t0 = time.monotonic()
            passed, summary = _run_tests()
            TARGET.write_bytes(original)
            verdict = "MISSED" if passed else "caught"
            if passed:
                missed.append(name)
            print(f"{verdict:6}  {name:26} {what}")
            print(f"        {summary}  ({time.monotonic() - t0:.0f} s)")
    finally:
        TARGET.write_bytes(original)
        assert hashlib.sha256(TARGET.read_bytes()).hexdigest() == digest, "restore failed"

    print(f"\n{len(names) - len(missed)}/{len(names)} planted bugs caught")
    if missed:
        print("missed (the tests have a hole here): " + ", ".join(missed))
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
