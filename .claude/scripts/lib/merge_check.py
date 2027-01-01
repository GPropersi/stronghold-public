#!/usr/bin/env python3
"""`merge-check`: does the unbuilt change of a branch still merge cleanly into the latest default branch? (stdlib only)

Usage: merge_check.py <repo-dir> <branch> [<repo>/<plan>]

<repo-dir> is the sub-repo directory under the stronghold, `stronghold` for the stronghold itself, or an absolute path.
The script only reads: it fetches `origin/<default>` (a remote-tracking ref) and runs `git merge-tree --write-tree`, which
writes objects but never touches the working tree, `HEAD`, the index or a branch.

Stdout: `merge-check: clean <main_sha>` (exit 0), or `merge-check: conflict <main_sha>` plus one `conflict: <path>` line per
file (exit 1). Any other failure prints `merge-check: error: <text>` on stderr and exits 2. Every git call has a timeout.

With a plan whose split manifest holds `merged` rows, the comparison base is the branch's merge-base plus the changes of
each merged part, so lines a squash-merged part already put on `main` are not counted as a change on either side. A merged
part whose branch cannot be found, or whose changes do not add cleanly, makes the whole check fall back to the plain
comparison (a false conflict costs one repair).

Env: STRONGHOLD_DIR  override the stronghold root (test seam)
     PLANS_DIR       override the plans store (test seam)
     MERGE_CHECK_GIT_TIMEOUT  seconds one git call may take (default 120)
     MERGE_CHECK_DEFAULT_BRANCH  default branch when `origin/HEAD` is not set (default main)
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import stage_result  # noqa: E402

SHA = re.compile(r"^[0-9a-f]{40}$")
IDENTITY = {
    "GIT_AUTHOR_NAME": "merge-check",
    "GIT_AUTHOR_EMAIL": "merge-check@localhost",
    "GIT_COMMITTER_NAME": "merge-check",
    "GIT_COMMITTER_EMAIL": "merge-check@localhost",
}


class Failure(Exception):
    """The check could not be made (exit 2)."""


def git_timeout() -> float:
    value = os.environ.get("MERGE_CHECK_GIT_TIMEOUT", "")
    return float(value) if value.isdigit() and int(value) > 0 else 120.0


def git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args], text=True, capture_output=True, timeout=git_timeout(), env=full_env
        )
    except subprocess.TimeoutExpired:
        raise Failure(f"git {args[0]} timed out after {git_timeout():.0f}s") from None
    except OSError as error:
        raise Failure(f"git {args[0]} could not run: {error}") from None


def git_out(repo: Path, *args: str) -> str:
    result = git(repo, *args)
    if result.returncode != 0:
        raise Failure(f"git {' '.join(args[:2])} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def repo_path(repo_dir: str) -> Path:
    if repo_dir.startswith("/"):
        return Path(repo_dir)
    resolved = stage_result.resolve_repo_dir(repo_dir)
    if resolved is None:
        raise Failure(f"repo directory {repo_dir!r} is not a plain name")
    return resolved


def default_branch(repo: Path) -> str:
    result = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    name = result.stdout.strip()
    if result.returncode == 0 and name.startswith("origin/"):
        return name[len("origin/") :]
    return os.environ.get("MERGE_CHECK_DEFAULT_BRANCH") or "main"


def resolve_commit(repo: Path, name: str) -> str | None:
    """The commit a branch name points at: the local branch first, then `origin/<name>`; None when neither exists."""
    for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}"):
        result = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if result.returncode == 0 and SHA.match(result.stdout.strip()):
            return result.stdout.strip()
    return None


def merged_rows(plan: str) -> list[dict]:
    """Manifest rows whose status is merged, in table order; empty when the plan or manifest cannot be found."""
    if "/" not in plan:
        raise Failure(f"plan {plan!r} is not <repo>/<plan>")
    bucket, name = plan.split("/", 1)
    try:
        plan_path = stage_result.find_plan(bucket, name)
    except stage_result.Ambiguous as error:
        raise Failure(str(error)) from None
    if plan_path is None:
        return []
    rows = stage_result.read_manifest(plan_path) or []
    return [row for row in rows if str(row.get("status", "")).split()[:1] == ["merged"]]


def wrap_tree(repo: Path, tree: str) -> str:
    """A parentless commit object for a tree (an object only: no ref is written)."""
    result = git(repo, "commit-tree", tree, "-m", "merge-check base", env=IDENTITY)
    if result.returncode != 0 or not SHA.match(result.stdout.strip()):
        raise Failure(f"git commit-tree failed: {result.stderr.strip()}")
    return result.stdout.strip()


def base_with_merged_parts(repo: Path, merge_base: str, rows: list[dict]) -> str | None:
    """A commit holding the merge-base plus every merged part's changes, or None to fall back to the plain comparison."""
    current = merge_base
    for row in rows:
        part_branch = str(row.get("branch", ""))
        if not stage_result.SAFE_ARG.match(part_branch):
            return None  # a manifest branch that is not a plain name is never handed to git
        tip = resolve_commit(repo, part_branch)
        part_base = str(row.get("base-sha", ""))
        if tip is None or not SHA.match(part_base):
            return None
        if git(repo, "merge-base", "--is-ancestor", tip, merge_base).returncode == 0:
            continue
        if git(repo, "cat-file", "-e", f"{part_base}^{{commit}}").returncode != 0:
            return None
        merged = git(repo, "merge-tree", "--write-tree", f"--merge-base={part_base}", current, tip)
        lines = merged.stdout.splitlines()
        if merged.returncode != 0 or not lines or not SHA.match(lines[0]):
            return None
        current = wrap_tree(repo, lines[0])
    return current


def check(repo_dir: str, branch: str, plan: str | None) -> tuple[bool, str, list[str]]:
    if not stage_result.SAFE_ARG.match(branch):
        raise Failure(f"branch {branch!r} is not a plain name")
    repo = repo_path(repo_dir)
    if not (repo / ".git").exists():
        raise Failure(f"{repo} is not a git checkout")
    default = default_branch(repo)
    fetched = git(repo, "fetch", "--quiet", "origin", default)
    if fetched.returncode != 0:
        raise Failure(f"git fetch origin {default} failed: {fetched.stderr.strip() or fetched.stdout.strip()}")
    main_sha = git_out(repo, "rev-parse", "--verify", f"refs/remotes/origin/{default}^{{commit}}")
    tip = resolve_commit(repo, branch)
    if tip is None:
        raise Failure(f"branch {branch} not found locally or on origin")
    merge_base = git_out(repo, "merge-base", main_sha, tip)
    base = merge_base
    if plan:
        rows = merged_rows(plan)
        if rows:
            base = base_with_merged_parts(repo, merge_base, rows) or merge_base
    result = git(repo, "merge-tree", "--write-tree", "--name-only", f"--merge-base={base}", main_sha, tip)
    if result.returncode == 0:
        return True, main_sha, []
    if result.returncode != 1:
        raise Failure(f"git merge-tree failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    files: list[str] = []
    for line in result.stdout.splitlines()[1:]:
        if not line.strip():
            break
        files.append(line.strip())
    return False, main_sha, files


def main(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if len(argv) not in (2, 3):
        print("merge-check: usage: merge_check.py <repo-dir> <branch> [<repo>/<plan>]", file=sys.stderr)
        return 2
    try:
        clean, main_sha, files = check(argv[0], argv[1], argv[2] if len(argv) == 3 and argv[2] else None)
    except Failure as error:
        print(f"merge-check: error: {error}", file=sys.stderr)
        return 2
    if clean:
        print(f"merge-check: clean {main_sha}")
        return 0
    print(f"merge-check: conflict {main_sha}")
    for path in files:
        print(f"conflict: {path}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
