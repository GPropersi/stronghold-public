#!/usr/bin/env python3
"""Plans lint that sets aside the topics that are new or changed and not yet committed.

Runs `workflow-lint.sh --group plans` for a root. An `error` row whose location is a new or changed path (git diff vs
HEAD, plus untracked), or a directory holding one, inside plans/<bucket>/<open|completed>/<topic>/ is "left behind":
the topic dir (both its open and its completed variant, so a staged move is never half committed) is printed on stdout
NUL-terminated
and the topic with its errors on stderr. Any other error is blocking: printed on stderr, exit 1. Warn rows are ignored.

Usage: plans_lint_gate.py --root <stronghold root> [--lint <workflow-lint.sh>]
Exit: 0 nothing blocking | 1 a blocking error | 2 the lint or git could not run (fail closed)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

STATES = ("open", "completed")


def topic_of(path: str) -> str | None:
    """`plans/<bucket>/<state>/<topic>` for a path inside a topic, else None (loose files, bucket level)."""
    parts = path.split("/")
    if len(parts) >= 5 and parts[0] == "plans" and parts[2] in STATES:
        return "/".join(parts[:4])
    return None


def location_topic(location: str) -> str | None:
    """Topic of a lint location; the topic directory itself counts as inside it, a loose file does not."""
    parts = location.split("/")
    if len(parts) == 4 and "." not in parts[3]:
        return topic_of(location + "/x")
    return topic_of(location)


def both_states(topic: str) -> list[str]:
    """The open and completed variants of `plans/<bucket>/<state>/<topic>`."""
    head, _state, name = topic.rsplit("/", 2)
    return [f"{head}/{state}/{name}" for state in STATES]


def git_list(root: Path, *args: str) -> list[str]:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)
    return [p for p in done.stdout.decode().split("\0") if p]


def dirty_paths(root: Path) -> set[str]:
    paths = git_list(root, "diff", "-z", "--name-only", "--no-renames", "HEAD")
    paths += git_list(root, "ls-files", "-z", "-o", "--exclude-standard")
    return set(paths)


def is_dirty_location(location: str, dirty: set[str]) -> bool:
    prefix = location.rstrip("/") + "/"
    return location in dirty or any(p.startswith(prefix) for p in dirty)


def lint_errors(root: Path, lint: Path) -> list[tuple[str, str, str]]:
    env = {**os.environ, "STRONGHOLD_DIR": str(root)}
    try:
        done = subprocess.run([str(lint), "--group", "plans"], env=env, capture_output=True, text=True)
    except OSError as exc:
        sys.stderr.write(f"plans_lint_gate: cannot run the lint: {exc}\n")
        raise SystemExit(2) from exc
    if done.returncode not in (0, 1):
        sys.stderr.write(done.stderr)
        raise SystemExit(2)
    rows = [line.split("\t", 3) for line in done.stdout.splitlines() if line.startswith("error\t")]
    if any(len(r) != 4 for r in rows):
        sys.stderr.write("plans_lint_gate: unparsable error row\n" + done.stdout)
        raise SystemExit(2)
    if done.returncode == 1 and not rows:
        sys.stderr.write("plans_lint_gate: the lint failed without an error row\n" + done.stdout + done.stderr)
        raise SystemExit(2)
    return [(r[1], r[2], r[3]) for r in rows]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--lint", type=Path, default=Path(__file__).resolve().parent.parent / "workflow-lint.sh")
    args = parser.parse_args()
    try:
        dirty = dirty_paths(args.root)
    except (subprocess.CalledProcessError, OSError) as exc:
        sys.stderr.write(f"plans_lint_gate: cannot list the changed paths: {exc}\n")
        return 2
    dirty_topics = {t for t in (topic_of(p) for p in dirty) if t}
    left: dict[str, list[str]] = {}
    blocking: list[tuple[str, str, str]] = []
    for rule, location, message in lint_errors(args.root, args.lint):
        topic = location_topic(location)
        if topic and topic in dirty_topics and is_dirty_location(location, dirty):
            left.setdefault(topic, []).append(f"{rule} {location}: {message}")
        else:
            blocking.append((rule, location, message))
    for topic, errors in sorted(left.items()):
        sys.stderr.write(f"stronghold-sync: left behind (plan fails the plans lint, not committed): {topic}\n")
        for line in errors:
            sys.stderr.write(f"  error {line}\n")
        for variant in both_states(topic):
            sys.stdout.write(variant + "\0")
    for rule, location, message in blocking:
        sys.stderr.write(f"error\t{rule}\t{location}\t{message}\n")
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
