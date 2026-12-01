"""Refuse a commit that holds a secret (Track D #31, threat model T6).

    python scripts/scan_secrets.py              # every tracked file (what CI runs)
    python scripts/scan_secrets.py --staged     # only what's staged (the pre-commit hook)
    python scripts/scan_secrets.py FILE ...     # just these files

Exits 1 and lists file:line and the rule for each hit. It never prints the secret:
the matched text is shown as its first 4 characters and a length.

Two kinds of check:
- Secret shapes: Discord bot tokens and webhooks, private keys, GitHub / AWS / Google /
  Slack / OpenAI / Anthropic keys, and a real value assigned to one of SpotBot's own
  secret settings (SPOTBOT_SIGNING_KEY=…, DISCORD_TOKEN=…).
- Files that must never be tracked: .env and its copies, anything under data/, the
  Instagram session file.

A line that has to hold a secret-shaped string on purpose (a documented example) can
end with the comment `scan-secrets: allow`. Tests build their fake secrets at run time
instead, so the test files themselves stay clean.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOW = "scan-secrets: allow"

# SpotBot's own secret settings (docs/RUNBOOK.md "Secrets"). A value of 8+ characters
# after "=" is a real secret; .env.example leaves them all empty.
_SETTINGS = ("SPOTBOT_SIGNING_KEY", "SPOTBOT_SIGNING_KEY_PREVIOUS", "DISCORD_TOKEN",
             "IG_APP_SECRET", "IG_ACCESS_TOKEN", "IG_PASSWORD", "IG_WEBHOOK_VERIFY_TOKEN",
             "CHROMA_API_KEY", "SECURITY_ALERT_WEBHOOK", "TEAMDB_[A-Z_]*PASSWORD")

RULES: list[tuple[str, re.Pattern]] = [
    ("discord bot token", re.compile(r"\b[MNO][A-Za-z\d_-]{23,27}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,40}\b")),
    ("discord webhook", re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]{20,}")),
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack token", re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}")),
    ("anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}\b")),
    ("spotbot secret setting", re.compile(
        r"^\s*(?:export\s+)?(?:" + "|".join(_SETTINGS) + r")\s*=\s*['\"]?[^\s'\"#]{8,}")),
]

_FORBIDDEN_PATHS = [
    (re.compile(r"(^|/)\.env$|(^|/)\.env\.(?!example$)[^/]+$"), "a .env file"),
    (re.compile(r"^data/"), "a file under data/"),
    (re.compile(r"(^|/)ig_session\.json$"), "an Instagram session file"),
]

# Big or binary files can't hold a reviewable secret line; skip them.
_SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".bin", ".glb",
                  ".gltf", ".mp4", ".mp3", ".wav", ".woff", ".woff2", ".ttf", ".zip", ".db",
                  ".onnx", ".safetensors", ".pt", ".npz", ".npy"}
_MAX_BYTES = 2_000_000


# Documentation placeholders ("DISCORD_TOKEN=your-token-here") aren't secrets.
_PLACEHOLDER = re.compile(r"your[-_ ]|[-_ ]here\b|<[^>]*>|\bexample\b|changeme|xxxx|\.\.\.|…",
                          re.IGNORECASE)


def _redact(text: str) -> str:
    return f"{text[:4]}… ({len(text)} chars)"


def scan_text(path: str, text: str) -> list[tuple[str, int, str, str]]:
    """(path, line number, rule, redacted match) for every secret-shaped line."""
    hits = []
    for number, line in enumerate(text.split("\n"), 1):
        if ALLOW in line:
            continue
        for rule, pattern in RULES:
            match = pattern.search(line)
            if match and rule == "spotbot secret setting" and _PLACEHOLDER.search(match.group(0)):
                continue
            if match:
                hits.append((path, number, rule, _redact(match.group(0))))
                break
    return hits


def forbidden(path: str) -> str | None:
    posix = path.replace("\\", "/")
    for pattern, what in _FORBIDDEN_PATHS:
        if pattern.search(posix):
            return what
    return None


def _git(*args: str) -> list[str]:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                         encoding="utf-8", check=True).stdout
    return [line for line in out.split("\n") if line]


def scan(paths: list[str], *, staged: bool = False) -> list[tuple[str, int, str, str]]:
    hits = []
    for path in paths:
        what = forbidden(path)
        if what:
            hits.append((path, 0, f"never commit {what}", ""))
            continue
        if Path(path).suffix.lower() in _SKIP_SUFFIXES:
            continue
        if staged:
            try:
                raw = subprocess.run(["git", "show", f":{path}"], cwd=ROOT, capture_output=True,
                                     check=True).stdout
            except subprocess.CalledProcessError:
                continue
        else:
            file = ROOT / path
            if not file.is_file() or file.stat().st_size > _MAX_BYTES:
                continue
            raw = file.read_bytes()
        if len(raw) > _MAX_BYTES or b"\0" in raw[:4096]:
            continue
        hits.extend(scan_text(path, raw.decode("utf-8", errors="replace")))
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Refuse a commit that holds a secret.")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--staged", action="store_true", help="scan the staged version of staged files")
    args = ap.parse_args(argv)

    if args.files:
        paths = args.files
    elif args.staged:
        paths = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")
    else:
        paths = _git("ls-files")
    hits = scan(paths, staged=args.staged and not args.files)

    for path, line, rule, shown in hits:
        where = f"{path}:{line}" if line else path
        print(f"SECRET? {where}  {rule}  {shown}".rstrip())
    print(f"scan_secrets: {len(paths)} file(s), {len(hits)} finding(s)")
    if hits:
        print("Remove it (and rotate it if it was real — docs/INCIDENT_RUNBOOK.md). A deliberate "
              f"example can end its line with '{ALLOW}'.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
