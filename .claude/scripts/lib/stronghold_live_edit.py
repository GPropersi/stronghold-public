#!/usr/bin/env python3
"""Decision core of hooks/block-live-stronghold-code-edits.sh (stdlib only).

Reads one PreToolUse payload on stdin (tools Edit, Write, MultiEdit, NotebookEdit) and prints the deny
JSON when the write would change stronghold CODE in the live tree (`$CLAUDE_PROJECT_DIR`, ~/code). Code
is built in a stronghold worktree (`make wt-new REPO=stronghold BRANCH=stronghold/<topic>`) and lands
through stronghold-land.sh; the live tree only ever receives docs directly.

A write is judged on the REAL path (symlinks resolved), and is allowed when it is
  - outside the live tree, or inside `.claude/worktrees/` (every worktree, stronghold and sub-repo),
  - inside a sub-repo (a directory listed by repos.txt or holding its own `.git`),
  - under `test/` (scratch, not git-ignored) or `.claude/settings.local.json` (per machine, untracked),
  - a `docs` path by lib/stronghold_paths.py (plans/, changelog/, misc/**/*.md, root *.md but CLAUDE.md),
  - ignored by git (`git check-ignore`; a tracked file is never reported, so it stays denied).
Everything else is code and is denied; a `git check-ignore` error (rc other than 0/1, timeout, no git) is
denied too (fail closed). The live `.claude/settings.json` gets its own message: the user edits the deny
list by hand and restores it. An unparsable payload is denied only when its raw text names a path under
the live tree; any other payload shape is let through (the matcher already limits the tools).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import stronghold_paths  # noqa: E402

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
WORKTREES = ".claude/worktrees/"
SETTINGS = ".claude/settings.json"
LOCAL_SETTINGS = ".claude/settings.local.json"
SCRATCH = "test/"
CHECK_IGNORE_TIMEOUT = 4
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A repos.txt line can never exempt one of these (a malformed manifest must not open the live tree).
PROTECTED_TOP = {"plans", "misc", "changelog", "test", "Makefile", "CLAUDE.md", "repos.txt"}
HINT = "stronghold code is built in a worktree: `make wt-new REPO=stronghold BRANCH=stronghold/<topic>`"
SETTINGS_HINT = (
    "the live .claude/settings.json is not edited by agents: the user edits the deny list by hand and "
    "restores it afterwards. " + HINT
)


def live_root() -> Path:
    """`$CLAUDE_PROJECT_DIR`, else the checkout this file lives in."""
    env = os.environ.get("CLAUDE_PROJECT_DIR", "")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3]


def sub_repo_names(root: Path) -> set[str]:
    """First tokens of the non-comment lines of repos.txt."""
    names: set[str] = set()
    try:
        lines = (root / "repos.txt").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return names
    for line in lines:
        text = line.strip()
        if text and not text.startswith("#"):
            name = text.split()[0]
            if name not in PROTECTED_TOP and NAME_RE.match(name):
                names.add(name)
    return names


def is_ignored(root: Path, rel: str) -> bool:
    """True when git check-ignore reports `rel` ignored; any error or other answer is False."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", "--", rel],
            capture_output=True, check=False, timeout=CHECK_IGNORE_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def is_tracked(root: Path, rel: str) -> bool:
    """True when git tracks anything under `rel`; any error or timeout counts as tracked (fail closed)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--", rel],
            capture_output=True, check=False, timeout=CHECK_IGNORE_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return result.returncode != 0 or bool(result.stdout.strip())


def has_own_git(root: Path, first: str) -> bool:
    """True for a top-level directory that is a sub-repo by its own `.git`. A protected name, `.claude` and any
    tracked top-level directory never qualifies: a `.git` made inside them must not open the stronghold code."""
    if first in PROTECTED_TOP or first == ".claude" or not (root / first / ".git").exists():
        return False
    return not is_tracked(root, first)


def resolve(path: str, cwd: str) -> Path:
    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        expanded = os.path.join(cwd or os.getcwd(), expanded)
    return Path(os.path.realpath(expanded))


def judge_path(root: Path, path: str, cwd: str) -> str | None:
    """The deny reason for a write to `path`, or None when it is allowed."""
    real_root = Path(os.path.realpath(root))
    if "\0" in path or "\0" in cwd:
        return HINT  # a path that cannot be resolved cannot be judged: deny
    resolved = resolve(path, cwd)
    try:
        rel_path = resolved.relative_to(real_root)
    except ValueError:
        return None
    rel = rel_path.as_posix()
    if rel == ".":
        return None
    if rel.startswith(WORKTREES) or rel.startswith(SCRATCH) or rel == LOCAL_SETTINGS:
        return None
    first = rel_path.parts[0]
    if first in sub_repo_names(real_root) or has_own_git(real_root, first):
        return None
    if stronghold_paths.classify(rel) == "docs":
        return None
    if is_ignored(real_root, rel):
        return None
    return SETTINGS_HINT if rel == SETTINGS else HINT


def names_a_live_path(root: Path, raw: str) -> bool:
    """True when `raw` text names a path under the live tree (either spelling of it)."""
    prefixes = {str(root).rstrip("/") + "/", str(os.path.realpath(root)).rstrip("/") + "/"}
    if root == Path(os.path.expanduser("~/code")):
        prefixes.add("~/code/")
    return any(prefix in raw for prefix in prefixes)


def deny(reason: str) -> str:
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"stronghold code standards: {reason}",
        }
    })


def decide(raw: str, root: Path) -> str | None:
    """The deny reason for one raw payload, or None to let it through."""
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        if names_a_live_path(root, raw):
            return f"the tool payload could not be parsed and names a path under {root}; {HINT}"
        return None
    if data.get("tool_name") not in WRITE_TOOLS:
        return None
    tool_input = data.get("tool_input")
    path = tool_input.get("file_path") or tool_input.get("notebook_path") if isinstance(tool_input, dict) else None
    if not isinstance(path, str) or not path:
        # A write tool with no usable path: deny only when its raw text names a live path.
        if names_a_live_path(root, raw):
            return f"a write payload without a usable path names a path under {root}; {HINT}"
        return None
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else ""
    reason = judge_path(root, path, cwd)
    if reason is None:
        return None
    return f"{path} is stronghold code in the live tree; {reason}"


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        reason = decide(raw, live_root())
    except Exception as exc:  # fail closed: an unexpected error must not let a live write through
        reason = f"the check itself failed ({type(exc).__name__}: {exc}); {HINT}"
    if reason is not None:
        print(deny(reason))
    return 0


if __name__ == "__main__":
    sys.exit(main())
