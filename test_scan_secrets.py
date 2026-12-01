"""Track D #31: the secret scanner catches a deliberately committed fake secret.

Every fake secret is assembled at run time, so this file never holds one itself and the
scanner's own run over the repo stays clean.
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
import scan_secrets  # noqa: E402

FAKE = {
    "discord bot token": "M" + "A" * 25 + "." + "b" * 6 + "." + "c" * 30,
    "discord webhook": "https://discord.com/api/web" + "hooks/123456789/" + "x" * 40,
    "private key": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "github token": "gh" + "p_" + "a" * 36,
    "aws access key": "AK" + "IA" + "B" * 16,
    "anthropic key": "sk-" + "ant-" + "k" * 30,
    "spotbot secret setting": "SPOTBOT_SIGNING_KEY" + "=" + "0f" * 32,
}


@pytest.mark.parametrize("rule,secret", FAKE.items())
def test_each_secret_shape_is_caught_and_never_printed(rule, secret):
    [(path, line, found, shown)] = scan_secrets.scan_text("leak.py", f"x = 1\nvalue = '{secret}'\n"
                                                          if rule != "spotbot secret setting"
                                                          else f"x = 1\n{secret}\n")
    assert (path, line, found) == ("leak.py", 2, rule)
    assert secret not in shown and len(shown) < 20


def test_placeholders_examples_and_allowed_lines_pass():
    text = "\n".join([
        "DISCORD_TOKEN=" + "your-discord-bot-token-here",
        "SPOTBOT_SIGNING_KEY=",
        "SECURITY_ALERT_WEBHOOK=" + "<a discord webhook url>",
        "token = '" + FAKE["github token"] + "'  # scan-secrets: allow",
        "monkeypatch.setenv(ENV_VAR, '0' * 64)",
    ])
    assert scan_secrets.scan_text("README.md", text) == []


@pytest.mark.parametrize("path,bad", [
    (".env", True), ("app/.env", True), (".env.local", True), (".env.example", False),
    ("data/ig_session.json", True), ("data/x.jsonl", True), ("docs/data.md", False),
    ("ig_session.json", True), ("src/ingestion/serving/admin.py", False),
])
def test_files_that_must_never_be_tracked(path, bad):
    assert (scan_secrets.forbidden(path) is not None) is bad


def test_a_staged_fake_secret_is_refused_before_commit(tmp_path):
    """The 'done when': a deliberate test commit containing a fake secret is caught."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True)

    git("init", "-q")
    (tmp_path / "ok.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "leak.py").write_text(f"KEY = '{FAKE['aws access key']}'\n", encoding="utf-8")
    git("add", "ok.py", "leak.py")

    original = scan_secrets.ROOT
    scan_secrets.ROOT = tmp_path
    try:
        assert scan_secrets.main(["--staged"]) == 1
        git("rm", "-q", "--cached", "leak.py")
        assert scan_secrets.main(["--staged"]) == 0
    finally:
        scan_secrets.ROOT = original


def test_the_repo_itself_is_clean():
    """What CI runs: every tracked file. A new secret anywhere fails the build."""
    assert scan_secrets.main([]) == 0
