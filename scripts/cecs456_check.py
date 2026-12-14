"""CECS 456: check that a fresh clone has everything docs/CECS456_PROJECT.md needs.

Prints each file or folder, whether it is there, and for anything missing exactly where it
goes and where to get it. Exit code 0 when the demo and the dev evaluation can run (the
retraining files are reported but optional).

    python scripts/cecs456_check.py
"""
from __future__ import annotations

import importlib.util
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GUIDE = REPO / "docs" / "CECS456_PROJECT.md"
MODEL = "data/models/reranker_v5_tune_e5_frac1.0"


@dataclass(frozen=True)
class Need:
    path: str
    use: str           # "run" = demo + dev evaluation; "retrain" = retraining M2 / baselines
    source: str        # "git", "model" (model.zip, public) or "data" (data.zip, on request)
    what: str


NEEDS = [
    Need("fixtures/labels.jsonl", "run", "git", "gold labels"),
    Need("fixtures/splits.json", "run", "git", "frozen train/dev/test split"),
    Need(f"{MODEL}/config.json", "run", "model", "trained M2"),
    Need(f"{MODEL}/model.safetensors", "run", "model", "trained M2 weights (~470 MB)"),
    Need(f"{MODEL}/tokenizer.json", "run", "model", "M2 tokenizer"),
    Need(f"{MODEL}/tokenizer_config.json", "run", "model", "M2 tokenizer settings"),
    Need("data/experiments/pilot_av.jsonl", "retrain", "data", "speech / on-screen text"),
    Need("data/experiments/av_run.jsonl", "retrain", "data", "speech / on-screen text"),
    Need("data/experiments/dev_av.jsonl", "retrain", "data", "speech / on-screen text (dev)"),
    Need("data/experiments/accounts.jsonl", "retrain", "data", "poster account types"),
    Need("data/experiments/review_decisions", "retrain", "data", "reviewed burner labels"),
    Need("data/dm_firstpass.json", "retrain", "data", "silver burner labels"),
    Need("fixtures/labels.inbox.jsonl", "retrain", "data", "burner reels the silver labels refer to"),
    Need("data/places/index.parquet", "retrain", "data", "places lookup (candidate check)"),
]
PACKAGES = {"torch": "run", "transformers": "run", "pandas": "retrain", "pyarrow": "retrain", "scipy": "retrain",
            "sklearn": "retrain", "rapidfuzz": "retrain", "ftfy": "retrain", "wordninja": "retrain",
            "gender_guesser": "retrain"}


def download_link(guide: Path = GUIDE) -> str:
    """The model.zip link written in the guide, or a note that it is still a placeholder."""
    text = guide.read_text(encoding="utf-8") if guide.exists() else ""
    m = re.search(r"\*\*Download:\*\*\s*`?([^`\s]+)`?", text)
    link = m.group(1).rstrip(".,;)") if m else ""
    return link if link.startswith("http") else "the model.zip link in docs/CECS456_PROJECT.md, section 2"


def missing(repo: Path = REPO, needs: list[Need] = NEEDS) -> list[Need]:
    """Every listed file or folder that isn't there (an empty folder counts as missing)."""
    out = []
    for n in needs:
        p = repo / n.path
        if not p.exists() or (p.is_dir() and not any(p.iterdir())):
            out.append(n)
    return out


def missing_packages(packages: dict[str, str] = PACKAGES) -> dict[str, str]:
    return {name: use for name, use in packages.items() if importlib.util.find_spec(name) is None}


def main() -> int:
    gone = {n.path for n in missing()}
    pkgs = missing_packages()
    link = download_link()
    for use, title in (("run", "Demo and dev evaluation"), ("retrain", "Retraining (optional)")):
        print(f"\n{title}:")
        for n in (n for n in NEEDS if n.use == use):
            print(f"  [{'MISSING' if n.path in gone else 'ok':>7}] {n.path}  ({n.what})")
        for name, u in PACKAGES.items():
            if u == use:
                print(f"  [{'MISSING' if name in pkgs else 'ok':>7}] python package {name}")

    run_gone = [n for n in NEEDS if n.path in gone and n.use == "run"]
    any_gone = [n for n in NEEDS if n.path in gone]
    if any(n.source == "model" for n in any_gone):
        print(f"\nMissing model: download model.zip from {link}\nand unzip it at the repo root.")
    if any(n.source == "data" for n in any_gone):
        print("\nMissing retraining inputs (optional): data.zip holds scraped post text and profile details,\n"
              "so it isn't public. Ask Nicholas for it, then unzip it at the repo root.")
    if any(n.source == "git" for n in any_gone):
        print("\nMissing tracked files: run `git checkout -- fixtures` or re-clone the repo.")
    if pkgs:
        print("\nMissing packages: pip install -r requirements-cecs456.txt")
    ready = not run_gone and not {k for k, u in pkgs.items() if u == "run"}
    print("\nReady: demo and dev evaluation can run." if ready
          else "\nNot ready: fix the MISSING lines under 'Demo and dev evaluation' first.")
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
