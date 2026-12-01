"""Calibrate the place-or-not gate on labeled data (Track B #6). Precision first.

    python scripts/calibrate_place_gate.py                 # train (where tuning happens)
    python scripts/calibrate_place_gate.py --split dev     # compare, don't tune

Three reports, all from gold `in_catalog` labels:

1. Each not-a-place rule (normalizer.vague_reason): promos it catches, real places it
   drops — and the shortcode of every real place dropped, so each one has a name.
2. A confidence cutoff sweep: "also reject when venue confidence < t and there is no
   place or time signal". For each t, the extra promos caught and real places lost.
   The calibrated cutoff is the highest t that loses no real place on this split.
3. Grounding: final venue names that appear nowhere in the post's text, by slot, and
   how many of them the labels say are right.

Prints counts and reel shortcodes only, never captions. Refuses --split test
(docs/DATA_PLAN.md: tune on train, compare on dev, read test once with eval --final).
"""

from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.ingestion import eval as ev  # noqa: E402
from src.ingestion.pipeline.normalizer import normalize, vague_reason, venue_grounded  # noqa: E402

CUTOFFS = (0.0, 0.3, 0.5, 0.55, 0.6, 0.7, 0.8)


def measure(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        gold, verdict = row.get("gold", {}), row.get("verdict", {})
        raw = ev.raw_from_input(row["url"], row.get("input", {}))
        cand = normalize(raw)
        venue, geo = cand.get("venue_name"), cand.get("geo")
        slot = cand.get("venue_slot") or "none"
        reason = vague_reason(raw, venue, geo, cand.get("category"), cand.get("candidate_times"), slot) \
            if cand.get("is_vague") else None
        right = None
        if venue and verdict.get("venue") in ev._SCOREABLE_VERDICTS and gold.get("venue"):
            right = ev.venue_same_place(venue, gold.get("venue"))
        out.append({
            "code": ev._code(row["url"]),
            "in_catalog": gold.get("in_catalog"),
            "rejected": bool(cand.get("is_vague")),
            "reason": reason or ("other_gate" if cand.get("is_vague") else None),
            "venue": bool(venue),
            "conf": float(cand.get("venue_confidence") or 0.0) if venue else 0.0,
            "signals": bool(venue or getattr(geo, "place_names", None) or cand.get("candidate_times")),
            "place_signals": bool(getattr(geo, "place_names", None) or cand.get("candidate_times")),
            "slot": slot,
            "grounded": venue_grounded(venue, raw) if venue else None,
            "right": right,
        })
    return out


def report(m: list[dict], split: str) -> str:
    promos = [r for r in m if r["in_catalog"] is False]
    places = [r for r in m if r["in_catalog"] is True]
    caught = sum(r["rejected"] for r in promos)
    dropped = [r for r in places if r["rejected"]]
    lines = [f"PLACE-OR-NOT GATE — {split} ({len(m)} rows: {len(places)} real places, {len(promos)} not)",
             f"  promos rejected : {ev.format_rate(caught, len(promos))}",
             f"  precision       : {ev.format_rate(caught, caught + len(dropped))}",
             "", "1. By rule              promos caught   real places dropped"]
    rules = collections.Counter(r["reason"] for r in promos if r["rejected"])
    bad = collections.Counter(r["reason"] for r in dropped)
    for rule in sorted(set(rules) | set(bad)):
        lines.append(f"   {rule:<22} {rules[rule]:>6}          {bad[rule]:>6}")
    for r in dropped:
        lines.append(f"   dropped real place: {r['code']}  (rule {r['reason']}, slot {r['slot']})")

    lines += ["", "2. Cutoff sweep: also reject when confidence < t and no place/time signal",
              "   t      extra promos caught   real places lost"]
    best = None
    for t in CUTOFFS:
        def hit(r):
            return not r["rejected"] and r["conf"] < t and not r["place_signals"] and (
                not r["venue"] or r["conf"] < t)
        extra = sum(hit(r) for r in promos)
        lost = sum(hit(r) for r in places)
        lines.append(f"   {t:<6} {extra:>10}            {lost:>6}")
        if lost == 0:
            best = t
    lines.append(f"   calibrated cutoff (highest t losing no real place): {best}")

    lines += ["", "3. Final venue not found in the post's text, by slot (right / wrong / unscored)"]
    ungrounded = [r for r in m if r["grounded"] is False]
    by_slot = collections.defaultdict(lambda: [0, 0, 0])
    for r in ungrounded:
        by_slot[r["slot"]][0 if r["right"] else 1 if r["right"] is False else 2] += 1
    for slot, (ok, wrong, unk) in sorted(by_slot.items()):
        lines.append(f"   {slot:<16} {ok:>3} / {wrong:>3} / {unk:>3}")
    lines.append(f"   total ungrounded: {len(ungrounded)} of {sum(r['venue'] for r in m)} venues")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Calibrate the place-or-not gate (Track B #6).")
    ap.add_argument("--split", choices=["train", "dev"], default="train")
    args = ap.parse_args(argv)
    ev.use_aliases("fit" if args.split == "dev" else "all")
    rows = [r for r in ev.load_labels() if ev.split_of(r) == args.split]
    print(report(measure(rows), args.split))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
