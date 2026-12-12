"""CECS 456 demo: the rule parser vs M2 on five fixed dev reels (CPU, under a minute).

For each reel it prints the start of the caption, the rule parser's venue, M2's venue (the
product policy: M2 can replace the rules' pick, and "no venue" keeps it) and the gold venue.
The five reels are fixed so every run shows the same thing: two M2 fixes, two where both are
right, one where M2 is wrong. They come from the dev split, never test.

    python scripts/cecs456_demo.py
    python scripts/cecs456_demo.py --model data/models/reranker_v5_tune_e5_frac1.0
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from time import perf_counter

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.ingestion import eval as ev  # noqa: E402
from src.ingestion.pipeline import normalizer as nz  # noqa: E402

DEFAULT_MODEL = REPO / "data" / "models" / "reranker_v5_tune_e5_frac1.0"
# Reel codes from the dev split (fixtures/splits.json); chosen once, never changed.
DEMO_REELS = ["DbWa7YQhb24", "DdCxW7dP7Mu", "DcvUxlmNE_m", "DZyUpeBP46v", "DadmCxkBEPR"]


def _flat(s: str | None, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", default=str(DEFAULT_MODEL), help="saved M2 folder")
    args = ap.parse_args(argv)
    if not Path(args.model).is_dir():
        print(f"M2 model folder not found: {args.model}\nRun: python scripts/cecs456_check.py")
        return 1

    from src.ingestion.pipeline.place_picker import PlacePicker, torch_scorer

    t0 = perf_counter()
    picker = PlacePicker(torch_scorer(args.model))
    print(f"loaded M2 from {args.model} in {perf_counter() - t0:.1f}s\n")

    rows = {ev._code(r["url"]): r for r in ev.load_labels()}
    rules_right = m2_right = 0
    for i, code in enumerate(DEMO_REELS, 1):
        r = rows.get(code)
        if r is None or ev.split_of(r) != "dev":
            print(f"{i}. {code}: not a dev reel in fixtures/labels.jsonl, skipped")
            continue
        raw = ev.raw_from_input(r["url"], r.get("input") or {})
        rules = nz.normalize(raw).get("venue_name")
        m2 = picker.pick(raw, rules) or rules
        gold = (r.get("gold") or {}).get("venue")
        ok_rules, ok_m2 = bool(ev.venue_same_place(rules, gold)), bool(ev.venue_same_place(m2, gold))
        rules_right += ok_rules
        m2_right += ok_m2
        mark = lambda ok: "right" if ok else "WRONG"  # noqa: E731
        print(f"{i}. {r['url']}")
        print(f"   caption: {_flat((r.get('input') or {}).get('caption'), 110)}")
        print(f"   rules:   {rules or '(none)':<34} {mark(ok_rules)}")
        print(f"   M2:      {m2 or '(none)':<34} {mark(ok_m2)}")
        print(f"   gold:    {gold}\n")
    print(f"rules {rules_right}/{len(DEMO_REELS)}, rules + M2 {m2_right}/{len(DEMO_REELS)} on these five "
          f"({perf_counter() - t0:.1f}s total). Full dev number: "
          "python -m src.ingestion.pipeline.place_picker --model <folder> --split dev")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
