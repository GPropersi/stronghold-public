#!/usr/bin/env python3
"""Stronghold pre-commit rule: refuse a commit that stages a token-shaped value.

Runs the existing staged hygiene scan (`workflow-lint.sh --group hygiene --staged --json`) against the
checkout being committed (the repo root of the current directory, never the checkout this file lives in).
Refuses on a `secrets.no-token-patterns` error finding, and on a scan that could not run (the staged diff
cannot be read, the lint crashed or its output cannot be parsed). Any other hygiene finding only prints.
A finding names the file, line and kind, never the value.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

LINT = Path(__file__).resolve().parent.parent / "workflow-lint.sh"
SECRET_ID = "secrets.no-token-patterns"
CRASH_ID = "lint.internal-error"
KIND_RE = re.compile(r"matches the (\S+) pattern")
TIMEOUT_SEC = 120
FIX_CODE = "Build fixture values at run time from parts (for example a prefix plus a generated tail); never commit a literal."
FIX_DOC = "In a document or other non-code file, remove or redact the value."
BROKEN_SCAN_HINT = ("If the scan itself is broken, run `git commit --no-verify` in your own terminal "
                    "(agents are denied it); see misc/stage-chaining.md, 'Two procedures for your own terminal only'.")


def say(text: str) -> None:
    print(f"pre-commit: {text}", file=sys.stderr)


def run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(args, text=True, capture_output=True, env=env, timeout=TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError):
        return None


def checkout_root() -> str | None:
    result = run(["git", "rev-parse", "--show-toplevel"])
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.strip()


def staged_diff_readable(root: str) -> bool:
    """The staged scan reads a failing `git diff --cached` as an empty diff, so check it here."""
    result = run(["git", "-C", root, "diff", "--cached", "--name-only"])
    return result is not None and result.returncode == 0


def lint_findings(root: str) -> list[dict] | None:
    """The hygiene findings for the staged paths of `root`; None when the scan could not run."""
    env = {**os.environ, "STRONGHOLD_DIR": root}
    result = run(["bash", str(LINT), "--group", "hygiene", "--staged", "--json"], env)
    if result is None:
        return None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        return None
    return data


def secret_line(finding: dict) -> str:
    location = str(finding.get("location", ""))
    found = KIND_RE.search(str(finding.get("message", "")))
    kind = found.group(1) if found else "unknown"
    return f"secret: {location} {kind}"


def refuse_broken(reason: str) -> int:
    """Refuse because the scan itself could not run; the hint names the user-terminal way out."""
    say(f"refused: {reason}")
    say(BROKEN_SCAN_HINT)
    return 1


def main() -> int:
    root = checkout_root()
    if root is None:
        return refuse_broken("cannot find the checkout being committed, so the secret scan cannot run")
    if not LINT.is_file():
        return refuse_broken(f"{LINT} is missing, so the secret scan cannot run")
    if not staged_diff_readable(root):
        return refuse_broken("the staged diff cannot be read, so the secret scan cannot run")
    findings = lint_findings(root)
    if findings is None:
        return refuse_broken("the secret scan could not run or its output could not be read")
    refuse = False
    crashed = False
    for finding in findings:
        if finding.get("id") == CRASH_ID:
            say(f"refused: the secret scan crashed ({finding.get('location', '')})")
            refuse = True
            crashed = True
        elif finding.get("id") == SECRET_ID and finding.get("severity") == "error":
            say(secret_line(finding))
            refuse = True
        elif finding.get("severity") == "error":
            say(f"note: {finding.get('id', '')} {finding.get('location', '')}")
    if refuse:
        say(FIX_CODE)
        say(FIX_DOC)
        if crashed:
            say(BROKEN_SCAN_HINT)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
