#!/usr/bin/env python3
"""Carries a gate pass over a docs merge at landing time (used by stronghold_land).

A landing merges a docs-class `origin/main` (`main_merge.merge_docs_main`). When that changes the gate tree (a note
under `misc/` or a root `*.md`; plans and changelog never do), the old pass no longer matches and a full gate rerun
would be needed for words only. Shellcheck, ruff and the test suites read no notes, so this module reruns just what
can read them, through the same queue as the gate, and writes a pass record for the new tree:

  1. the workflow-lint step of `scripts-check` (`make scripts-lint`),
  2. the range secret scan,
  3. every suite that reads `misc/*.md` or a root `*.md` (NOTE_READERS; a drift test keeps the list complete).

It is triggered by state, never by one call's merge: the current gate tree has no pass, but an earlier passing
record's sha is an ancestor of HEAD and `earlier..HEAD` changes only docs-class paths. A second `land` therefore
retries a carry that did not finish. With no such earlier pass nothing is carried and the pre-push precheck
refuses as today. A queued (75) or too-big (90) check leaves no record; any other failure raises exit 3 naming the
log. Checks run without the land lock; `prepare` loops at most MAX_ROUNDS times with the merge step.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import main_merge  # noqa: E402
import stronghold_gate as gate  # noqa: E402
import stronghold_paths  # noqa: E402

MAX_ROUNDS = 3
SCRIPTS_DIR = LIB_DIR.parent
# Every test module that reads misc/*.md or a root docs-class *.md of the real tree (found by grep 2026-12-31).
NOTE_READERS = ("test_stage_chain.py", "test_skill_stage_results.py", "test_hostq.py")


class CarryStop(Exception):
    """The landing must stop with `code` (3 = a check failed, 75 = queued, 90 = too big alone)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class GateTreeMoved(Exception):
    """The merge under the land lock changed the gate tree again: release the lock and carry again."""


@dataclass(frozen=True)
class Check:
    name: str
    argv: tuple[str, ...]


class CheckRunner(Protocol):
    def run(self, check: Check, cwd: Path, log_path: Path) -> int: ...


class SubprocessRunner:
    """Runs a check in its own process group with START/END lines in its log; a timeout is rc 124."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout

    def run(self, check: Check, cwd: Path, log_path: Path) -> int:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with open(log_path, "a") as log:
            log.write(f"[{gate.now_iso()}] START {' '.join(check.argv)} (timeout {self.timeout:g}s)\n")
            log.flush()
            proc = subprocess.Popen(list(check.argv), cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            try:
                rc = proc.wait(self.timeout)
            except subprocess.TimeoutExpired:
                gate.kill_group(proc)
                rc = 124
                log.write(f"[{gate.now_iso()}] TIMEOUT after {self.timeout:g}s\n")
            log.write(f"[{gate.now_iso()}] END rc={rc} duration={time.monotonic() - started:.1f}s\n")
        return rc


def run_suite_script() -> str:
    return os.environ.get("LC_RUN_SUITE") or str(SCRIPTS_DIR / "run-suite.sh")


def default_checks(root: Path, sha: str) -> list[Check]:
    suite = run_suite_script()
    checks = [
        Check("workflow-lint", (suite, str(root), "scripts-lint")),
        Check("secret-scan", (sys.executable, str(LIB_DIR / "stronghold_gate.py"), "scan", f"origin/{gate.MAIN}..{sha}")),
    ]
    for name in NOTE_READERS:
        checks.append(Check(name, (suite, str(root), "scripts-test", f"PATTERN={name}")))
    return checks


def gate_records(root: Path) -> list[dict]:
    found = []
    for path in sorted(gate.gate_dir(root).glob("gate-*.json")):
        record = gate.read_record(path)
        if record and isinstance(record.get("gate_tree"), str):
            found.append(record)
    return found


def docs_only_since(root: Path, old_sha: str) -> bool:
    """True when old_sha is an ancestor of HEAD and every path changed since is class docs."""
    if gate.git(root, "merge-base", "--is-ancestor", old_sha, "HEAD").returncode != 0:
        return False
    diff = gate.git(root, "-c", "core.quotepath=off", "diff", "--name-only", "--no-renames", "-z", old_sha, "HEAD")
    if diff.returncode != 0:
        return False
    return all(stronghold_paths.classify(p) == "docs" for p in diff.stdout.split("\0") if p)


def find_source(root: Path, tree: str) -> dict | None:
    """The newest passing record of another tree that differs from HEAD only in docs-class paths."""
    best = None
    for record in gate_records(root):
        old_tree = record["gate_tree"]
        sha = record.get("sha")
        if old_tree == tree or not isinstance(sha, str) or not gate.is_pass(record, old_tree):
            continue
        if not docs_only_since(root, sha):
            continue
        if best is None or str(record.get("checked_at", "")) > str(best.get("checked_at", "")):
            best = record
    return best


def carry_pending(root: Path) -> bool:
    """True when HEAD's gate tree has no pass but an earlier docs-only-different pass could be carried to it."""
    tree = stronghold_paths.gate_tree(root, gate.git_out(root, "rev-parse", "HEAD"))
    if gate.is_pass(gate.read_record(gate.record_path(root, tree)), tree):
        return False
    return find_source(root, tree) is not None


def check_failure(check: Check, rc: int, log_path: Path) -> CarryStop:
    if rc == 75:
        return CarryStop(75, f"land-carry: `{check.name}` is still queued (log {log_path}); run `land` again")
    if rc == 90:
        return CarryStop(90, f"land-carry: `{check.name}` is too big alone under host memory pressure (log {log_path}): "
                             "STOP and check the host")
    return CarryStop(3, f"land-carry: `{check.name}` exited {rc} (log {log_path}); nothing was recorded")


def carry(root: Path, branch: str, runner: CheckRunner | None = None, checks: list[Check] | None = None,
          log_dir: Path | None = None) -> bool:
    """Run the carry checks and record a pass for HEAD's tree. False when nothing needs carrying."""
    sha = gate.git_out(root, "rev-parse", "HEAD")
    tree = stronghold_paths.gate_tree(root, sha)
    if gate.is_pass(gate.read_record(gate.record_path(root, tree)), tree):
        return False
    source = find_source(root, tree)
    if source is None:
        return False
    runner = runner or SubprocessRunner(float(os.environ.get("LC_CHECK_TIMEOUT", "3600")))
    log_dir = log_dir or Path(os.environ.get("SL_LOG_DIR", "/tmp/claude"))
    suites: list[dict] = []
    for number, check in enumerate(checks if checks is not None else default_checks(root, sha), start=1):
        log_path = log_dir / f"stronghold-land-carry-{sha[:7]}-{number}.txt"
        started_at = gate.now_iso()
        began = time.monotonic()
        rc = runner.run(check, root, log_path)
        if not gate.unchanged(root, sha):
            raise CarryStop(3, "land-carry: HEAD moved or tracked files changed while the checks ran")
        if rc != 0:
            raise check_failure(check, rc, log_path)
        suites.append({"command": check.name, "exit": 0, "started_at": started_at,
                       "duration_s": round(time.monotonic() - began, 1), "log_path": str(log_path)})
    record = gate.make_record(root, branch, sha, tree, "pass", suites)
    record["carried_from_tree"] = source["gate_tree"]
    record["carried_from_sha"] = source.get("sha")
    record["carried_checks"] = [s["command"] for s in suites]
    gate.write_atomic(gate.record_path(root, tree), record)
    print(f"land-carry: carried the gate pass of {source['gate_tree'][:12]} to {tree[:12]} "
          f"({', '.join(record['carried_checks'])})", file=sys.stderr)
    return True


def prepare(root: Path, branch: str, runner: CheckRunner | None = None) -> None:
    """Without the land lock: fetch, merge a docs-class main, carry. Raises gate.Stop or CarryStop."""
    gate.fetch_main(root)
    try:
        main_merge.merge_docs_main(root)
    except main_merge.MainMergeBlocked as exc:
        raise gate.Stop(3, exc.message) from None
    try:
        carry(root, branch, runner)
    except CarryStop as stop:
        raise gate.Stop(stop.code, stop.message) from None
