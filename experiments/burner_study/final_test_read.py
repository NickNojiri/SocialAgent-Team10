"""The one logged read of the held-out test split for the CECS 456 report: rules alone vs rules + M2.

Same loop as `python -m src.ingestion.pipeline.place_picker` (which refuses the test split on
purpose), but it first calls eval.read_test, so the read is appended to
docs/results/TEST_LEDGER.md. Read #1 (2026-12-12) gave: rules 89/157 (56.7%), rules + M2 104/157
(66.2%), McNemar p = 0.0015. Don't tune anything on this number.

    python experiments/burner_study/final_test_read.py --model data/models/reranker_v5_tune_e5_frac1.0 --why "reason"
"""
import argparse
import sys
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from src.ingestion import eval as ev  # noqa: E402
from src.ingestion.pipeline import normalizer as nz  # noqa: E402
from src.ingestion.pipeline.place_picker import PlacePicker, torch_scorer  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", required=True, help="saved model folder (data/models/reranker_…)")
    ap.add_argument("--why", required=True, help="why you are reading test; logged in TEST_LEDGER.md")
    args = ap.parse_args()
    ev.read_test(args.why, "final_test_read")
    ev.use_aliases("train")  # held-out: no test row contributes an alias
    picker = PlacePicker(torch_scorer(args.model))
    rows = [r for r in ev.load_labels() if ev.split_of(r) == "test" and (r.get("gold") or {}).get("venue")]
    rules_hits, m2_hits, secs = [], [], []
    for r in rows:
        raw = ev.raw_from_input(r["url"], r.get("input") or {})
        rules = nz.normalize(raw).get("venue_name")
        t0 = perf_counter()
        pick = picker.pick(raw, rules)
        secs.append(perf_counter() - t0)
        gold = r["gold"]["venue"]
        rules_hits.append(bool(ev.venue_same_place(rules, gold)))
        m2_hits.append(bool(ev.venue_same_place(pick or rules, gold)))
    n = len(rows) or 1
    b, c, p = ev.mcnemar_exact(rules_hits, m2_hits)
    secs.sort()
    print(f"test: {len(rows)} reels with a venue label")
    print(f"  rules alone   {sum(rules_hits)}/{len(rows)} ({100 * sum(rules_hits) / n:.1f}%)")
    print(f"  rules + M2    {sum(m2_hits)}/{len(rows)} ({100 * sum(m2_hits) / n:.1f}%)   "
          f"McNemar p={p:.3g} (only rules right {b}, only M2 right {c})")
    if secs:
        print(f"  M2 speed      {secs[len(secs) // 2]:.2f}s median per reel")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
