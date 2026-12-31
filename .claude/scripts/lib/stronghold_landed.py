#!/usr/bin/env python3
"""Read the stronghold landing records (stdlib only; no gate, hook or lint imports, so plan readers can use it).

A landing record is `<git-common-dir>/stronghold-gate/landed-<gate_tree>-<sha7>.json` (written by lib/stronghold_land.py right
after a successful push to main). A branch plan counts as landed only through a record that names its branch AND its
plan (`<repo>/<plan>`), so a reused branch name never matches an older landing. A reverted landing never counts.
Every failure to read answers "not landed" (fail closed).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

LANDING_PREFIX = "stronghold/"
SCHEMA = 1
GIT_TIMEOUT = 15


def is_landing_branch(value: object) -> bool:
    """True for a branch name that is built in a stronghold worktree and lands through `stronghold-land.sh`."""
    return isinstance(value, str) and value.strip().strip("`").startswith(LANDING_PREFIX)


def gate_dir(root: Path) -> Path | None:
    """The shared record folder of the repository `root` belongs to, or None when it cannot be found."""
    try:
        done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root,
                              text=True, capture_output=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = done.stdout.strip()
    if done.returncode != 0 or not out:
        return None
    return Path(out).resolve() / "stronghold-gate"


def landed_records(root: Path) -> list[dict]:
    """Every readable, schema-1, not reverted landing record, oldest `landed_at` first."""
    folder = gate_dir(root)
    if folder is None:
        return []
    found: list[dict] = []
    for path in sorted(folder.glob("landed-*.json")):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("schema") == SCHEMA and not record.get("reverted"):
            found.append(record)
    return sorted(found, key=lambda record: str(record.get("landed_at") or ""))


def landing_for(root: Path, branch: str, plan: str | None, sha: str | None = None) -> dict | None:
    """The newest landing of `branch` for `plan` (`<repo>/<plan>`); with `sha`, only that exact commit.

    A record written without a plan (a landing outside a plan) never matches a plan lookup."""
    if not branch or not plan:
        return None
    hits = [record for record in landed_records(root)
            if record.get("branch") == branch and record.get("plan") == plan
            and (sha is None or record.get("sha") == sha)]
    return hits[-1] if hits else None


def plan_root(plan_path: Path) -> Path:
    """The stronghold checkout of `plans/<bucket>/<open|completed>/<topic>/<plan>.md`."""
    return Path(plan_path).resolve().parents[4]


def is_plan_landed(plan_path: Path, branch: str, bucket: str, stem: str) -> bool:
    try:
        root = plan_root(plan_path)
    except IndexError:
        return False
    return landing_for(root, branch, f"{bucket}/{stem}") is not None
