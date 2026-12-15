"""scripts/cecs456_check.py: finds missing files and reads the model.zip link from the guide."""
import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("cecs456_check", Path(__file__).parent / "scripts" / "cecs456_check.py")
check = importlib.util.module_from_spec(_spec)
sys.modules["cecs456_check"] = check  # @dataclass looks its module up here
_spec.loader.exec_module(check)


def test_missing_reports_absent_files_and_empty_folders(tmp_path):
    (tmp_path / "fixtures").mkdir()
    (tmp_path / "fixtures" / "labels.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "data" / "experiments" / "review_decisions").mkdir(parents=True)  # empty
    needs = [check.Need("fixtures/labels.jsonl", "run", "git", ""),
             check.Need("fixtures/splits.json", "run", "git", ""),
             check.Need("data/experiments/review_decisions", "retrain", "data", "")]
    assert [n.path for n in check.missing(tmp_path, needs)] == ["fixtures/splits.json",
                                                                 "data/experiments/review_decisions"]


def test_download_link_placeholder_and_real(tmp_path):
    guide = tmp_path / "g.md"
    guide.write_text("**Download:** `<LINK TO model.zip>`. Unzip it", encoding="utf-8")
    assert "docs/CECS456_PROJECT.md" in check.download_link(guide)
    guide.write_text("**Download:** https://drive.google.com/file/d/abc/view. Unzip it", encoding="utf-8")
    assert check.download_link(guide) == "https://drive.google.com/file/d/abc/view"


def test_every_need_is_under_data_or_fixtures():
    assert all(n.path.startswith(("data/", "fixtures/")) for n in check.NEEDS)


def test_the_public_download_is_only_the_model():
    """data.zip holds people's profile details: only the model may come from the public link."""
    public = [n.path for n in check.NEEDS if n.source == "model"]
    assert public and all(p.startswith(check.MODEL + "/") for p in public)
    assert all(n.source in ("git", "model") for n in check.NEEDS if n.use == "run")
