#!/usr/bin/env python3
"""What the stage chain reads from the machine: pids, boot id, memory, capacity, and the classification of a session.

Everything here is read-only. `STAGE_CHAIN_PROC_DIR` (honored only with STAGE_CHAIN_TEST=1 and a scratch STAGE_CHAIN_STATE_DIR) replaces `/proc`, so tests
step a session through "alive", "gone" and "rebooted" without touching a real process.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import stage_result

RECHECK_SECONDS = 15  # a vanished pid is looked at again this much later (the supervisor may respawn the session)
MIN_AVAILABLE_KB = 3 * 1024 * 1024  # 3 GB of MemAvailable
MAX_LIVE_SESSIONS = 15  # idle ones count too; the user wants no limit once the host has 64 GB (2026-12-27)
WT_TIMEOUT = 20
PLAIN_COUNT = re.compile(r"[0-9]{1,18}")  # a cgroup counter: ASCII digits only (no sign, spaces, underscores)
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def proc_dir() -> Path:
    value = stage_result.seam_env("STAGE_CHAIN_PROC_DIR")
    return Path(value) if value else Path("/proc")


def boot_id() -> str | None:
    try:
        text = (proc_dir() / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
    except OSError:
        return None
    return text or None


def pid_alive(pid: object) -> bool:
    """True only for a positive integer pid whose /proc entry exists. A missing, bool or odd value is not alive."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        return (proc_dir() / str(pid)).exists()
    except OSError:
        return False


def pid_start(pid: object) -> int | None:
    """The process start time in clock ticks since boot (field 22 of /proc/<pid>/stat), which tells a process from a
    later one that got the same number. None when it cannot be read. The command name (field 2) can hold spaces and
    brackets, so the fields are counted from the LAST closing bracket."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        text = (proc_dir() / str(pid) / "stat").read_text()
        rest = text[text.rindex(")") + 1:].split()
        return int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


def boot_time() -> int | None:
    """The boot time in epoch seconds (`btime` in /proc/stat); None when unreadable."""
    try:
        for line in (proc_dir() / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


NO_PID_GRACE = 300  # a session with no pid is dead only when its launch or resume is older than this (a new one reads pid null)


def entry_predates_boot(entry: dict) -> bool:
    """True when the listing's own start time is before this boot: no process of that session can exist, so a `working`
    state with no pid is a leftover of a reboot, not a session that is only just starting."""
    started, booted = entry.get("startedAt"), boot_time()
    if not isinstance(started, int) or isinstance(started, bool) or booted is None or not 0 < started < 10 ** 14:
        return False
    return started / 1000 < booted - 5


def dead_session(entry: dict, now: int, first_seen: object, launched_at: object) -> bool:
    """THE dead-session rule (split gate, `is_live`, `live_duplicate`, `_activity`), for a chain session listed
    `blocked` or `working`. A dead pid is dead at once. With no pid it is dead only when it predates the boot, or when
    it read that way already at `first_seen` (at least RECHECK_SECONDS ago) and its launch or resume (`launched_at`) is
    older than NO_PID_GRACE. A malformed pid, an unknown time or any doubt is not dead (a starting session is never
    stopped, ignored or duplicated)."""
    if entry.get("state") not in ("working", "blocked"):
        return False
    pid = entry.get("pid")
    if pid is not None:
        return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and not pid_alive(pid)
    if entry_predates_boot(entry):
        return True
    ints = all(isinstance(v, int) and not isinstance(v, bool) for v in (now, first_seen, launched_at))
    return ints and now - first_seen >= RECHECK_SECONDS and now - launched_at >= NO_PID_GRACE


def mem_available_kb() -> int | None:
    try:
        for line in (proc_dir() / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def claude_slice_dir() -> Path:
    """The cgroup directory of `claude.slice` (path pattern as in hostq.sh GOV_PROTECT_PSI); `STAGE_CHAIN_CGROUP_DIR`
    replaces it under the test seams."""
    value = stage_result.seam_env("STAGE_CHAIN_CGROUP_DIR")
    if value:
        return Path(value)
    uid = os.getuid()
    return Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/claude.slice")


def read_claude_slice() -> dict | None:
    """`{"current": bytes, "high": cumulative soft-limit hits}` from `memory.current` and the `high` line of `memory.events`,
    or None when either is missing, unreadable or not a plain non-negative integer."""
    base = claude_slice_dir()
    try:
        current_text = (base / "memory.current").read_text().strip()
        high_text = None
        for line in (base / "memory.events").read_text().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "high":
                high_text = parts[1]
    except OSError:
        return None
    if high_text is None or not PLAIN_COUNT.fullmatch(current_text) or not PLAIN_COUNT.fullmatch(high_text):
        return None
    current, high = int(current_text), int(high_text)
    return {"current": current, "high": high}


# ----------------------------------------------------------------------------- capacity

def suites_ceiling_ok(data: object) -> bool | None:
    """True when the repo has no suites ceiling ("n/a") or one above 0; False for 0; None when unreadable."""
    if not isinstance(data, dict) or "suites_ceiling" not in data:
        return None
    value = data["suites_ceiling"]
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value > 0
    return True if value == "n/a" else None


def repo_capacity(repo_dir: Path) -> bool | None:
    """`wt-capacity.sh <repo-dir> --json`: suites_ceiling above 0 where the repo has one. None when it cannot be read."""
    script = Path(__file__).resolve().parents[1] / "wt-capacity.sh"
    if not script.is_file() or shutil.which("bash") is None:
        return None
    try:
        proc = subprocess.run([str(script), str(repo_dir), "--json"], capture_output=True, text=True,
                              timeout=WT_TIMEOUT, check=False, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            return None
        return suites_ceiling_ok(json.loads(proc.stdout))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def measure_capacity(listing: list[dict] | None, repo_dir: Path | None, repo_ok: bool | None = None) -> bool | None:
    """True only when memory, the live-session count and the repo ceiling all clear; False when one is known to fail;
    None when something needed could not be measured (the state machine reads None as "not enough")."""
    available = mem_available_kb()
    if available is not None and available < MIN_AVAILABLE_KB:
        return False
    if listing is not None and sum(1 for entry in listing if pid_alive(entry.get("pid"))) >= MAX_LIVE_SESSIONS:
        return False
    if repo_dir is not None:
        repo_ok = repo_capacity(repo_dir) if repo_ok is None else repo_ok
        if repo_ok is False:
            return False
    else:
        repo_ok = True
    if available is None or listing is None or repo_ok is None:
        return None
    return True


LOGIN_ERRORS = ("authentication_failed",)  # the `error` of a conversation entry written when the login expired


def login_expired(transcript_last: object) -> bool:
    """True only when the last complete conversation entry (`transcript_info()["last"]`) carries a login error."""
    return isinstance(transcript_last, dict) and transcript_last.get("error") in LOGIN_ERRORS


# ----------------------------------------------------------------------------- session classification

def _fresh_watch(session_id: str) -> dict:
    return {"session_id": session_id, "lost_since": None, "last_alive_boot": None, "waiting_seen": None,
            "finished_at": None, "stop_kind": None, "pid": None, "pid_start": None, "bound_boot": None, "epoch": 0,
            "odd_since": None}


def classify_session(session_id: str, entry: dict | None, watch: object, now: int, boot: str | None,
                     epoch: int = 0) -> tuple[dict | None, dict]:
    """(observation for the state machine or None, new watch) for one chain session.

    `state` alone is never trusted: busy or waiting needs a live pid, and that pid must still be the one seen alive
    before. The watch binds the pid, its start time (/proc/<pid>/stat) and the boot id the first time the session is
    seen alive; `epoch` (how many launches and resumes the chain has made) starts a new binding after a resume.
      - same pid, different start time: the number was reused by another process       -> `unknown`
      - bound in an earlier boot, a pid listed now: it cannot be told from a stranger   -> `unknown`
      - new pid in the same boot: the supervisor respawned the host                     -> followed
      - listed working, pid gone, last alive in an earlier boot: a reboot took it       -> `stopped-reboot`
      - listed working, pid gone otherwise: waits RECHECK_SECONDS, then `vanished`
    A `stopped` session is saved as `stopped-user` when first seen in the boot it was last alive in (or never seen
    alive); seen first after a reboot it is `stopped-unclear` (the user or the reboot, nobody can tell): the user
    decides and it is never resumed automatically. The saved kind never changes afterwards.
    Claude keeps the label `blocked` after the user answers in the session's own chat, so `blocked` with status `busy`
    is busy. Any other combination is `unknown` with its raw labels and the time it was first seen (`since`): the state
    machine gives it time, it may be a passing one."""
    w = _fresh_watch(session_id)
    if isinstance(watch, dict) and watch.get("session_id") == session_id:
        w.update({k: watch.get(k) for k in w if k in watch})
    if w["epoch"] != epoch:
        # a new launch or resume: bind afresh, and forget the earlier loss (else a resumed session that dies before it
        # is seen alive would look like "an older session" and the chain would hang silently)
        w.update(pid=None, pid_start=None, bound_boot=None, epoch=epoch, lost_since=None, stop_kind=None,
                 finished_at=None, last_alive_boot=None, odd_since=None)
    odd_since, w["odd_since"] = w["odd_since"], None  # only an odd reading right after another one keeps the time

    def rebooted(maybe: bool = False) -> bool:
        """A reboot since the session was last seen alive: certain, or (`maybe`) possible when the boot is unknown."""
        if not w["last_alive_boot"]:
            return False
        return (not boot) if maybe and not boot else bool(boot) and w["last_alive_boot"] != boot

    def odd() -> tuple[dict | None, dict]:
        w["odd_since"] = odd_since if isinstance(odd_since, int) else now
        labels = f"state={state} status={status} waitingFor={'set' if entry.get('waitingFor') else 'none'}"
        return {"kind": "unknown", "since": w["odd_since"], "labels": labels}, w

    def lost(kind: str) -> tuple[dict | None, dict]:
        if not isinstance(w["lost_since"], int):
            w["lost_since"] = now
        if kind == "vanished" and now - w["lost_since"] < RECHECK_SECONDS:
            return None, w
        return {"kind": kind, "lost_at": w["lost_since"], "waiting_seen": w["waiting_seen"]}, w

    if entry is None:
        return lost("vanished")
    state, status = entry.get("state"), entry.get("status")
    if state in ("working", "blocked"):
        pid = entry.get("pid")
        if not pid_alive(pid):
            return lost("stopped-reboot" if rebooted() else "vanished")
        started = pid_start(pid)
        if w["pid"] is not None and w["bound_boot"] and (not boot or w["bound_boot"] != boot):
            return {"kind": "unknown", "why": "the computer rebooted since this session was last seen alive, and the "
                                              f"listed pid {pid} cannot be told from another process"}, w
        if w["pid"] == pid and w["pid_start"] is not None and started is not None and started != w["pid_start"]:
            return {"kind": "unknown", "why": f"pid {pid} now belongs to a different process than the session's"}, w
        w["pid"], w["pid_start"], w["bound_boot"] = pid, started, boot
        w["lost_since"], w["stop_kind"], w["finished_at"], w["last_alive_boot"] = None, None, None, boot
        if state == "blocked" and (status == "waiting" or entry.get("waitingFor")):
            w["waiting_seen"] = True
            return {"kind": "waiting", "waiting_seen": True, "idle": False}, w
        if ((state == "working" and status != "waiting") or status == "busy") and not entry.get("waitingFor"):
            w["waiting_seen"] = False
            # `working` + status `idle` is idle only once quiet for CLOSE_AFTER_WORKING: the machine reads `quiet_idle`
            # with the session's `progress_at` (the label can stay behind); a busy one never is
            return {"kind": "busy", "waiting_seen": False, "idle": False,
                    "quiet_idle": state == "working" and status == "idle"}, w
        result, w = odd()
        if result is not None and state == "blocked" and status != "busy" and not entry.get("waitingFor"):
            result["idle"] = True  # a stopped-for-the-user label with nothing awaited: free to be resumed
        return result, w
    if state == "done":
        if not isinstance(w["finished_at"], int):
            w["finished_at"] = now
        return {"kind": "finished", "finished_at": w["finished_at"], "idle": True}, w
    if state == "failed":
        return lost("failed")
    if state == "stopped":
        if w["stop_kind"] is None:
            w["stop_kind"] = "stopped-unclear" if rebooted(maybe=True) else "stopped-user"
        return lost(w["stop_kind"])
    return odd()
