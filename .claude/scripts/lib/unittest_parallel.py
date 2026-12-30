#!/usr/bin/env python3
"""Parallel unittest runner: one test module per subprocess, aggregated in unittest's own summary format.

usage: unittest_parallel.py [--start-dir DIR] [--pattern GLOB] [-k SUBSTR] [--workers N|auto]
                            [--module-timeout SEC] [--budget-sec SEC] [--slowest N] [--verbose]

Each module file matching --pattern in --start-dir (non-recursive, sorted) runs as
`python -m unittest discover -s DIR -t DIR -p <file> -v` in its own process group, with its own TMPDIR and its
output captured to a log file (never interleaved). The last lines are the aggregate `Ran N tests in Xs`, a blank
line and `OK` / `FAILED (...)`, so `run-suite.sh` reads them like a plain unittest run. Embedded module-log
lines are prefixed with `| `: only the runner's own FAILED/ERROR lines start at column 0.

Exit: 0 all modules passed; 1 any module failure, crash, timeout, zero-test module or budget overrun;
2 usage error; 128+N when the runner itself received signal N (module process groups are killed first).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import unittest_history

GRACE_SEC = 10.0
GIVE_UP_SEC = 5.0
POLL_SEC = 0.05
STALE_RUN_DIR_SEC = 24 * 3600
GIT_TIMEOUT_SEC = 5
DEFAULT_TIMEOUT = 1200
DEFAULT_SLOWEST = 10
MAX_WORKERS = 64
DEFAULT_PATTERN = "test_*.py"
DEFAULT_PSI_FILE = "/proc/pressure/cpu"
PSI_ENV = "UNITTEST_PARALLEL_PSI_FILE"
DEFAULT_DIR_ENV = "UNITTEST_PARALLEL_DEFAULT_DIR"
WORKERS_ENV = "UNITTEST_PARALLEL_WORKERS"
DURATIONS_ENV = "UNITTEST_PARALLEL_DURATIONS"
PSI_BANDS = ((10.0, 6), (25.0, 4), (40.0, 3))  # (some avg10 below, workers)
PSI_FALLBACK_WORKERS = 2
SLOWEST_IN_BUDGET_LINE = 5
PSI_RE = re.compile(r"^some\b.*?\bavg10=([0-9]+(?:\.[0-9]+)?)", re.M)
RUN_DIR_PREFIX = "unittest-parallel-"
RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.M)
VERDICT_RE = re.compile(r"^(OK|FAILED)( \(.*\))?$", re.M)
HEADER_RE = re.compile(r"^(FAIL|ERROR): (\S.*)$", re.M)
PAIR_RE = re.compile(r"(\w+(?: \w+)?)=(\d+)")


@dataclass
class Finding:
    """One line the runner prints at column 0: kind is "failure" (FAILED ...) or "error" (ERROR ...)."""

    kind: str
    line: str


@dataclass
class Evaluation:
    tests: int
    skipped: int
    findings: list[Finding]


@dataclass
class ModuleResult:
    name: str
    rc: int
    seconds: float
    log_path: Path
    evaluation: Evaluation
    status: str = "ok"  # ok | failed | timeout | crash (history record)

    @property
    def ok(self) -> bool:
        return not self.evaluation.findings


class StopFlag:
    """Set by the signal handler; the scheduler loop reads it."""

    def __init__(self) -> None:
        self.signum = 0


STOP = StopFlag()


def record_signal(signum: int, _frame: object) -> None:
    STOP.signum = signum


def emit(text: str = "") -> None:
    print(text, flush=True)


# --- result parsing -------------------------------------------------------------------------------------------


def parse_counts(verdict_line: str) -> dict[str, int]:
    return {key: int(val) for key, val in PAIR_RE.findall(verdict_line)}


def parsed_tests(log: str) -> int | None:
    found = RAN_RE.findall(log)
    return int(found[-1]) if found else None


def parsed_verdict(log: str) -> str | None:
    found = list(VERDICT_RE.finditer(log))
    return found[-1].group(0) if found else None


def header_findings(name: str, log: str) -> list[Finding]:
    out: list[Finding] = []
    for kind, ident in HEADER_RE.findall(log):
        if kind == "FAIL":
            out.append(Finding("failure", f"FAILED {name}::{ident}"))
        else:
            out.append(Finding("error", f"ERROR {name}::{ident}"))
    return out


def error(line: str) -> list[Finding]:
    return [Finding("error", f"ERROR {line}")]


def evaluate_module(name: str, rc: int, log: str, timed_out: bool, timeout_sec: int, k_given: bool) -> Evaluation:
    """The ordered rule table: first matching row wins (see the plan, Step 2)."""
    tests = parsed_tests(log)
    verdict = parsed_verdict(log)
    counts = parse_counts(verdict) if verdict else {}
    skipped = counts.get("skipped", 0)
    n = tests or 0
    if timed_out:  # row 1: the log verdict is ignored
        return Evaluation(n, skipped, error(f"{name} timed out after {timeout_sec}s"))
    if rc == 5 and "NO TESTS RAN" in log:  # row 2
        return Evaluation(0, 0, [] if k_given else error(f"{name} ran 0 tests"))
    if rc != 0 and verdict is not None:  # row 3
        return Evaluation(n, skipped, nonzero_with_verdict(name, rc, log, verdict, counts))
    if rc != 0:  # row 4
        return Evaluation(n, skipped, error(f"{name} exited rc={rc} without a unittest summary"))
    return Evaluation(n, skipped, rc_zero_findings(name, log, tests, verdict, k_given))  # row 5


def nonzero_with_verdict(name: str, rc: int, log: str, verdict: str, counts: dict[str, int]) -> list[Finding]:
    if verdict.startswith("OK"):
        return error(f"{name} exited rc={rc} with an OK summary")
    found = header_findings(name, log)
    if not found or "unexpected successes" in counts:
        found += error(f"{name} failed rc={rc} ({verdict})")
    return found


def rc_zero_findings(name: str, log: str, tests: int | None, verdict: str | None, k_given: bool) -> list[Finding]:
    if tests is None:
        return error(f"{name} exited rc=0 without a unittest summary")
    if verdict is None or verdict.startswith("FAILED"):
        return error(f"{name} exited rc=0 with verdict {verdict or 'none'}")
    if tests == 0 and not k_given:
        return error(f"{name} ran 0 tests")
    return []


# --- subprocess handling --------------------------------------------------------------------------------------


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def signal_group(pgid: int, signum: int) -> None:
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


class Job:
    """One running module: leader process, its process group, timeout and leak handling."""

    def __init__(self, name: str, proc: subprocess.Popen, log_path: Path, timeout_sec: int) -> None:
        self.name = name
        self.proc = proc
        self.pgid = proc.pid
        self.log_path = log_path
        self.started = time.monotonic()
        self.deadline = self.started + timeout_sec
        self.timed_out = False
        self.rc: int | None = None
        self.seconds = 0.0
        self.term_at: float | None = None
        self.kill_at: float | None = None

    def send_term(self, now: float) -> None:
        signal_group(self.pgid, signal.SIGTERM)
        self.term_at = now

    def send_kill(self, now: float) -> None:
        signal_group(self.pgid, signal.SIGKILL)
        self.kill_at = now

    def advance(self, now: float) -> bool:
        """Step the state machine; True once the leader exited and its whole group is gone."""
        if self.rc is None:
            returncode = self.proc.poll()
            if returncode is None:
                self.enforce_timeout(now)
                return False
            self.rc = returncode
            self.seconds = now - self.started
        return self.drain_group(now)

    def enforce_timeout(self, now: float) -> None:
        if self.term_at is None and now >= self.deadline:
            self.timed_out = True
            self.send_term(now)
        elif self.term_at is not None and self.kill_at is None and now - self.term_at >= GRACE_SEC:
            self.send_kill(now)

    def drain_group(self, now: float) -> bool:
        if not group_alive(self.pgid):
            return True
        if self.term_at is None:  # leaked helper children of a finished module
            self.send_term(now)
        elif self.kill_at is None and now - self.term_at >= GRACE_SEC:
            self.send_kill(now)
        elif self.kill_at is not None and now - self.kill_at >= GIVE_UP_SEC:
            emit(f"unittest-parallel warn: {self.name} process group {self.pgid} survived SIGKILL; giving up")
            return True
        return False


def terminate_jobs(jobs: list[Job]) -> None:
    """SIGTERM every active group, SIGKILL the survivors after the grace period."""
    for job in jobs:
        signal_group(job.pgid, signal.SIGTERM)
    end = time.monotonic() + GRACE_SEC
    while time.monotonic() < end and any(group_alive(j.pgid) for j in jobs):
        for job in jobs:
            job.proc.poll()
        time.sleep(POLL_SEC)
    for job in jobs:
        signal_group(job.pgid, signal.SIGKILL)
        job.proc.poll()


def module_env(run_dir: Path, stem: str) -> dict[str, str]:
    tmp = run_dir / stem
    tmp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TMPDIR"] = str(tmp)
    return env


def launch(path: Path, args: argparse.Namespace, run_dir: Path) -> Job:
    d = str(args.start_dir)
    cmd = [sys.executable, "-m", "unittest", "discover", "-s", d, "-t", d, "-p", path.name, "-v"]
    if args.k:
        cmd += ["-k", args.k]
    log_path = run_dir / f"{path.stem}.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=module_env(run_dir, path.stem),
            start_new_session=True,
        )
    return Job(path.stem, proc, log_path, args.module_timeout)


# --- scheduling -----------------------------------------------------------------------------------------------


def order_modules(modules: list[Path], durations: dict[str, float] | None = None) -> list[Path]:
    """Longest first: cached durations (keyed by module file name) when given, then file size, then name."""
    known = durations or {}

    def cost(path: Path) -> tuple[float, int, str]:
        return (-known.get(path.name, 0.0), -path.stat().st_size, path.name)

    return sorted(modules, key=cost)


def finish_job(job: Job, args: argparse.Namespace) -> ModuleResult:
    log = job.log_path.read_text(errors="replace")
    rc = job.rc if job.rc is not None else -1
    evaluation = evaluate_module(job.name, rc, log, job.timed_out, args.module_timeout, bool(args.k))
    result = ModuleResult(job.name, rc, job.seconds, job.log_path, evaluation)
    result.status = module_status(result, job.timed_out, parsed_verdict(log) is not None)
    return result


def module_status(result: ModuleResult, timed_out: bool, has_verdict: bool) -> str:
    if timed_out:
        return "timeout"
    if result.ok:
        return "ok"
    return "failed" if has_verdict else "crash"


def module_line(result: ModuleResult) -> str:
    status = "ok" if result.ok else "FAILED"
    stamp = time.strftime("%H:%M:%S")
    return f"[{stamp}] {result.name} rc={result.rc} tests={result.evaluation.tests} time={result.seconds:.1f}s {status}"


def run_all(modules: list[Path], args: argparse.Namespace, run_dir: Path) -> tuple[list[ModuleResult], int]:
    """Run every module with at most args.workers concurrently; returns (results, interrupting signal or 0)."""
    pending = order_modules(modules, args.durations)
    active: list[Job] = []
    results: list[ModuleResult] = []
    while pending or active:
        if STOP.signum:
            terminate_jobs(active)
            return results, STOP.signum
        while pending and len(active) < args.workers:
            active.append(launch(pending.pop(0), args, run_dir))
        now = time.monotonic()
        for job in [j for j in active if j.advance(now)]:
            active.remove(job)
            result = finish_job(job, args)
            results.append(result)
            emit(module_line(result))
        time.sleep(POLL_SEC)
    return results, 0


# --- output ---------------------------------------------------------------------------------------------------


def print_log(result: ModuleResult) -> None:
    emit(f"----- {result.name} -----")
    for line in result.log_path.read_text(errors="replace").splitlines():
        emit(f"| {line}")
    emit(f"----- end {result.name} -----")


def print_logs(results: list[ModuleResult], verbose: bool) -> None:
    for result in sorted(results, key=lambda r: r.name):
        if verbose or not result.ok:
            print_log(result)


def print_slowest(results: list[ModuleResult], count: int) -> None:
    if count <= 0 or not results:
        return
    emit("slowest modules:")
    for r in sorted(results, key=lambda r: -r.seconds)[:count]:
        emit(f"  {r.seconds:8.1f}s  {r.evaluation.tests:5d} tests  {r.name}")


def verdict_line(failures: int, errors: int, skipped: int) -> str:
    if not failures and not errors:
        return f"OK (skipped={skipped})" if skipped else "OK"
    if failures:
        return f"FAILED (failures={failures}, errors={errors})"
    return f"FAILED (errors={errors})"


def print_aggregate(findings: list[Finding], tests: int, skipped: int, wall: float) -> None:
    failures = sum(1 for f in findings if f.kind == "failure")
    errors = sum(1 for f in findings if f.kind == "error")
    emit(f"Ran {tests} tests in {wall:.3f}s")
    emit()
    emit(verdict_line(failures, errors, skipped))


def budget_findings(args: argparse.Namespace, results: list[ModuleResult], wall: float) -> list[Finding]:
    """The budget compares the sum of per-module run times; only a full default run is judged."""
    if args.budget_sec <= 0:
        return []
    if not cache_allowed(args):
        emit(
            f"budget: skipped (a -k or non-default --pattern run does not cover every module), limit {args.budget_sec}s"
        )
        return []
    total = sum(r.seconds for r in results)
    if total <= args.budget_sec:
        emit(f"budget: {total:.0f}s of {args.budget_sec}s")
        return []
    slow = sorted(results, key=lambda r: -r.seconds)[:SLOWEST_IN_BUDGET_LINE]
    names = ", ".join(f"{r.name} {r.seconds:.0f}s" for r in slow)
    line = (
        f"FAILED scripts-check budget: {total:.0f}s > {args.budget_sec}s (wall {wall:.0f}s, {args.workers} workers, "
        f"cpu psi avg10 start={psi_text(args.psi_start)} end={psi_text(args.psi_end)}); slowest: {names}"
    )
    return [Finding("error", line)]


def finish_run(results: list[ModuleResult], args: argparse.Namespace, wall: float, run_dir: Path) -> int:
    args.psi_end = read_psi()
    findings = [f for r in results for f in r.evaluation.findings]
    tests = sum(r.evaluation.tests for r in results)
    skipped = sum(r.evaluation.skipped for r in results)
    if args.k and tests == 0:
        findings += [Finding("error", f"FAILED no tests matched -k {args.k}")]
    save_durations(results, args)
    print_logs(results, args.verbose)
    print_slowest(results, args.slowest)
    budget = budget_findings(args, results, wall)
    args.budget_over = bool(budget)
    findings += budget
    for f in findings:
        emit(f.line)
    rc = 1 if findings else 0
    end_line(args, rc, wall, results, run_dir)
    record_history(args, results, findings, rc, wall, "pass" if rc == 0 else "fail")
    print_aggregate(findings, tests, skipped, wall)
    if rc == 0:
        shutil.rmtree(run_dir, ignore_errors=True)
    return rc


def end_line(args: argparse.Namespace, rc: int, wall: float, results: list[ModuleResult], run_dir: Path) -> None:
    total = sum(r.seconds for r in results)
    kept = f" run dir kept: {run_dir}" if rc != 0 else ""
    emit(
        f"unittest-parallel end: rc={rc} wall={wall:.1f}s module-sum={total:.1f}s cpu-psi-avg10={psi_text(args.psi_end)}{kept}"
    )


# --- history record ---------------------------------------------------------------------------------------------


def git_output(start_dir: Path, *git_args: str) -> str | None:
    """stdout of `git -C start_dir ...`, or None on any failure or a timeout."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(start_dir), *git_args], capture_output=True, text=True, timeout=GIT_TIMEOUT_SEC
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def module_record(result: ModuleResult) -> dict:
    return {"s": round(result.seconds, 3), "tests": result.evaluation.tests, "rc": result.rc, "status": result.status}


def build_record(
    args: argparse.Namespace, results: list[ModuleResult], findings: list[Finding], rc: int, wall: float, result: str
) -> dict:
    now = time.time()
    status = git_output(args.start_dir, "status", "--porcelain", "--untracked-files=no")
    sha = git_output(args.start_dir, "rev-parse", "HEAD")
    return {
        "schema": unittest_history.SCHEMA,
        "ts": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "epoch": int(now),
        "host": socket.gethostname(),
        "source": "runner",
        "scope": "full" if cache_allowed(args) else "subset",
        "pattern": args.pattern,
        "k": args.k or None,
        "sha": sha.strip() if sha else "unknown",
        "dirty": None if status is None else bool(status.strip()),
        "result": result,
        "rc": rc,
        "tests": sum(r.evaluation.tests for r in results),
        "failures": sum(1 for f in findings if f.kind == "failure"),
        "errors": sum(1 for f in findings if f.kind == "error"),
        "skipped": sum(r.evaluation.skipped for r in results),
        "wall_s": round(wall, 3),
        "sum_s": round(sum(r.seconds for r in results), 3),
        "workers": args.workers,
        "workers_reason": args.workers_reason,
        "psi_start": args.psi_start,
        "psi_end": args.psi_end,
        "budget_s": args.budget_sec,
        "budget_over": args.budget_over,
        "modules": {r.name + ".py": module_record(r) for r in results},
    }


def record_history(
    args: argparse.Namespace, results: list[ModuleResult], findings: list[Finding], rc: int, wall: float, result: str
) -> None:
    """Append this run's history line; never changes the run's rc or verdict, and logs one line on failure."""
    path = unittest_history.history_path()
    try:
        reason = unittest_history.append_records(path, [build_record(args, results, findings, rc, wall, result)])
    except Exception as exc:  # noqa: BLE001 - a history failure must never change the run's verdict
        reason = f"{type(exc).__name__}: {exc}"
    if reason:
        emit(f"history: not recorded ({reason})")


# --- CLI ------------------------------------------------------------------------------------------------------


def workers_arg(text: str) -> int | str:
    if text == "auto":
        return "auto"
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--workers takes 1..{MAX_WORKERS} or auto, got {text!r}") from None
    if not 1 <= value <= MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"--workers takes 1..{MAX_WORKERS} or auto, got {value}")
    return value


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value}")
    return value


def non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer >= 0, got {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"expected an integer >= 0, got {value}")
    return value


def default_start_dir() -> Path:
    """The stronghold tests dir; UNITTEST_PARALLEL_DEFAULT_DIR is a test hook that stands in for it."""
    override = os.environ.get(DEFAULT_DIR_ENV)
    return Path(override).resolve() if override else Path(__file__).resolve().parent.parent / "tests"


def build_parser() -> argparse.ArgumentParser:
    default_dir = default_start_dir()
    p = argparse.ArgumentParser(prog="unittest_parallel.py", description=__doc__.splitlines()[0])
    p.add_argument("--start-dir", type=Path, default=default_dir)
    p.add_argument("--pattern", default=DEFAULT_PATTERN)
    p.add_argument("-k", default="", metavar="SUBSTR")
    p.add_argument("--workers", type=workers_arg, default="auto")
    p.add_argument("--module-timeout", type=positive_int, default=DEFAULT_TIMEOUT, metavar="SEC")
    p.add_argument("--budget-sec", type=non_negative_int, default=0, metavar="SEC")
    p.add_argument("--slowest", type=non_negative_int, default=DEFAULT_SLOWEST, metavar="N")
    p.add_argument("--verbose", action="store_true")
    return p


class UsageError(Exception):
    """Bad option or environment value; main prints it and exits 2."""


def psi_path() -> Path:
    return Path(os.environ.get(PSI_ENV) or DEFAULT_PSI_FILE)


def read_psi() -> float | None:
    """CPU pressure `some avg10`, or None when the file is unreadable or unparsable."""
    try:
        text = psi_path().read_text()
    except OSError:
        return None
    found = PSI_RE.search(text)
    return float(found.group(1)) if found else None


def psi_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def workers_for_psi(psi: float | None) -> int:
    """Unreadable pressure fails toward the conservative count."""
    if psi is None:
        return PSI_FALLBACK_WORKERS
    for limit, count in PSI_BANDS:
        if psi < limit:
            return count
    return PSI_FALLBACK_WORKERS


def env_workers() -> int | None:
    text = os.environ.get(WORKERS_ENV, "").strip()
    if not text:
        return None
    try:
        return workers_arg(text)  # type: ignore[return-value]
    except argparse.ArgumentTypeError as exc:
        raise UsageError(f"{WORKERS_ENV}: {exc}") from None


def resolve_workers(args: argparse.Namespace, psi: float | None) -> str:
    """Set args.workers to a count; returns the rule that chose it (cli/env/auto) for the start line."""
    if args.workers != "auto":
        return "cli"
    from_env = env_workers()
    if from_env is not None and from_env != "auto":
        args.workers = from_env
        return f"env {WORKERS_ENV}"
    cap = max(1, (os.cpu_count() or 2) // 2)
    chosen = workers_for_psi(psi)
    args.workers = max(1, min(chosen, cap))
    return f"auto: psi avg10 {psi_text(psi)} -> {chosen}, cap cpu_count//2={cap}"


# --- durations cache and budget ---------------------------------------------------------------------------------


def durations_path() -> Path:
    override = os.environ.get(DURATIONS_ENV)
    if override:
        return Path(override)
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "stronghold-tests" / "durations.json"


def load_durations() -> dict[str, float]:
    """Cached module times; a missing, unreadable or corrupt file yields {} (one log line when corrupt)."""
    path = durations_path()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        emit(f"unittest-parallel warn: ignoring durations cache {path}: {exc}")
        return {}
    if not isinstance(raw, dict):
        emit(f"unittest-parallel warn: ignoring durations cache {path}: not a JSON object")
        return {}
    return {k: float(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, (int, float))}


def cache_allowed(args: argparse.Namespace) -> bool:
    """Only a full default-pattern run of the default tests dir may touch the cache; a subset run never does."""
    return not args.k and args.pattern == DEFAULT_PATTERN and Path(args.start_dir).resolve() == default_start_dir()


def save_durations(results: list[ModuleResult], args: argparse.Namespace) -> None:
    if not cache_allowed(args):
        return
    passed = {r.name + ".py": round(r.seconds, 3) for r in results if r.ok}
    if not passed:
        return
    path = durations_path()
    merged = dict(args.durations)
    merged.update(passed)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(merged, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except OSError as exc:
        emit(f"unittest-parallel warn: could not write durations cache {path}: {exc}")


def remove_stale_run_dirs() -> None:
    now = time.time()
    for path in Path(tempfile.gettempdir()).glob(f"{RUN_DIR_PREFIX}*"):
        try:
            if path.is_dir() and now - path.stat().st_mtime > STALE_RUN_DIR_SEC:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def discover(args: argparse.Namespace) -> list[Path]:
    return sorted(p for p in Path(args.start_dir).glob(args.pattern) if p.is_file())


def no_modules(args: argparse.Namespace, wall: float) -> int:
    emit(f"FAILED no test modules match {args.pattern} in {args.start_dir}")
    finding = Finding("error", "")
    record_history(args, [], [finding], 1, wall, "fail")
    print_aggregate([finding], 0, 0, wall)
    return 1


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    t0 = time.monotonic()
    args.psi_start = read_psi()
    args.psi_end = None
    args.budget_over = False
    try:
        reason = resolve_workers(args, args.psi_start)
    except UsageError as exc:
        print(f"unittest_parallel.py: error: {exc}", file=sys.stderr)
        return 2
    args.workers_reason = reason.split(":")[0].split()[0]
    modules = discover(args)
    if not modules:
        return no_modules(args, time.monotonic() - t0)
    remove_stale_run_dirs()
    args.durations = load_durations()
    run_dir = Path(tempfile.mkdtemp(prefix=RUN_DIR_PREFIX))
    signal.signal(signal.SIGTERM, record_signal)
    signal.signal(signal.SIGINT, record_signal)
    emit(
        f"unittest-parallel start: {time.strftime('%Y-%m-%d %H:%M:%S')} modules={len(modules)} "
        f"workers={args.workers} ({reason}) cpu-psi-avg10={psi_text(args.psi_start)} "
        f"module-timeout={args.module_timeout}s run-dir={run_dir}"
    )
    results, signum = run_all(modules, args, run_dir)
    wall = time.monotonic() - t0
    if signum:
        emit(f"unittest-parallel end: interrupted by signal {signum} after {wall:.1f}s run dir kept: {run_dir}")
        args.psi_end = read_psi()
        record_history(args, results, [], 128 + signum, wall, "interrupted")
        return 128 + signum
    return finish_run(results, args, wall, run_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
