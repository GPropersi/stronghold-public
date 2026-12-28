#!/usr/bin/env python3
"""Reading a pull request for the stage chain (stdlib only): the one place that runs `pr-state.sh` for the chain.

The chain only ever READS a PR: `pr-state.sh <repo-dir> <pr> --json` (a read-only `gh pr view` through the repo's bot
installation). It never merges, approves, comments or enables auto-merge; the only write that script makes is the
`pr_done:` mark in the stronghold's own plan files once a PR is seen merged or closed (picked up by stronghold-sync.sh).

`PrReader.read` returns `{"exit": int | None, "data": dict | None, "error": str}` and never raises. `data` is the parsed
JSON document of Step 9 (or None); judging it (merged, closed, ready, not ready) is the state machine's job, which
treats anything it cannot read as "not ready". The real reader runs only the real script; under the test seams it runs
only the stub named by STAGE_CHAIN_PR_STATE and nothing when there is none, so a test can never reach GitHub.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import stage_result  # noqa: E402

SCRIPT = stage_result.SCRIPTS_DIR / "pr-state.sh"
POLL_EVERY = 300  # seconds between two reads of one PR
CALL_TIMEOUT = 60  # one read may take this long (the tick may shorten it)
MIN_CALL = 5  # a tick with less than this left does not start a read
MAX_OUT = 200_000
KILL_GRACE = 2  # seconds to collect the output of a killed read before the pipes are let go
SAFE_DIR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # a plain folder name under the stronghold, never a path or option
ANSWER_EXITS = (0, 1, 3, 5)  # merged, closed, open with failed CI, open; exit 4 prints nothing and anything else is a fault


def timeout_for(left: float | None) -> float | None:
    """The time one read may take given `left` seconds of the tick, or None when there is too little to start one."""
    limit = float(CALL_TIMEOUT)
    seam = stage_result.seam_env("STAGE_CHAIN_TIMEOUT_TENTHS")
    if seam and seam.isdigit() and int(seam) > 0:
        limit = int(seam) / 10
    if left is None:
        return limit
    return min(limit, left) if left >= min(MIN_CALL, limit) else None


class PrReader:
    def read(self, repo_dir: str, pr: int, timeout: float, ci_steps: tuple[str, ...] = ()) -> dict:
        raise NotImplementedError


def failed(error: str, code: int | None = None) -> dict:
    return {"exit": code, "data": None, "error": stage_result.mask(" ".join(str(error).split()))[:160]}


class RealPrReader(PrReader):
    """Runs pr-state.sh --json in its own process group with a hard timeout (a hung `gh` is killed with its group)."""

    def argv(self, repo_dir: str, pr: int) -> list[str] | None:
        script = str(SCRIPT)
        if stage_result.test_mode():
            script = stage_result.seam_env("STAGE_CHAIN_PR_STATE") or ""
            if not script:
                return None
        return [script, repo_dir, str(pr), "--json"]

    def read(self, repo_dir: str, pr: int, timeout: float, ci_steps: tuple[str, ...] = ()) -> dict:
        if not isinstance(pr, int) or isinstance(pr, bool) or pr <= 0 or not isinstance(repo_dir, str) \
                or not SAFE_DIR.match(repo_dir):
            return failed("the PR number or repository folder is not usable")
        argv = self.argv(repo_dir, pr)
        if argv is None:
            return failed("PR reading is off under the test seams (no STAGE_CHAIN_PR_STATE stub)")
        argv += [f"--ci-step={name}" for name in ci_steps]
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    start_new_session=True)
        except OSError as exc:
            return failed(f"cannot run pr-state.sh: {type(exc).__name__}")
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.communicate(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:  # a child that left the group still holds the pipes: let go of them
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        with contextlib.suppress(OSError, ValueError):
                            pipe.close()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=KILL_GRACE)
            return failed(f"pr-state.sh did not finish in {timeout:g}s")
        if proc.returncode not in ANSWER_EXITS:
            lines = [line for line in (err or "").splitlines() if line.strip()]
            return failed(f"pr-state.sh exit {proc.returncode}: {lines[-1] if lines else 'no output'}", proc.returncode)
        return parse(proc.returncode, out)


def parse(code: int, out: str) -> dict:
    """The answer of one read: JSON on stdout, one document. Anything else is a failed read."""
    if not isinstance(out, str) or len(out) > MAX_OUT:
        return failed("pr-state.sh answer is missing or too long", code)
    try:
        data = json.loads(out)
    except ValueError:
        return failed("pr-state.sh did not print JSON", code)
    if not isinstance(data, dict):
        return failed("pr-state.sh JSON is not an object", code)
    return {"exit": code, "data": data, "error": ""}


class FakePrReader(PrReader):
    """Test double: `answers` is a queue (or `default`) of read() results; every call is recorded."""

    def __init__(self, default: dict | None = None) -> None:
        self.calls: list[tuple[str, int, float]] = []
        self.ci_steps: list[tuple[str, ...]] = []
        self.answers: list[dict] = []
        self.default = default if default is not None else failed("no answer set")

    def read(self, repo_dir: str, pr: int, timeout: float, ci_steps: tuple[str, ...] = ()) -> dict:
        self.ci_steps.append(ci_steps)
        self.calls.append((repo_dir, pr, timeout))
        return self.answers.pop(0) if self.answers else self.default
