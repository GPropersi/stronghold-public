#!/usr/bin/env python3
"""Stop what runs inside a directory (a worktree about to be removed, or a stage that has ended).

    wt_stop.py stop <dir> [--session ID] [--unattended] [--live-sessions IDS] [--keep-stack]
                          [--wait SECONDS] [--dry-run] [--json]

Finds every same-user process whose cwd is <dir> or below (a deleted <dir> too) and every waiting or running hostq job
whose cwd or command names a path at or below <dir> (or that owns a found process), asks each to stop with TERM (jobs
through `hostq.sh cancel`), waits up to --wait seconds and reports what would not stop. Never KILL. Nothing is
signalled when a kept process is a Claude process or a tmux (or cannot be judged), and with --unattended also when it holds a
terminal, descends from a Claude process, or belongs to a live session's job.

Result JSON: {"dir", "result": clear|stopped|refused|stuck|error, "jobs": [...], "procs": [...], "duration_ms"}
(plus "reason" for refused/error and "dry_run"). Exit: 0 clear/stopped | 1 error | 2 usage | 3 stuck | 4 refused.
Every run logs start/end (rc, duration) and one line per item to ~/.local/state/hostq/wt-stop.log (1 MB, 2 kept).

Test seams, honoured only with STAGE_CHAIN_TEST=1 and a scratch STAGE_CHAIN_STATE_DIR (stage_result.seam_env):
WT_STOP_HOSTQ (hostq.sh path), WT_STOP_LOG (log file), WT_STOP_CGROUP (a file of `<pid> <cgroup text>` lines that
replaces reading /proc/<pid>/cgroup; pids and signals stay real).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = LIB_DIR.parent
sys.path.insert(0, str(LIB_DIR))

import stage_result  # noqa: E402

EXIT = {"clear": 0, "stopped": 0, "error": 1, "stuck": 3, "refused": 4}
DEFAULT_WAIT = 20.0
POLL = 0.5
UNREADABLE_RETRIES = 3
UNREADABLE_PAUSE = 0.02
LOG_MAX_BYTES = 1024 * 1024
STATUS_TIMEOUT = 60
MIN_DIR_DEPTH = 3  # `/`, `/home` or `/home/me` as the target would take in every process the user has
UNIT_RE = re.compile(r"hostq-([0-9]+-[0-9]+)\.service")
SESSION_VAR = "CLAUDE_CODE_SESSION_ID"
JOB_VAR = "HOSTQ_JOB_ID"
ACTIVE = ("waiting", "running")
CANCELLABLE = ACTIVE + ("cancelled",)
NAME_CHARS = r"\w.~-"  # a path component continues with these; a match must not be followed or preceded by one


class ScanError(Exception):
    """/proc or the hostq queue could not be read: the answer is `error`, never `clear`."""


@dataclass
class Proc:
    pid: int
    ppid: int
    tty: int
    start: str
    cwd: str | None
    exe: str | None
    argv: list[str] | None
    env: dict[str, str] | None  # only the two variables this helper reads; None when the environ is unreadable
    job: str | None


@dataclass
class Job:
    id: str
    label: str
    state: str
    cwd: str
    cmd: str
    session: str
    mode: str


@dataclass
class Plan:
    """What the scan found, split into the part this run may touch (kept) and the rest."""

    jobs: list[Job] = field(default_factory=list)
    procs: list[Proc] = field(default_factory=list)
    keep_stack: bool = False
    reasons: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------------- seams and logging

def hostq_path() -> str:
    return stage_result.seam_env("WT_STOP_HOSTQ") or str(SCRIPTS_DIR / "hostq.sh")


def log_path() -> Path:
    seam = stage_result.seam_env("WT_STOP_LOG")
    return Path(seam) if seam else Path.home() / ".local" / "state" / "hostq" / "wt-stop.log"


def cgroup_seam() -> dict[int, str] | None:
    path = stage_result.seam_env("WT_STOP_CGROUP")
    if not path:
        return None
    table: dict[int, str] = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return table
    for line in lines:
        pid, _, text = line.partition(" ")
        if pid.isdigit():
            table[int(pid)] = table.get(int(pid), "") + text + "\n"
    return table


def rotate_log(path: Path) -> None:
    try:
        if path.stat().st_size <= LOG_MAX_BYTES:
            return
        older = path.with_name(path.name + ".1")
        if older.exists():
            os.replace(older, path.with_name(path.name + ".2"))
        os.replace(path, older)
    except OSError:
        return


def log(message: str) -> None:
    path = log_path()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate_log(path)
        with path.open("a") as handle:
            handle.write(f"{stamp} wt-stop pid={os.getpid()} {message}\n")
    except OSError as exc:
        print(f"wt-stop: cannot write the log {path}: {exc}", file=sys.stderr)


# ----------------------------------------------------------------------------- reading /proc

def read_stat(pid: int) -> tuple[str, int, int, str] | None:
    """(state, ppid, tty_nr, starttime) of a pid, None when it is gone or unreadable."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        fields = text.rsplit(")", 1)[1].split()
        return fields[0], int(fields[1]), int(fields[4]), fields[19]
    except (OSError, IndexError, ValueError):
        return None


def read_environ(pid: int) -> dict[str, str] | None:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    wanted: dict[str, str] = {}
    for item in raw.split(b"\0"):
        name, _, value = item.partition(b"=")
        if name in (SESSION_VAR.encode(), JOB_VAR.encode()):
            wanted[name.decode()] = value.decode("utf-8", "replace")
    return wanted


def read_cmdline(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    return parts or None


def read_cwd(pid: int) -> tuple[str | None, bool]:
    """(cwd without a ` (deleted)` suffix, permission-denied)."""
    try:
        target = os.readlink(f"/proc/{pid}/cwd")
    except PermissionError:
        return None, True
    except OSError:
        return None, False
    return (target[: -len(" (deleted)")] if target.endswith(" (deleted)") else target), False


def read_job_unit(pid: int, seam: dict[int, str] | None) -> str | None:
    if seam is not None:
        text = seam.get(pid, "")
    else:
        try:
            text = Path(f"/proc/{pid}/cgroup").read_text()
        except OSError:
            return None
    found = UNIT_RE.search(text)
    return found.group(1) if found else None


def read_proc(pid: int, seam: dict[int, str] | None) -> tuple[Proc | None, bool]:
    """(the process, cwd-was-denied). None for another user's, a gone or a zombie process."""
    try:
        if os.stat(f"/proc/{pid}").st_uid != os.getuid():
            return None, False
    except OSError:
        return None, False
    stat = read_stat(pid)
    if stat is None or stat[0] in ("Z", "X"):
        return None, False
    cwd, denied = read_cwd(pid)
    try:
        exe: str | None = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        exe = None
    env = read_environ(pid)
    argv = read_cmdline(pid)
    for _ in range(UNREADABLE_RETRIES if exe is None or argv is None else 0):
        again = read_stat(pid)
        if again is None or again[0] in ("Z", "X"):
            return None, False  # it exited while being read: skipped, not an unjudgeable process
        time.sleep(UNREADABLE_PAUSE)  # a process mid-exec has no readable command line for a moment
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = None
        argv = read_cmdline(pid)
        if exe is not None and argv is not None:
            break
    job = (env or {}).get(JOB_VAR) or read_job_unit(pid, seam)
    return Proc(pid, stat[1], stat[2], stat[3], cwd, exe, argv, env, job or None), denied


def scan_procs() -> list[Proc]:
    """Every live same-user process; a cwd that is permission-denied cannot be placed and is logged, not an error."""
    try:
        names = os.listdir("/proc")
    except OSError as exc:
        raise ScanError(f"cannot list /proc: {exc}") from exc
    seam = cgroup_seam()
    procs: list[Proc] = []
    for name in names:
        if not name.isdigit():
            continue
        proc, denied = read_proc(int(name), seam)
        if denied:
            log(f"skip pid={name}: cwd not readable (permission denied)")
        if proc is not None:
            procs.append(proc)
    return procs


def ancestry() -> set[int]:
    """This process and every ancestor."""
    chain: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in chain:
        chain.add(pid)
        stat = read_stat(pid)
        if stat is None:
            break
        pid = stat[1]
    return chain


# ----------------------------------------------------------------------------- the hostq queue

def query_jobs(*flags: str) -> list[Job]:
    try:
        done = subprocess.run([hostq_path(), "status", "--json", "--cmd", *flags], capture_output=True, timeout=STATUS_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScanError(f"hostq.sh status failed: {exc}") from exc
    if done.returncode != 0:
        raise ScanError(f"hostq.sh status exited {done.returncode}")
    try:
        data = json.loads(done.stdout.decode("utf-8", "replace"))
        return [
            Job(str(row["id"]), str(row.get("label", "")), str(row.get("state", "")), str(row.get("cwd") or ""),
                str(row.get("cmd") or ""), str(row.get("session") or ""), str(row.get("mode") or ""))
            for row in data["jobs"]
        ]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ScanError(f"hostq.sh status gave unreadable output: {exc}") from exc


def load_jobs(procs: list[Proc]) -> list[Job]:
    """The waiting and running jobs, plus every job (a cancelled or finished one too) that still has a live process.
    The leftovers are asked for by id: `status --all` lists the newest HOSTQ_STATUS_RECENT finished jobs and costs a
    few forks per job, which is minutes on a queue of ~1800 retained jobs."""
    jobs = query_jobs()
    known = {job.id for job in jobs}
    leftovers = sorted({p.job for p in procs if p.job and p.job not in known})
    if leftovers:
        jobs += query_jobs(*[arg for job_id in leftovers for arg in ("--id", job_id)])
    return jobs


# ----------------------------------------------------------------------------- matching

def inside(path: str | None, targets: list[str]) -> bool:
    """Is `path` a target or below one (a component boundary: `<dir>-2` is not inside `<dir>`)."""
    if not path:
        return False
    return any(path == target or path.startswith(target.rstrip("/") + "/") for target in targets)


def names_path(text: str, targets: list[str]) -> bool:
    """Does a command text name a path at or below a target (ending on a component boundary)."""
    for target in targets:
        # `/x<dir>/f` names another path: the dir's absolute path must start a component too
        pattern = rf"(?<![/{NAME_CHARS}])" + re.escape(target.rstrip("/")) + rf"(?![{NAME_CHARS}])"
        if re.search(pattern, text):
            return True
    return False


def claude_reason(proc: Proc) -> str | None:
    """Why this process counts as a Claude process (or cannot be judged), None when it is not one."""
    if proc.exe is None or proc.argv is None:
        return f"pid {proc.pid} cannot be judged (exe or command line unreadable)"
    argv0 = proc.argv[0]
    if "claude/versions/" in proc.exe or os.path.basename(argv0) == "claude" or argv0.startswith("claude "):
        session = (proc.env or {}).get(SESSION_VAR) or "unknown"
        return f"pid {proc.pid} is a Claude process (session {session})"
    return None


def tmux_reason(proc: Proc) -> str | None:
    """Why this process counts as a tmux (server or client), None when it is not one; the same predicate as hostq.sh
    `env_protected`. A tmux server outlives its job and may hold a user's panes, so it is never signalled."""
    if proc.exe is None or proc.argv is None:
        return None  # claude_reason already reports an unreadable process
    argv0 = os.path.basename(proc.argv[0])
    if proc.exe.endswith(("/tmux", "/tmux (deleted)")) or argv0 == "tmux" or argv0.startswith("tmux:"):
        return f"pid {proc.pid} is a tmux process"
    return None


def claude_ancestor(proc: Proc, by_pid: dict[int, Proc]) -> int | None:
    """The pid of the nearest Claude process above `proc` (judged on what is readable), None when there is none."""
    seen: set[int] = set()
    parent = proc.ppid
    while parent > 1 and parent not in seen:
        seen.add(parent)
        ancestor = by_pid.get(parent)
        if ancestor is None:  # another user's process, or gone: the walk ends
            return None
        if ancestor.exe is not None and ancestor.argv is not None and claude_reason(ancestor):
            return ancestor.pid
        parent = ancestor.ppid
    return None


def targets_of(directory: str) -> list[str]:
    absolute = os.path.abspath(directory)
    real = os.path.realpath(directory)
    return [absolute] if real == absolute else [absolute, real]


# ----------------------------------------------------------------------------- planning

def find(targets: list[str], procs: list[Proc], jobs: list[Job], excluded: set[int]) -> tuple[list[Job], list[Proc]]:
    """The jobs and processes working inside the targets, before the session and refusal rules."""
    own_job = os.environ.get(JOB_VAR) or None
    candidates = [p for p in procs if p.pid not in excluded and not (own_job and p.job == own_job)]
    by_job: dict[str, list[Proc]] = {}
    for proc in candidates:
        if proc.job:
            by_job.setdefault(proc.job, []).append(proc)
    found = [p for p in candidates if inside(p.cwd, targets)]
    owner_ids = {p.job for p in found if p.job}
    matched: list[Job] = []
    for job in jobs:
        if job.id == own_job:
            continue
        if job.state not in ACTIVE and not by_job.get(job.id):
            continue  # a finished job with nothing left running
        if inside(job.cwd, targets) or names_path(job.cmd, targets) or job.id in owner_ids:
            matched.append(job)
    matched_ids = {job.id for job in matched}
    chosen = {p.pid: p for p in found}
    for job_id in matched_ids:
        for proc in by_job.get(job_id, []):
            chosen[proc.pid] = proc
    return matched, list(chosen.values())


def is_excluded_exe(proc: Proc, names: list[str]) -> bool:
    """Is this process one of the shared helpers the caller asked never to signal (`--exclude-exe`, matched on the
    executable's or the command's base name)? Dropped before the refusal rules, so it neither refuses nor is signalled."""
    if not names:
        return False
    exe = os.path.basename((proc.exe or "").removesuffix(" (deleted)"))
    return exe in names or comm_of(proc) in names


def plan_for(opts: argparse.Namespace, targets: list[str]) -> Plan:
    procs = scan_procs()
    jobs = load_jobs(procs)
    by_pid = {p.pid: p for p in procs}
    skipped = {p.pid for p in procs if is_excluded_exe(p, opts.exclude_exe)}
    matched, found = find(targets, procs, jobs, ancestry() | skipped)
    plan = Plan()
    live = set(opts.live_sessions or [])
    if opts.session:
        plan.jobs = [job for job in matched if job.session == opts.session]
        kept_ids = {job.id for job in plan.jobs}
        plan.procs = [p for p in found if p.job in kept_ids or (p.env or {}).get(SESSION_VAR) == opts.session]
        others = [job.session for job in matched if job not in plan.jobs]
        others += [(p.env or {}).get(SESSION_VAR, "") for p in found if p not in plan.procs]
        plan.keep_stack = opts.keep_stack or any(s and s != opts.session and s in live for s in others)
    else:
        plan.jobs, plan.procs = matched, found
        plan.keep_stack = opts.keep_stack
    plan.reasons = refusals(opts, plan, by_pid)
    return plan


def refusals(opts: argparse.Namespace, plan: Plan, by_pid: dict[int, Proc]) -> list[str]:
    """Why nothing may be signalled; empty when the kept jobs and processes can be stopped."""
    reasons: list[str] = []
    for proc in plan.procs:
        reason = claude_reason(proc) or tmux_reason(proc)
        if reason:
            reasons.append(reason)
        if not opts.unattended:
            continue
        if proc.tty:
            reasons.append(f"pid {proc.pid} holds a terminal")
        ancestor = claude_ancestor(proc, by_pid)
        if ancestor is not None:
            reasons.append(f"pid {proc.pid} descends from Claude process {ancestor}")
    if opts.unattended:
        for job in plan.jobs:
            if opts.live_sessions is None:
                reasons.append(f"job {job.id} may belong to a live session (no --live-sessions given)")
            elif job.session in opts.live_sessions:
                reasons.append(f"job {job.id} belongs to live session {job.session}")
            elif job.state in ACTIVE and not job.session:
                reasons.append(f"job {job.id} is {job.state} and its session is unknown")
    return reasons


# ----------------------------------------------------------------------------- stopping

def alive(pid: int, start: str) -> bool:
    stat = read_stat(pid)
    return stat is not None and stat[0] not in ("Z", "X") and stat[3] == start


def term(proc: Proc) -> str:
    if not alive(proc.pid, proc.start):
        return "gone"
    try:
        os.kill(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return "gone"
    except OSError as exc:
        log(f"TERM pid={proc.pid} failed: {exc}")
        return "stuck"
    return "signalled"


def cancel_targets(plan: Plan) -> list[Job]:
    """The jobs `hostq.sh cancel` can act on; a finished job (done, lost, timeout) is a no-op there, so its leftover
    processes get the plain guarded TERM instead."""
    return [job for job in plan.jobs if job.state in CANCELLABLE]


def start_cancels(plan: Plan, wait: float) -> list[tuple[Job, subprocess.Popen | None]]:
    env = {**os.environ, "HOSTQ_CANCEL_WAIT": str(max(1, math.ceil(wait)))}
    if plan.keep_stack:
        env["HOSTQ_NO_STACK_STOP"] = "1"
    started: list[tuple[Job, subprocess.Popen | None]] = []
    for job in cancel_targets(plan):
        try:
            proc = subprocess.Popen([hostq_path(), "cancel", job.id], env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
        except OSError as exc:
            log(f"job {job.id}: cannot run hostq.sh cancel: {exc}")
            proc = None
        started.append((job, proc))
    return started


def finish_cancels(started: list[tuple[Job, subprocess.Popen | None]], wait: float) -> dict[str, str]:
    outcomes: dict[str, str] = {}
    for job, proc in started:
        if proc is None:
            outcomes[job.id] = "stuck"
            continue
        try:
            out, err = proc.communicate(timeout=wait + 10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            outcomes[job.id] = "stuck"
            log(f"job {job.id}: hostq.sh cancel did not return in {wait + 10:g}s")
            continue
        outcomes[job.id] = "cancelled" if proc.returncode == 0 else "stuck"
        log(f"job {job.id} label={job.label!r} cancel rc={proc.returncode} {(err or out).strip()[:200]!r}")
    return outcomes


def job_survivors(job_ids: set[str]) -> set[str]:
    """The jobs among `job_ids` that still have a live process."""
    if not job_ids:
        return set()
    return {p.job for p in scan_procs() if p.job in job_ids}


def stop(plan: Plan, wait: float) -> tuple[list[dict], list[dict]]:
    """Signal the kept jobs and processes, wait, and return the (jobs, procs) outcome rows."""
    started = start_cancels(plan, wait)
    job_ids = {job.id for job in cancel_targets(plan)}
    own = [p for p in plan.procs if p.job not in job_ids]
    outcome = {p.pid: term(p) for p in own}
    all_job_ids = {job.id for job in plan.jobs}
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not any(alive(p.pid, p.start) for p in own) and not job_survivors(all_job_ids):
            break
        time.sleep(POLL)
    cancels = finish_cancels(started, wait)
    left = job_survivors(all_job_ids)
    job_rows = [{"id": j.id, "label": j.label,
                 "outcome": "stopped" if (j.id not in job_ids or cancels.get(j.id) == "cancelled")
                 and j.id not in left else "stuck"}
                for j in plan.jobs]
    proc_rows = []
    for proc in own:
        state = outcome[proc.pid]
        if state == "signalled":
            state = "stuck" if alive(proc.pid, proc.start) else "stopped"
        proc_rows.append({"pid": proc.pid, "comm": comm_of(proc), "outcome": state})
    return job_rows, proc_rows


def comm_of(proc: Proc) -> str:
    return os.path.basename(proc.argv[0]) if proc.argv else ""


# ----------------------------------------------------------------------------- command

def result_for(opts: argparse.Namespace) -> dict:
    started = time.monotonic()
    result: dict = {"dir": opts.dir, "result": "clear", "jobs": [], "procs": [], "duration_ms": 0}
    try:
        plan = plan_for(opts, targets_of(opts.dir))
        if plan.reasons:
            result.update(result="refused", reason="; ".join(plan.reasons))
        elif opts.dry_run:
            result["jobs"] = [{"id": j.id, "label": j.label, "outcome": "would-stop"} for j in plan.jobs]
            job_ids = {j.id for j in plan.jobs}
            result["procs"] = [{"pid": p.pid, "comm": comm_of(p), "outcome": "would-stop"} for p in plan.procs
                               if p.job not in job_ids]
            result["dry_run"] = True
            result["result"] = "stopped" if plan.jobs or plan.procs else "clear"
        elif plan.jobs or plan.procs:
            result["jobs"], result["procs"] = stop(plan, opts.wait)
            rows = result["jobs"] + result["procs"]
            result["result"] = "stuck" if any(row["outcome"] == "stuck" for row in rows) else "stopped"
    except ScanError as exc:
        result.update(result="error", reason=str(exc))
    result["duration_ms"] = int((time.monotonic() - started) * 1000)
    return result


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="wt_stop.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    stop_cmd = sub.add_parser("stop", help="stop what runs inside a directory")
    stop_cmd.add_argument("dir")
    stop_cmd.add_argument("--session", default="")
    stop_cmd.add_argument("--unattended", action="store_true")
    stop_cmd.add_argument("--live-sessions", default=None, help="comma-separated ids; empty means none are live")
    stop_cmd.add_argument("--exclude-exe", action="append", default=[], metavar="NAME",
                          help="never signal a process with this executable name (repeatable)")
    stop_cmd.add_argument("--keep-stack", action="store_true")
    stop_cmd.add_argument("--wait", type=float, default=DEFAULT_WAIT)
    stop_cmd.add_argument("--dry-run", action="store_true")
    stop_cmd.add_argument("--json", action="store_true")
    opts = parser.parse_args(argv)
    if len([part for part in os.path.abspath(opts.dir).split("/") if part]) < MIN_DIR_DEPTH:
        parser.error(f"refusing a directory this shallow (it would match nearly everything): {opts.dir!r}")
    if opts.live_sessions is not None:
        opts.live_sessions = [s for s in re.split(r"[,\s]+", opts.live_sessions) if s]
    return opts


def main(argv: list[str]) -> int:
    opts = parse_args(argv)
    log(f"start dir={opts.dir} session={opts.session or '-'} unattended={opts.unattended} wait={opts.wait:g} "
        f"live_sessions={'-' if opts.live_sessions is None else ','.join(opts.live_sessions)} dry_run={opts.dry_run}")
    result = result_for(opts)
    code = EXIT[result["result"]]
    for row in result["jobs"]:
        log(f"job {row['id']} label={row['label']!r} outcome={row['outcome']}")
    for row in result["procs"]:
        log(f"proc {row['pid']} comm={row['comm']!r} outcome={row['outcome']}")
    log(f"end dir={opts.dir} result={result['result']} rc={code} duration_ms={result['duration_ms']}"
        f"{' reason=' + result['reason'] if result.get('reason') else ''}")
    if opts.json:
        print(json.dumps(result))
    else:
        print(f"wt-stop: {result['dir']}: {result['result']}{' (' + result['reason'] + ')' if result.get('reason') else ''}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
