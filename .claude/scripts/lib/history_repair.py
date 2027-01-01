#!/usr/bin/env python3
"""Core of history-repair.sh: squash a stronghold branch's UNPUSHED commits onto their merge-base with the
same final tree, so a secret-scan finding that sits only in intermediate history no longer blocks a push.

    history_repair.py <worktree> --base <ref>          repair (see the order below)
    history_repair.py <worktree> --drop-backup <branch>  delete that branch's backup refs only

Order: refuse when a commit of <base>..HEAD is pushed or the tree is dirty (exit 3); write the local backup
ref refs/backup/history-repair/<branch>/<epoch>; scan the merge-base-to-HEAD net diff with the gate's scan
(a finding exits 5, nothing rewritten); `git reset --soft <merge-base>` and commit once; prove the tree is
the backup's and rescan the new range. Any failure after the reset (commit refused, tree mismatch, rescan
finding, SIGINT/SIGTERM) restores with `git reset --hard <backup>`, keeps the backup and prints the error.
Exit: 0 repaired (`HEAD <sha> backup <ref>`) | 3 refused | 4 could not run or failed (branch restored) |
5 a scan finding (branch restored or untouched). Each phase logs a timestamped start/end with rc on stderr.
"""

from __future__ import annotations

import datetime
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
GATE_LIB = LIB_DIR / "stronghold_gate.py"
BACKUP_PREFIX = "refs/backup/history-repair"
FINDING_LINE = re.compile(r"pre-commit: secret: ")
GIT_TIMEOUT = 120
SCAN_TIMEOUT = 300
FETCH_TIMEOUT = 60


class Fail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Interrupted(Exception):
    def __init__(self, signum: int):
        super().__init__(f"signal {signum}")
        self.signum = signum


class Phase:
    """Context manager logging `<utc> history-repair: <name> start|end rc=<n> duration=<s>` on stderr."""

    def __init__(self, name: str):
        self.name = name
        self.began = 0.0

    @staticmethod
    def stamp() -> str:
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def __enter__(self) -> Phase:
        self.began = time.monotonic()
        print(f"{self.stamp()} history-repair: {self.name} start", file=sys.stderr)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        rc = 0
        if isinstance(exc, Fail):
            rc = exc.code
        elif exc is not None:
            rc = 4
        print(f"{self.stamp()} history-repair: {self.name} end rc={rc} duration={time.monotonic() - self.began:.1f}s",
              file=sys.stderr)


def git(root: Path, *args: str, input_text: str | None = None, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True,
                              input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise Fail(4, f"git {args[0]} timed out after {timeout:.0f}s") from error


def git_ok(root: Path, *args: str, input_text: str | None = None) -> str:
    result = git(root, *args, input_text=input_text)
    if result.returncode != 0:
        raise Fail(4, f"git {' '.join(args[:2])} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def current_branch(root: Path) -> str:
    branch = git_ok(root, "branch", "--show-current")
    if not branch:
        raise Fail(3, "the worktree has no branch checked out (detached HEAD)")
    return branch


def default_branches(root: Path) -> set[str]:
    """main and master, plus the branch origin/HEAD points at when it is set."""
    names = {"main", "master"}
    head = git(root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and head.stdout.strip().startswith("origin/"):
        names.add(head.stdout.strip()[len("origin/"):])
    return names


def refuse_unless_linked_feature_worktree(root: Path, branch: str) -> None:
    """Exit 3 in a primary clone (git dir == common dir) or on the main/default branch."""
    git_dir = Path(git_ok(root, "rev-parse", "--path-format=absolute", "--git-dir")).resolve()
    common_dir = Path(git_ok(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if git_dir == common_dir:
        raise Fail(3, "this is not a linked worktree (a primary clone is never repaired)")
    if branch in default_branches(root):
        raise Fail(3, f"{branch} is the default branch; only a feature branch in a linked worktree is repaired")


def refuse_unless_unpushed(root: Path, base: str, branch: str) -> list[str]:
    """Exit 3 on a dirty tree, an empty range, or any range commit that a remote ref holds."""
    if git_ok(root, "status", "--porcelain", "--untracked-files=no"):
        raise Fail(3, "the working tree has uncommitted tracked changes")
    fetch = git(root, "fetch", "--quiet", "origin", timeout=FETCH_TIMEOUT)
    if fetch.returncode != 0:
        raise Fail(4, f"git fetch origin failed, so pushed commits cannot be ruled out: {fetch.stderr.strip()}")
    commits = git_ok(root, "rev-list", "--reverse", f"{base}..HEAD").split()
    if not commits:
        raise Fail(3, f"no commits in {base}..HEAD, nothing to repair")
    remote_branch = f"refs/remotes/origin/{branch}"
    has_remote_branch = git(root, "rev-parse", "--verify", "--quiet", remote_branch).returncode == 0
    for commit in commits:
        held = git_ok(root, "branch", "-r", "--contains", commit)
        if held:
            raise Fail(3, f"commit {commit[:12]} is already pushed ({held.splitlines()[0].strip()}); "
                          "it is never rewritten")
    if has_remote_branch:
        raise Fail(3, f"origin/{branch} exists, so the branch history counts as pushed")
    return commits


def scan(root: Path, rev_range: str) -> list[str]:
    """Findings of the gate's range scan (one `<commit12>:<path>:<line>: <message>` each)."""
    try:
        result = subprocess.run([sys.executable, str(GATE_LIB), "scan", rev_range], cwd=root, text=True,
                                capture_output=True, timeout=SCAN_TIMEOUT)
    except subprocess.TimeoutExpired as error:
        raise Fail(4, f"the range scan of {rev_range} timed out") from error
    if result.returncode == 0:
        return []
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if result.returncode == 1 and lines:
        return lines
    raise Fail(4, f"the range scan could not run (rc={result.returncode}): {result.stderr.strip()}")


def finding_exit(findings: list[str], where: str) -> Fail:
    return Fail(5, f"secret scan finding in {where} (value not shown):\n" + "\n".join(findings))


def net_diff_findings(root: Path, merge_base: str) -> list[str]:
    """Scan the merge-base-to-HEAD net diff as one unreferenced commit (it dangles until git's gc)."""
    net = git_ok(root, "commit-tree", "HEAD^{tree}", "-p", merge_base, "-m", "history-repair net diff")
    return scan(root, f"{merge_base}..{net}")


def restore(root: Path, backup: str, branch: str) -> None:
    result = git(root, "reset", "--hard", "--quiet", backup)
    if result.returncode != 0:
        print(f"history-repair: RESTORE FAILED, run: git reset --hard {backup}  ({result.stderr.strip()})",
              file=sys.stderr)
    else:
        print(f"history-repair: branch {branch} restored to {backup[:12]}", file=sys.stderr)


def squash_and_prove(root: Path, merge_base: str, backup_sha: str, subjects: str) -> str:
    """The squash itself: soft reset, one commit, same tree, clean rescan. Raises on any failure."""
    with Phase("reset"):
        git_ok(root, "reset", "--soft", merge_base)
    with Phase("commit"):
        message = "Squashed unpushed history\n\n" + subjects + "\n"
        result = git(root, "commit", "-q", "-F", "-", input_text=message)
        if result.returncode != 0:
            output = (result.stdout + result.stderr).strip()
            code = 5 if FINDING_LINE.search(output) else 4
            raise Fail(code, f"the commit was refused:\n{output}")
    with Phase("prove-tree"):
        if git_ok(root, "rev-parse", "HEAD^{tree}") != git_ok(root, "rev-parse", f"{backup_sha}^{{tree}}"):
            raise Fail(4, "the squashed tree differs from the backup's tree")
    with Phase("rescan"):
        findings = scan(root, f"{merge_base}..HEAD")
        if findings:
            raise finding_exit(findings, "the squashed commit")
    return git_ok(root, "rev-parse", "HEAD")


def repair(root: Path, base: str) -> int:
    branch = current_branch(root)
    refuse_unless_linked_feature_worktree(root, branch)
    with Phase("check-unpushed"):
        commits = refuse_unless_unpushed(root, base, branch)
    head = git_ok(root, "rev-parse", "HEAD")
    merge_base = git_ok(root, "merge-base", base, "HEAD")
    with Phase("backup"):
        backup = f"{BACKUP_PREFIX}/{branch}/{int(time.time())}"
        git_ok(root, "update-ref", backup, head)
    with Phase("scan-net-diff"):
        findings = net_diff_findings(root, merge_base)
        if findings:
            raise finding_exit(findings, f"{base}..HEAD net diff; nothing rewritten, backup {backup}")
    subjects = "\n".join(f"- {git_ok(root, 'log', '-1', '--format=%s', commit)}" for commit in commits)

    def handler(signum, _frame):
        raise Interrupted(signum)

    old = {sig: signal.signal(sig, handler) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        new_head = squash_and_prove(root, merge_base, head, subjects)
    except (Fail, Interrupted) as error:
        for sig in old:
            signal.signal(sig, signal.SIG_IGN)
        restore(root, head, branch)
        if isinstance(error, Interrupted):
            raise Fail(4, f"interrupted by signal {error.signum}; backup {backup}") from error
        raise Fail(error.code, f"{error.message}\nbackup {backup}") from error
    finally:
        for sig, previous in old.items():
            signal.signal(sig, previous)
    print(f"HEAD {new_head} backup {backup}")
    return 0


def drop_backup(root: Path, branch: str) -> int:
    """Delete only `branch`'s refs (the remainder after the branch prefix must be an epoch)."""
    prefix = f"{BACKUP_PREFIX}/{branch}/"
    listing = git_ok(root, "for-each-ref", "--format=%(refname)", prefix)
    dropped = 0
    for ref in listing.splitlines():
        if re.fullmatch(r"\d+", ref[len(prefix):]):
            git_ok(root, "update-ref", "-d", ref)
            dropped += 1
    print(f"dropped {dropped} backup ref(s) for {branch}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("--base", "--drop-backup"):
        print("usage: history-repair.sh <worktree> --base <ref> | <worktree> --drop-backup <branch>", file=sys.stderr)
        return 2
    root = Path(argv[0])
    if not root.is_dir():
        print(f"history-repair: {root} is not a directory", file=sys.stderr)
        return 3
    try:
        if argv[1] == "--drop-backup":
            return drop_backup(root, argv[2])
        return repair(root, argv[2])
    except Fail as fail:
        print(f"history-repair: {fail.message}", file=sys.stderr)
        return fail.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
