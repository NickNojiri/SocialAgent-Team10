"""Re-run the gatekept reels with their comments (Track A #15).

    python scripts/recover_gatekept.py                          # comments stored in the corpus
    python scripts/recover_gatekept.py --comments caps.jsonl    # comments captured since

"Gatekept" = the 16 rows marked `needs_recapture` in fixtures/labels.jsonl, plus every
real place (`in_catalog: true`) whose labeled venue is blank — the reels whose name
lives only in the comments. For each, the parser runs twice: post text alone, then post
text plus its top comments (`normalizer.comment_venue`). It prints how many now get a
venue and, where the label has one, whether it's the same place.

Test-split rows are skipped before any label is read; only how many of them are flagged
needs_recapture is printed.

`--comments` is a JSONL file of {"url": ..., "comments": [{"author": ..., "text": ...}]},
e.g. written by a teammate who captured those reels with comments on. Nothing is written
to the corpus. Prints counts and shortcodes only, never comment or caption text
(docs/DATA_PLAN.md).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.ingestion import eval as ev  # noqa: E402
from src.ingestion.pipeline.normalizer import normalize  # noqa: E402


def gatekept(rows: list[dict]) -> tuple[list[dict], int]:
    """(train/dev gatekept rows, test rows flagged needs_recapture). A test row's labels
    are never read — only its capture flag is counted."""
    held_out = sum(1 for r in rows if ev.split_of(r) == "test" and r.get("needs_recapture"))
    keep = [r for r in rows if ev.split_of(r) != "test" and (
        r.get("needs_recapture")
        or ((r.get("gold") or {}).get("in_catalog") is True and not (r.get("gold") or {}).get("venue")))]
    return keep, held_out


def load_comments(path: Path | None) -> dict[str, list[dict]]:
    if path is None:
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").split("\n"):
        if line.strip():
            item = json.loads(line)
            out[ev._code(item["url"])] = list(item.get("comments") or [])
    return out


def rerun(rows: list[dict], captured: dict[str, list[dict]]) -> dict:
    tally = {"rows": len(rows), "with_comments": 0, "recovered": 0,
             "same_place": 0, "wrong_place": 0, "unscored": 0, "codes": []}
    for row in rows:
        code = ev._code(row["url"])
        inp = dict(row.get("input") or {})
        if code in captured:
            inp["comments"] = captured[code]
        if not inp.get("comments"):
            continue
        tally["with_comments"] += 1
        before = normalize(ev.raw_from_input(row["url"], {**inp, "comments": []}))
        after = normalize(ev.raw_from_input(row["url"], inp))
        if before.get("venue_name") or after.get("venue_slot") != "comments":
            continue
        tally["recovered"] += 1
        gold = (row.get("gold") or {}).get("venue")
        if not gold:
            tally["unscored"] += 1
            verdict = "unscored"
        elif ev.venue_same_place(after["venue_name"], gold):
            tally["same_place"] += 1
            verdict = "same place"
        else:
            tally["wrong_place"] += 1
            verdict = "WRONG"
        tally["codes"].append((code, verdict))
    return tally


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-run gatekept reels with their comments (Track A #15).")
    ap.add_argument("--comments", type=Path, help="JSONL of {url, comments} captured since")
    args = ap.parse_args(argv)
    ev.use_aliases("fit")
    rows, held_out = gatekept(ev.load_labels())
    t = rerun(rows, load_comments(args.comments))
    print(f"GATEKEPT REELS — {t['rows']} train/dev rows "
          f"(+{held_out} needs_recapture rows in the test split, not read)")
    print(f"  with comments to read : {t['with_comments']}")
    print(f"  recovered a venue     : {t['recovered']}  "
          f"(same place {t['same_place']}, wrong {t['wrong_place']}, no label to check {t['unscored']})")
    for code, verdict in t["codes"]:
        print(f"    {code}  {verdict}")
    if not t["with_comments"]:
        print("  No comments stored for these rows yet. Capture them (see docs/tracks/TRACK-A-CAPTURE.md #15)"
              " and pass --comments.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
