#!/usr/bin/env python3
"""Path classes of the stronghold code standards (stdlib only), the one place that says which files
are documents and which are code. Used by the sync, the gate, the landing command, the pre-push hook
and the live-edit hook; never re-implemented.

    stronghold_paths.py classify <path>...   prints `<class>\\t<path>` per path (docs or code)
    stronghold_paths.py gate-tree <sha>      prints the gate tree hash of a commit (cwd = the checkout)

Classes: `docs` = plans/**, changelog/**, misc/**/*.md and root *.md except CLAUDE.md (only these are
synced directly); `code` = everything else, so an unknown or new path is code (fail closed).
`live_only` = plans/** and changelog/**: a code branch must not change them.
The gate tree of a commit is the SHA-256 over the sorted `git ls-tree -r` lines with `plans/` and
`changelog/` removed, so a plans sync never changes it while any other change does.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from typing import Literal

LIVE_ONLY_PREFIXES = ("plans/", "changelog/")


def _normal(path: str) -> str | None:
    """The path without a leading `./`, or None when it has an empty, `.` or `..` component."""
    text = path[2:] if path.startswith("./") else path
    parts = text.split("/")
    if not text or any(part in ("", ".", "..") for part in parts):
        return None
    return text


def is_live_only(path: str) -> bool:
    text = _normal(path)
    return text is not None and text.startswith(LIVE_ONLY_PREFIXES)


def classify(path: str) -> Literal["docs", "code"]:
    text = _normal(path)
    if text is None:
        return "code"
    if text.startswith(LIVE_ONLY_PREFIXES):
        return "docs"
    if text.endswith(".md") and (text.startswith("misc/") or "/" not in text) and text != "CLAUDE.md":
        return "docs"
    return "code"


def gate_tree(repo: Path, sha: str) -> str:
    """Hash of the tree of `sha` without plans/ and changelog/. Raises RuntimeError when git fails."""
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", "ls-tree", "-r", "-z", sha],
        cwd=repo, capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git ls-tree {sha} failed: {result.stderr.decode(errors='replace').strip()}")
    kept = []
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        path = entry.split(b"\t", 1)[-1].decode("utf-8", errors="surrogateescape")
        if not path.startswith(LIVE_ONLY_PREFIXES):
            kept.append(entry)
    digest = hashlib.sha256()
    digest.update(b"\n".join(sorted(kept)))
    return digest.hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "classify":
        for path in argv[1:]:
            print(f"{classify(path)}\t{path}")
        return 0
    if len(argv) == 2 and argv[0] == "gate-tree":
        try:
            print(gate_tree(Path.cwd(), argv[1]))
        except RuntimeError as exc:
            print(f"stronghold_paths.py: {exc}", file=sys.stderr)
            return 1
        return 0
    print("usage: stronghold_paths.py classify <path>... | gate-tree <sha>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
