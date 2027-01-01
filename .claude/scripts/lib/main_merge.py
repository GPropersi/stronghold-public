#!/usr/bin/env python3
"""Two merges of `origin/main` into a stronghold branch, because the gate and the landing follow different rules.

    merge_clean_main(root)   the gate: merges whatever main gained (code, notes, plans); only a conflict refuses.
    merge_docs_main(root)    the landing: merges only when every path main gained is class `docs`.

Both return None when nothing moved. A refusal or a conflict aborts the merge (the tree stays clean) and raises
`MainMergeBlocked(message)`; the caller turns it into its own `Stop(3, ...)`. This module imports only the stdlib and
`stronghold_paths`, never `stronghold_gate` or `stronghold_prepush`: the gate runs as `__main__`, so a second copy
of its `Stop` would not be caught.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import stronghold_paths

MAIN = "main"


class MainMergeBlocked(Exception):
    """Main cannot be merged now; the checkout is left clean."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)


def _out(root: Path, *args: str) -> str:
    result = _git(root, *args)
    return result.stdout.strip() if result.returncode == 0 else ""


def main_moved(root: Path) -> bool:
    """True when origin/main has commits HEAD does not contain."""
    return _git(root, "merge-base", "--is-ancestor", f"origin/{MAIN}", "HEAD").returncode != 0


def changed_on_main(root: Path) -> list[str]:
    """Every path origin/main changed since its merge-base with HEAD."""
    base = _out(root, "merge-base", "HEAD", f"origin/{MAIN}")
    if not base:
        raise MainMergeBlocked(f"cannot find the merge-base of HEAD and origin/{MAIN}")
    result = _git(root, "-c", "core.quotepath=off", "diff", "--name-only", "--no-renames", "-z", base, f"origin/{MAIN}")
    if result.returncode != 0:
        raise MainMergeBlocked(f"cannot list the paths origin/{MAIN} changed: {result.stderr.strip()[:200]}")
    return [p for p in result.stdout.split("\0") if p]


def _merge(root: Path, what: str) -> str:
    merged = _git(root, "merge", "--no-edit", f"origin/{MAIN}")
    if merged.returncode != 0:
        _git(root, "merge", "--abort")
        detail = (merged.stderr.strip() or merged.stdout.strip())[:200]
        raise MainMergeBlocked(f"merging origin/{MAIN}{what} failed: {detail}")
    head = _out(root, "rev-parse", "HEAD")
    if not head:
        raise MainMergeBlocked("cannot read HEAD after merging main")
    return head


def merge_clean_main(root: Path) -> str | None:
    """The gate's merge: any clean main. Returns the new HEAD sha, or None when nothing moved."""
    if not main_moved(root):
        return None
    return _merge(root, "")


def merge_docs_main(root: Path) -> tuple[str, list[str]] | None:
    """The landing's merge: only when every path main gained is class `docs`.

    Returns (new HEAD sha, changed paths that are not live-only), or None when nothing moved.
    """
    if not main_moved(root):
        return None
    paths = changed_on_main(root)
    code = sorted(p for p in paths if stronghold_paths.classify(p) != "docs")
    if code:
        raise MainMergeBlocked(
            "main moved with code changes (" + ", ".join(code[:5]) + "): run "
            f"`git merge origin/{MAIN}`, then `stronghold-gate.sh run <branch>` again "
            "(the review carries over when the patch id is unchanged)")
    head = _merge(root, " (docs only)")
    return head, sorted(p for p in paths if not stronghold_paths.is_live_only(p))
