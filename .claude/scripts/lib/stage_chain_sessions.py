#!/usr/bin/env python3
"""The session adapter: the only code that may run `claude`. The state machine sees only this interface.

The caller cannot choose a session id: `launch` returns the 8-character id `claude --bg` printed, and the full
`sessionId` is resolved later from `list()`. Contract and probes: plans/stronghold/open/skill-stage-chaining/research/
bg-session-probes.md.

Error rule (the callers depend on it):
  * `LaunchRefused` means it is CERTAIN nothing was started or touched: bad arguments, no `claude` binary, the process
    could not even be spawned, a precondition read failed before the call. Only this frees the launch for another try.
  * Any other exception (`AdapterError`, `LaunchUnknown`, anything unexpected) means the call MAY have started or
    changed a session: a timeout, a non-zero exit, output that could not be read. The caller keeps its intent.
"""

from __future__ import annotations

import contextlib
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import stage_chain
import stage_chain_background as background
import stage_chain_limit as limit_reader
import stage_chain_userturn as userturn
import stage_chain_world as world
import stage_result

LAUNCH_TIMEOUT = 60
CALL_TIMEOUT = 20
MAX_OUTPUT = 65536
MAX_LIST_OUTPUT = 8 * 1024 * 1024  # `agents --json --all` keeps every historical session
# Claude Code blocks a background session's Edit/Write in the main checkout until it moves into a worktree, and the
# stages write plans and reviews to ~/code itself. The user allowed this for chain sessions only (2026-12-27), so it
# travels with the launch and is in no settings file. It is the only setting a launch may carry.
OPUS, SONNET = "claude-opus-5-5[1m]", "claude-sonnet-5-5[1m]"
STAGE_MODELS = {"plan-creator": OPUS, "plan-reviewer": OPUS, "run-plan": SONNET, "git-push": SONNET, "split-pr": SONNET,
                "pr-review-fixer": SONNET, "after-merge": SONNET}  # the user's choice (2026-12-27): create and review on Opus, the rest on Sonnet
LAUNCH_SETTINGS = '{"worktree": {"bgIsolation": "none"}}'
RESUMABLE_STATES = ("stopped", "failed", "done", "working", "blocked")  # working/blocked only with a dead pid
BACKGROUNDED = re.compile(r"backgrounded\s*[·.]\s*([0-9a-f]{8})\b")
COPY_NOTE = re.compile(r"started a copy|keeps its own saved options", re.IGNORECASE)
# The id `claude --resume` prints after a copy ("... so this started a copy as 4b5db929."): 8 hex characters or a full uuid.
COPY_ID = re.compile(r"\bcopy as ([0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?)(?![0-9a-zA-Z-])")
RESUME_LOG_CHARS = 500  # how much of a resume call's output the log keeps, rc 0 included
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
SHORT_ID = re.compile(r"^[0-9a-f]{8}$")
FORBIDDEN_ARGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--permission-mode",
                  "bypassPermissions", "--settings", "--setting-sources")
# Per-session identity the caller's own Claude session carries. Everything else is passed on untouched: a supervisor
# that `claude --bg` starts hands ITS environment to every later session, including the user's own (probes of
# 2026-12-27), so a reduced environment here would silently shrink the user's sessions.
ENV_DROP = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
            "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_MESSAGING_SOCKET",
            "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_EFFORT", "CLAUDE_PID",
            "CLAUDE_JOB_DIR", "AI_AGENT")
ENV_DROP_PREFIXES = ("STAGE_CHAIN_", "STAGE_RESULT_")  # the chain's own seams and any old marker never ride along
# Claude's per-session variables are many and change by version (session ids, access tokens, spawn and bridge info), so
# every `CLAUDE_CODE_*` name is dropped except the user's own configuration, which a launched session needs.
ENV_CLAUDE_PREFIX = "CLAUDE_CODE_"
ENV_CLAUDE_KEEP_PREFIXES = ("CLAUDE_CODE_USE_", "CLAUDE_CODE_DISABLE_", "CLAUDE_CODE_OAUTH_", "CLAUDE_CODE_SKIP_",
                            "CLAUDE_CODE_MAX_", "CLAUDE_CODE_API_KEY_")


class LaunchRefused(Exception):
    """Certain: nothing was started or changed."""


class LaunchCalledOff(LaunchRefused):
    """A precondition that held when the launch was decided no longer holds (the session turned busy, is open in a
    terminal, its background work could not be read...). Raised BEFORE anything was stopped or resumed: the launch is
    called off without a failure, never counted toward the breaker."""


class StoppedNotResumed(LaunchCalledOff):
    """A session this call stopped was not resumed: its process did not exit in time, it did not read stopped in time, the
    sessions could not be listed, or the tick's deadline hit. Nothing was resumed, so nothing failed: the caller keeps a
    "stopped by the chain for a resume" marker (`exit_wait`) and asks for the same resume again on a later tick."""


class AdapterError(Exception):
    """The call may have had an effect (or failed in a way that cannot be told); the outcome is unknown."""


class ResumeCopied(AdapterError):
    """`claude --resume` started a copy twice (the original was resumed by neither call). Every copy whose id was read was
    stopped; `short_ids` names them."""

    def __init__(self, short_ids: list[str]) -> None:
        super().__init__("claude --resume started a copy of the session twice; both copies were stopped: "
                         + ", ".join(short_ids))
        self.short_ids = list(short_ids)


class LaunchUnknown(AdapterError):
    """A launch that may have started a session. `short_id` is the id `claude` printed, when it got that far."""

    def __init__(self, message: str, short_id: str | None = None) -> None:
        super().__init__(message)
        self.short_id = short_id


class Sessions(Protocol):
    def list(self, timeout: float | None = None) -> list[dict]:
        """Every session `claude agents --json --all` reports: {sessionId, id, kind, state, pid, status, waitingFor,
        name}. Raises when the output cannot be read; never returns a guess. `timeout` (seconds) replaces the usual call
        timeout for this call; None keeps it."""

    def prepare(self, refresh: bool = False) -> None:
        """Build and keep the login environment now (up to 20 s; `refresh` builds it again); LaunchRefused when it cannot be built."""

    def attach_command(self, short_id: str) -> tuple[list[str], dict]:
        """(argv, env) of `claude attach <short id>` for a caller that spawns it in a terminal."""

    def launch(self, name: str, cwd: str, prompt: str, model: str | None = None) -> str:
        """Start a background session; returns its printed 8-character id."""

    def resume(self, session_id: str, prompt: str) -> None:
        """`claude --resume <sessionId> --bg "<prompt>"`: prompt only, no other flag."""

    def resume_once(self, session_id: str, prompt: str) -> str:
        """One resume call, its output text returned (a copy's note included): what `resume_handling_copies` runs, once or twice."""

    def stop(self, session_id: str) -> None:
        """`claude stop <id>`; the conversation is kept. A session that is not listed is already gone: no error."""

    def continue_session(self, session_id: str, prompt: str, deadline: float | None = None) -> None:
        """Ask an IDLE background session (no live work) to check again: stop it, wait until it reads stopped, resume it.
        Re-reads everything itself (see `continue_session`). `LaunchCalledOff` before any stop when it is no longer idle;
        `LaunchRefused` after a stop that was not followed by a resume; an `AdapterError` from the resume is not wrapped."""

    def progress_at(self, session_id: str, extra: tuple | list = ()) -> float | None:
        """Newest mtime across the session's transcript, subagent files and the `extra` paths (hostq output); None when
        unknown."""

    def transcript_info(self, session_id: str) -> dict:
        """{"found": True|False|None, "last": {"type", "error"}|None}: whether the conversation file exists (None: could
        not be told) and, of its last complete entry, only its type and its error field (never message text)."""

    def background_work(self, session_id: str) -> dict:
        """{"found": True|None, "live": int, "kinds": [str], "oldest_at": float|None}: the background jobs and helper
        agents the session started that have not reported an end yet. `found` None means unknown (unreadable file, bad
        id, a read that could not finish): callers then behave as they did before this fact existed. Counts, kinds and
        a start time only; never message text or tool output."""

    def first_prompt(self, session_id: str) -> str | None:
        """The first user message of the session (masked, one line, at most PROMPT_CHARS), or None when it cannot be
        read. The agents listing carries no prompt, so this is how a session is matched to a plan."""

    def user_prompts(self, session_id: str) -> list[str] | None:
        """The user prompts found in the first and the last PROMPT bytes of the conversation file (masked, one line
        each, bounded in size, count and read time), [] when none, None when the file cannot be read in time."""

    def user_turn_at(self, session_id: str, after: int) -> int | None:
        """The epoch second of the newest prompt the user typed (or AskUserQuestion answer they gave) in this session after
        it ended a turn that came at or after `after`; None when there is none or when it cannot be told (unreadable file,
        a bad id, an entry that cannot be classified): unsure is never a user turn. Tool results, meta and injected
        entries, task notifications, compaction summaries, subagent messages and chain-sent prompts never count."""


ENDED_STATES = ("stopped", "failed", "done")  # the non-working members of RESUMABLE_STATES
LIVE_CHECKED_STATES = ("working", "blocked")  # RESUMABLE_STATES members that count as ended only with a dead pid


def session_ended(listing: list | None, session_id: str) -> bool | None:
    """Is the session with this full id listed as ended? True: listed, in a resumable ended state (or working/blocked on a
    dead pid) and no live pid. False: listed and live (a live pid). None for everything else (listing unreadable, entry
    absent, odd or unknown state): nothing is concluded, so a caller never resumes on a guess. Judged from the entry
    alone (no `classify_session`: that needs the chain's saved watch, boot id and epoch)."""
    if not isinstance(listing, list) or not isinstance(session_id, str) or not session_id:
        return None
    entries = [s for s in listing if isinstance(s, dict) and s.get("sessionId") == session_id]
    if not entries:
        return None
    if any(world.pid_alive(s.get("pid")) for s in entries):  # any live entry: the session is running
        return False
    return True if all(_entry_ended(s) for s in entries) else None


def _entry_ended(entry: dict) -> bool:
    """One listing entry with no live pid: in an ended state, or working/blocked on a dead (present) pid."""
    state = entry.get("state")
    if state in LIVE_CHECKED_STATES:  # a working/blocked entry with no pid at all may be just starting: not concluded
        return isinstance(entry.get("pid"), int) and not isinstance(entry.get("pid"), bool)
    return state in ENDED_STATES


def listed_gone(entry: dict) -> bool:
    """A session the watcher counts as gone (`stage_chain_cli._close_one`): stopped, or done with no process."""
    return entry.get("state") == "stopped" or (entry.get("state") == "done" and entry.get("pid") is None)


def waiting_session_gone(chain: dict, listing: list | None) -> bool | None:
    """`session_ended` for the session a chain stopped by its stage's question is waiting on; None when it waits on none."""
    waiting = stage_chain.waiting_session(chain)
    return None if waiting is None else session_ended(listing, waiting[1])


STOP_WAIT = 10.0  # seconds a stopped session gets to read stopped before nothing is resumed
STOP_POLL = 2.0
EXIT_WAIT = 15.0  # seconds a stopped session's process gets to leave /proc before nothing is resumed (a copy's too)
EXIT_POLL = 0.5
SETTLE_DELAY = 3.0  # the wait after a stop when the listing showed no pid (probe 2026-12-30: research/resume-probe.md)


def idle_entry(entry: dict, quiet: bool = False) -> bool:
    """A listed live session that is waiting for nothing: not busy, not waiting, no `waitingFor`, and labelled `blocked` or
    `done`, or (`quiet`: its transcript has been silent for CLOSE_AFTER_WORKING) `working` with status `idle`.
    Authoritative: `stage_chain._owned_session_idle` and `stage_chain.session_idle` mirror it, and
    `IdleRuleAgreementTests` fails when they drift."""
    if entry.get("status") in ("busy", "waiting") or entry.get("waitingFor"):
        return False
    return entry.get("state") in ("blocked", "done") or (quiet and entry.get("state") == "working" and entry.get("status") == "idle")


def quiet_working(adapter: Sessions, entry: dict, now: float | None = None, extra: tuple | list = ()) -> bool:
    """Has a session labelled `working` with status `idle` been quiet (`progress_at`) for CLOSE_AFTER_WORKING? Unknown: no.
    `now` (default the wall clock) is the time silence is measured against; `extra` are more paths whose writes count
    as progress (hostq job output)."""
    if entry.get("state") != "working" or entry.get("status") != "idle":
        return False
    try:
        progress = adapter.progress_at(entry["sessionId"], extra) if extra else adapter.progress_at(entry["sessionId"])
    except Exception:  # noqa: BLE001 - unknown progress is never quiet
        return False
    return isinstance(progress, (int, float)) and not isinstance(progress, bool) \
        and (time.time() if now is None else now) - progress >= stage_chain.CLOSE_AFTER_WORKING


def _listed_pid(entry: dict) -> int | None:
    pid = entry.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def _read_idle(adapter: Sessions, session_id: str) -> tuple[dict | None, int | None]:
    """(entry, pid): the one listed entry of `session_id` when it is a live, idle background session with no live
    background work (`found` True and `live` 0; `found` None is unknown, never idle), and the pid the listing showed
    (read before any stop; None when it showed none). The entry is None for a session with no live pid. Raises
    `LaunchCalledOff` for every reading that no longer permits a stop: this is the last guard before `claude stop`."""
    try:
        listed = adapter.list()
    except Exception as exc:  # noqa: BLE001 - nothing was touched yet
        raise LaunchCalledOff(f"sessions could not be listed ({type(exc).__name__})") from exc
    entries = [e for e in listed if isinstance(e, dict) and e.get("sessionId") == session_id]
    if not entries:
        raise LaunchRefused("session is not listed; nothing to resume")  # a resume would refuse it too: a failure, not a race
    if len(entries) != 1:
        raise LaunchCalledOff("the session is listed more than once")
    entry = entries[0]
    pid = _listed_pid(entry)
    if not world.pid_alive(entry.get("pid")):
        return None, pid  # nothing runs: a plain resume (which re-checks the state itself)
    if entry.get("kind") != "background":
        raise LaunchCalledOff("the session is open in a terminal, not a background session")
    if not idle_entry(entry, quiet_working(adapter, entry)):
        raise LaunchCalledOff("the session is working or waiting on a question")
    try:
        work = adapter.background_work(session_id)
    except Exception as exc:  # noqa: BLE001
        raise LaunchCalledOff(f"its background work could not be read ({type(exc).__name__})") from exc
    if not isinstance(work, dict) or work.get("found") is not True:
        raise LaunchCalledOff("its background work could not be read")
    if work.get("live") != 0:
        raise LaunchCalledOff("the session has live background work")
    return entry, pid


def wait_for_exit(pid: int | None, deadline: float | None = None, wait: float | None = None, poll: float | None = None,
                  settle: float | None = None, alive: Callable[[object], bool] = world.pid_alive) -> str | None:
    """Wait until the process `pid` (read from the listing before the stop) has left /proc, bounded by `wait` and never
    past `deadline`. With no pid known (the listing showed none) the wait is the fixed `settle` delay. Returns None when
    the process is gone, else why it is not. The defaults are EXIT_WAIT, EXIT_POLL and SETTLE_DELAY, read at call time."""
    wait = EXIT_WAIT if wait is None else wait
    poll = EXIT_POLL if poll is None else poll
    settle = SETTLE_DELAY if settle is None else settle
    limit = time.monotonic() + (wait if pid is not None else settle)
    if deadline is not None:
        limit = min(limit, deadline)
    if pid is None:
        pause = limit - time.monotonic()
        if pause > 0:
            time.sleep(pause)
        if deadline is not None and time.monotonic() >= deadline:
            return "the tick's time ran out while the stopped session settled"
        return None
    while alive(pid):
        if time.monotonic() + poll > limit:
            return f"the stopped session's process {pid} did not exit in time"
        time.sleep(poll)
    return None


def _wait_until_stopped(adapter: Sessions, session_id: str, deadline: float | None, wait: float, poll: float,
                        error_type: type[Exception], what: str) -> None:
    """Poll the listing until the stopped session reads ended (or is no longer listed), for at most `wait` seconds and
    never past `deadline`. A listing that cannot be read, or a session that does not read stopped in time, raises
    `error_type` with `what` (what happened to the session so far) in the message."""
    limit = time.monotonic() + wait
    if deadline is not None:
        limit = min(limit, deadline)
    while True:
        try:
            listed = adapter.list()
            ended = session_ended(listed, session_id) is True \
                or not any(isinstance(e, dict) and e.get("sessionId") == session_id for e in listed)
        except Exception as exc:  # noqa: BLE001
            raise error_type(f"{what}: the sessions could not be listed ({type(exc).__name__})") from exc
        if ended:
            return
        if time.monotonic() + poll > limit:
            raise error_type(f"{what}: it did not read stopped in time")
        time.sleep(poll)


def continue_session(adapter: Sessions, session_id: str, prompt: str, deadline: float | None = None,
                     wait: float = STOP_WAIT, poll: float = STOP_POLL, exit_wait: float | None = None,
                     exit_poll: float | None = None, settle: float | None = None, alive: Callable[[object], bool] = world.pid_alive) -> None:
    """Ask an idle background session to check again. It re-reads the listing and the background work itself and trusts
    nothing decided earlier. A live idle session with no live work is stopped, given `wait` seconds to read stopped
    (never past `deadline`), then until the pid the listing showed before the stop has left /proc (`exit_wait`; a fixed
    `settle` delay when the listing showed none), then resumed; a session with no live pid is resumed as it is.
      precondition no longer holds -> LaunchCalledOff, before any stop (nothing changed);
      stop failed -> LaunchRefused (nothing was resumed);
      did not read stopped in time, the process did not exit in time, the sessions could not be listed after the stop, or
        the deadline hit after the stop -> StoppedNotResumed (a LaunchCalledOff: stopped by this call, never resumed, so a
        later tick asks for the same resume again);
      `resume` refused for certain -> LaunchRefused as it is; any other `resume` error propagates (it MAY have started)."""
    entry, pid = _read_idle(adapter, session_id)
    if entry is not None:
        if deadline is not None and time.monotonic() >= deadline:
            raise LaunchCalledOff("too little of this tick is left to stop and resume the session")
        try:
            adapter.stop(session_id)
        except Exception as exc:  # noqa: BLE001 - a failed stop resumes nothing
            raise LaunchRefused(f"the session could not be stopped, nothing was resumed ({type(exc).__name__}: {exc})") from exc
        _wait_until_stopped(adapter, session_id, deadline, wait, poll, StoppedNotResumed,
                            "the session was stopped but not resumed")
        gone = wait_for_exit(pid, deadline, exit_wait, exit_poll, settle, alive)
        if gone is not None:
            raise StoppedNotResumed(f"the session was stopped but not resumed: {gone}")
    adapter.resume(session_id, prompt)


def stop_idle(adapter: Sessions, session_id: str, deadline: float | None = None, wait: float = STOP_WAIT,
              poll: float = STOP_POLL, exit_wait: float | None = None, exit_poll: float | None = None,
              settle: float | None = None, alive: Callable[[object], bool] = world.pid_alive) -> None:
    """Stop one idle chain session before a repair starts a fresh one (never resumed). The same last guard as
    `continue_session` (`_read_idle`): a live session that is not idle, is in a terminal, has live background work or
    cannot be read is never stopped (LaunchCalledOff, nothing changed). A session with no live process, or one that is no
    longer listed, is already stopped. A stop that fails is a LaunchRefused; one that does not read stopped, or whose process
    does not leave /proc, in time is a LaunchCalledOff (a later tick asks again)."""
    try:
        entry, pid = _read_idle(adapter, session_id)
    except LaunchCalledOff:
        raise  # the guard says no (a race, not a failure): nothing is stopped, the caller tries again later
    except LaunchRefused:
        return  # no longer listed: nothing runs
    if entry is None:
        return
    if deadline is not None and time.monotonic() >= deadline:
        raise LaunchCalledOff("too little of this tick is left to stop the old session")
    try:
        adapter.stop(session_id)
    except Exception as exc:  # noqa: BLE001
        raise LaunchRefused(f"the old session could not be stopped, nothing was started ({type(exc).__name__}: {exc})") from exc
    _wait_until_stopped(adapter, session_id, deadline, wait, poll, LaunchCalledOff, "the old session was stopped")
    gone = wait_for_exit(pid, deadline, exit_wait, exit_poll, settle, alive)
    if gone is not None:
        raise LaunchCalledOff(f"the old session was stopped but did not exit: {gone}")


def stop_copy(adapter: Sessions, short_id: str, wait: float | None = None, poll: float | None = None,
              alive: Callable[[object], bool] = world.pid_alive) -> None:
    """Stop the copy `claude --resume` started (its id read from the call's output) and wait until its process is gone.
    A copy that is not listed is already gone. Any failure raises `AdapterError` naming the copy: its state is unknown."""
    wait = EXIT_WAIT if wait is None else wait
    poll = EXIT_POLL if poll is None else poll
    try:
        before = [e for e in adapter.list() if isinstance(e, dict) and str(e.get("sessionId", "")).startswith(short_id[:8])]
        pids = [pid for pid in (_listed_pid(e) for e in before) if pid is not None]
        adapter.stop(short_id)
    except Exception as exc:  # noqa: BLE001
        raise AdapterError(f"the copy {short_id} could not be stopped ({type(exc).__name__}: {exc})") from exc
    limit = time.monotonic() + wait
    while any(alive(pid) for pid in pids):
        if time.monotonic() + poll > limit:
            raise AdapterError(f"the copy {short_id} was stopped but its process did not exit in time")
        time.sleep(poll)


def resume_handling_copies(adapter: Sessions, session_id: str, prompt: str, wait: float | None = None,
                           poll: float | None = None, alive: Callable[[object], bool] = world.pid_alive) -> None:
    """Run `adapter.resume_once(session_id, prompt)` (one resume; returns its output text) and handle a copy. A copy whose id is printed is stopped, its
    exit awaited, and the original resumed once more; a second copy is stopped too and raises `ResumeCopied`. A copy note
    with no parseable id raises `AdapterError` and stops nothing (an id is never guessed)."""
    copied: list[str] = []
    for _attempt in range(2):
        text = adapter.resume_once(session_id, prompt)
        if not COPY_NOTE.search(text):
            return
        ids = sorted(set(COPY_ID.findall(text)))
        if len(ids) != 1:
            raise AdapterError("claude --resume started a copy of the session instead of continuing it "
                               "(its id could not be read, so nothing was stopped)")
        copied.append(ids[0])
        stop_copy(adapter, ids[0], wait, poll, alive)
    raise ResumeCopied(copied)


def timeout_for(default: int) -> float:
    value = stage_result.seam_env("STAGE_CHAIN_TIMEOUT_TENTHS")
    return int(value) / 10 if value and value.isdigit() and int(value) > 0 else float(default)


def resolve_claude() -> str | None:
    """The `claude` binary. Under the test seams only STAGE_CHAIN_CLAUDE counts: a test that forgot it gets None
    instead of the real binary."""
    if stage_result.test_mode():
        return stage_result.seam_env("STAGE_CHAIN_CLAUDE") or None
    home = Path.home() / ".local" / "bin" / "claude"
    if home.is_file() and os.access(home, os.X_OK):
        return str(home)
    return shutil.which("claude")


def slice_prefix() -> list[str]:
    """The `systemd-run --scope` words that put one `claude` call in claude.slice. A call may start the supervisor, and
    the supervisor and every session it spawns stay in the cgroup it was started in: launched from cron that was
    cron.service, outside claude.slice's budget and the governor's view (4.1G there on 2026-12-28). The unit is
    claude-*, never run-* (the leak watcher and hostq's sweep read run-*.scope as queued work). Under the test seams only
    STAGE_CHAIN_SYSTEMD_RUN counts; without systemd-run the call runs unwrapped."""
    if stage_result.test_mode():
        binary = stage_result.seam_env("STAGE_CHAIN_SYSTEMD_RUN") or None
    else:
        binary = shutil.which("systemd-run")
    if not binary:
        return []
    return [binary, "--user", "--scope", "--quiet", "--collect", "--slice=claude.slice",
            f"--unit=claude-bg-{time.time_ns()}", "--"]


def clean_env() -> dict:
    """The environment of a `claude` call: the caller's own, minus its session identity (ENV_DROP) and the chain's
    seams. Values are never logged."""
    env = {key: value for key, value in os.environ.items()
           if key not in ENV_DROP and not key.startswith(ENV_DROP_PREFIXES)
           and (not key.startswith(ENV_CLAUDE_PREFIX) or key.startswith(ENV_CLAUDE_KEEP_PREFIXES))}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


# ----------------------------------------------------------------------------- the environment of a launch
#
# `claude --bg` starts a supervisor on demand, and every later session (the user's own too) inherits the SUPERVISOR's
# environment, not its launcher's (probes 2026-12-27). Started from cron, which has almost no environment, that would
# leave the user's sessions without their tools. So every `claude` call gets an environment built here, at call time,
# from the user's login shell. Values are never written anywhere: only counts and missing NAMES are logged.

# What a normal login starts from on this OS (/etc/environment); the shell startup files only add to it.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/usr/local/games:/snap/bin"
LOGIN_TIMEOUT = 20  # seconds for the login shell; it has no terminal, so a prompt in a startup file must not hang it
LOGIN_ENV_MAX = 2000  # variables
LOGIN_OUTPUT_MAX = 1024 * 1024
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Shell housekeeping that says nothing about the user's environment.
ENV_SKIP = frozenset(("_", "SHLVL", "PWD", "OLDPWD"))
LOGIN_FLAGS = {"zsh": ("-l", "-i", "-c"), "bash": ("-l", "-i", "-c"), "sh": ("-l", "-c"), "dash": ("-l", "-c")}
REQUIRED_NAMES = ("HOME", "PATH")
SSH_SOCKETS = ("openssh_agent", "keyring/ssh", "gnupg/S.gpg-agent.ssh")  # under XDG_RUNTIME_DIR, first existing socket


class LoginEnvError(Exception):
    """The environment could not be built or is not good enough: nothing may be launched."""


def login_shell() -> str:
    """The user's login shell from the password database. Cron sets SHELL to /bin/sh, so $SHELL cannot be trusted."""
    seam = stage_result.seam_env("STAGE_CHAIN_LOGIN_SHELL") if stage_result.test_mode() else None
    if seam:
        return seam
    try:
        shell = pwd.getpwuid(os.getuid()).pw_shell
    except (KeyError, OSError) as exc:
        raise LoginEnvError(f"cannot read the login shell ({type(exc).__name__})") from exc
    return shell


def runtime_defaults(env: dict, run_root: str = "/run/user") -> dict:
    """XDG_RUNTIME_DIR, DBUS_SESSION_BUS_ADDRESS and SSH_AUTH_SOCK where `env` lacks them and the file they name exists.
    A value already in `env` is never replaced."""
    found: dict = {}
    runtime = env.get("XDG_RUNTIME_DIR")
    if not runtime:
        candidate = Path(run_root) / str(os.getuid())
        if candidate.is_dir():
            runtime = found["XDG_RUNTIME_DIR"] = str(candidate)
    if runtime and not env.get("DBUS_SESSION_BUS_ADDRESS") and (Path(runtime) / "bus").exists():
        found["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    if runtime and not env.get("SSH_AUTH_SOCK"):
        for name in SSH_SOCKETS:
            sock = Path(runtime) / name
            if sock.is_socket():
                found["SSH_AUTH_SOCK"] = str(sock)
                break
    return found


def parse_login_output(raw: bytes, nonce: str) -> dict:
    """The variables between the two markers of the login shell's stdout. Anything the startup files printed before the
    first marker or after the last is ignored, so it cannot corrupt the result. LoginEnvError when a marker is missing."""
    start, end = f"{nonce}\0".encode(), f"{nonce}-end\0".encode()
    first = raw.find(start)
    last = raw.rfind(end)
    if first < 0 or last < first + len(start):
        raise LoginEnvError("the login shell did not print the environment markers")
    env: dict = {}
    for entry in raw[first + len(start):last].split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if not sep:
            continue
        try:
            key, text = name.decode(), value.decode("utf-8", errors="surrogateescape")
        except UnicodeDecodeError:
            continue
        if ENV_NAME.match(key):
            env[key] = text
    if len(env) > LOGIN_ENV_MAX:
        raise LoginEnvError("the login shell printed an implausible number of variables")
    return env


def drop_name(name: str) -> bool:
    """True for variables that never ride along: the caller's Claude session identity, the chain's own seams and
    shell housekeeping."""
    return name in ENV_SKIP or name in ENV_DROP or name.startswith(ENV_DROP_PREFIXES) \
        or (name.startswith(ENV_CLAUDE_PREFIX) and not name.startswith(ENV_CLAUDE_KEEP_PREFIXES))


def run_login_shell(shell: str, base: dict, timeout: float) -> dict:
    """Run `<shell> -l -i -c 'print marker; env -0; print marker'` with no terminal and no stdin, output into a file
    (never a pipe a background child of a startup file could hold open), in its own session so a timeout kills the
    whole group. Returns the variables it printed."""
    flags = LOGIN_FLAGS.get(Path(shell).name)
    if flags is None or not Path(shell).is_absolute() or not os.access(shell, os.X_OK):
        raise LoginEnvError(f"the login shell is not one that can be read safely (name {Path(shell).name!r})")
    nonce = f"stage-chain-{uuid.uuid4().hex}"
    script = f"printf '%s\\0' {nonce}; command env -0; printf '%s\\0' {nonce}-end"
    with tempfile.TemporaryFile() as sink, tempfile.TemporaryFile() as err_sink:
        try:
            proc = subprocess.Popen([shell, *flags, script], stdin=subprocess.DEVNULL, stdout=sink, stderr=err_sink,
                                    env=base, cwd=base.get("HOME") or "/", start_new_session=True)
        except OSError as exc:
            raise LoginEnvError(f"the login shell could not be started ({type(exc).__name__})") from exc
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            raise LoginEnvError(f"the login shell did not finish in {timeout:g}s") from None
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)  # a background child of a startup file must not outlive the build
        sink.seek(0)
        raw = sink.read(LOGIN_OUTPUT_MAX)
    try:
        return parse_login_output(raw, nonce)
    except LoginEnvError as exc:
        raise LoginEnvError(f"{exc} (rc={rc})") from None


def build_session_env(caller: dict | None = None, timeout: float | None = None) -> tuple[dict, dict]:
    """(environment, facts) for a `claude` call. Facts hold names and counts only, never a value.

    The login shell's variables win; the caller's own fill only names the login shell did not give (so one variable of
    cron's near-empty environment can never replace a better login one); the runtime defaults fill XDG_RUNTIME_DIR,
    DBUS_SESSION_BUS_ADDRESS and SSH_AUTH_SOCK last. LoginEnvError when the shell cannot be read, or the result lacks
    HOME, PATH or a `claude` on that PATH."""
    caller = dict(os.environ if caller is None else caller)
    limit = timeout_for(LOGIN_TIMEOUT) if timeout is None else timeout
    shell = login_shell()
    started = time.monotonic()
    home = caller.get("HOME") or str(Path.home())
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        user = caller.get("USER", "")
    base = {"HOME": home, "SHELL": shell, "PATH": SYSTEM_PATH, **runtime_defaults(caller)}
    if user:
        base.update(USER=user, LOGNAME=user)
    for name in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK", "LANG"):
        if caller.get(name):
            base[name] = caller[name]
    login = {k: v for k, v in run_login_shell(shell, base, limit).items() if not drop_name(k)}
    env = dict(login)
    for name, value in caller.items():
        if name not in env and not drop_name(name) and ENV_NAME.match(name):
            env[name] = value
    for name, value in runtime_defaults(env).items():
        env.setdefault(name, value)
    missing = [name for name in REQUIRED_NAMES if not env.get(name)]
    if missing:
        raise LoginEnvError(f"the built environment lacks {', '.join(missing)}")
    binary = resolve_claude()
    wanted = Path(binary).name if binary else "claude"
    if shutil.which(wanted, path=env["PATH"]) is None:
        raise LoginEnvError(f"no `{wanted}` on the built PATH")
    facts = {"variables": len(env), "from_login": len(login), "seconds": round(time.monotonic() - started, 2),
             "shell": Path(shell).name, "login_names": sorted(login)}  # names only; callers print counts or names
    return env, facts


def stage_model(stage: object) -> str:
    """The model a stage's session is launched on. A stage without one is refused, never run on whatever is the default."""
    model = STAGE_MODELS.get(stage) if isinstance(stage, str) else None
    if model is None:
        raise LaunchRefused(f"no model is set for stage {stage!r}")
    return model


class Outcome:
    def __init__(self, spawned: bool, rc: int | None, text: str, seconds: float, timed_out: bool) -> None:
        self.spawned, self.rc, self.text, self.seconds, self.timed_out = spawned, rc, text, seconds, timed_out


class RealSessions:
    """Runs the real `claude`."""

    def __init__(self, claude: str | None = None, projects_dir: Path | None = None, cache_dir: Path | None = None) -> None:
        self._claude = claude
        self.projects_dir = projects_dir or Path.home() / ".claude" / "projects"
        self.cache_dir = cache_dir  # where background scan state is kept; None: the watcher's state folder
        self.shapes_path: Path | None = None  # the limit-shape record; None: `limit-shapes.jsonl` in the state folder
        self.last_background_bytes = 0
        self.journal: list[dict] = []
        self._env: dict | None = None

    # --- plumbing
    def _call_env(self) -> dict:
        """The environment of every `claude` call, built once per adapter (one tick) from the login shell. Under the
        test seams without STAGE_CHAIN_LOGIN_SHELL it is the old clean_env(), so the existing tests keep their meaning.
        A failure refuses the call (nothing started) and is logged with its reason, never with a value."""
        if self._env is not None:
            return self._env
        if stage_result.test_mode() and not stage_result.seam_env("STAGE_CHAIN_LOGIN_SHELL"):
            self._env = clean_env()
            return self._env
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            env, facts = build_session_env()
        except LoginEnvError as exc:
            reason = stage_result.mask(" ".join(str(exc).split()))[:200]
            self.journal.append({"event": "login-env", "ok": False, "reason": reason})
            print(f"{stamp} stage-chain: login-env FAILED, nothing launched: {reason}", file=sys.stderr)
            raise LaunchRefused(f"the launch environment could not be built: {reason}") from None
        self.journal.append({"event": "login-env", "ok": True, **facts})
        print(f"{stamp} stage-chain: login-env ok variables={facts['variables']} from_login={facts['from_login']} "
              f"dur={facts['seconds']}s shell={facts['shell']}", file=sys.stderr)
        self._env = env
        return env

    def _binary(self) -> str:
        binary = self._claude or resolve_claude()
        if not binary:
            raise LaunchRefused("no claude binary to run (set STAGE_CHAIN_CLAUDE under the test seams)")
        return binary

    def _guard(self, argv: list[str]) -> None:
        for spot, arg in enumerate(argv):
            if arg == "--settings" and argv.count(arg) == 1 and argv[spot + 1:spot + 2] == [LAUNCH_SETTINGS]:
                continue  # the one approved setting, word for word; any other settings text is refused below
            if arg in FORBIDDEN_ARGS or arg.startswith(("--dangerously", "--permission", "--settings=")):
                raise LaunchRefused(f"refused a permission-changing argument: {arg}")

    def _run(self, verb: str, argv: list[str], timeout: float, cwd: str | None = None, env: dict | None = None,
             split_stderr: bool = False) -> Outcome:
        """Run one `claude` call with output going to a file (never a pipe: the supervisor `claude --bg` may start
        inherits the descriptor and would hold a pipe open), a hard timeout, and one log line. `split_stderr` keeps
        warnings out of JSON output (stderr goes to a second file and is only logged when the call fails)."""
        self._guard(argv)
        env = env if env is not None else self._call_env()
        started = time.monotonic()
        text, err_text, rc, spawned, timed_out = "", "", None, False, False
        cap = MAX_LIST_OUTPUT if split_stderr else MAX_OUTPUT
        with tempfile.TemporaryFile() as sink, tempfile.TemporaryFile() as err_sink:
            try:
                proc = subprocess.Popen([*slice_prefix(), *argv], stdin=subprocess.DEVNULL, stdout=sink,
                                        stderr=err_sink if split_stderr else subprocess.STDOUT, cwd=cwd,
                                        env=env, start_new_session=True)
                spawned = True
            except OSError as exc:
                text = f"{type(exc).__name__}: {exc}"
            if spawned:
                try:
                    rc = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                sink.seek(0)
                text = ANSI.sub("", sink.read(cap).decode("utf-8", errors="replace"))
                err_sink.seek(0)
                err_text = ANSI.sub("", err_sink.read(MAX_OUTPUT).decode("utf-8", errors="replace"))
        seconds = round(time.monotonic() - started, 2)
        self._log(verb, rc, seconds, timed_out, (err_text if split_stderr and spawned else "") or text[:2000],
                  keep_output=verb == "resume")
        return Outcome(spawned, rc, text, seconds, timed_out)

    def _log(self, verb: str, rc: int | None, seconds: float, timed_out: bool, text: str, keep_output: bool = False) -> None:
        """`keep_output` (a resume): the call's output is logged masked and cut to RESUME_LOG_CHARS even for rc 0, so a
        copy's id can be traced afterwards."""
        error = stage_result.mask(" ".join(text.split()))[:300] if (rc != 0 or timed_out) else ""
        output = stage_result.mask(" ".join(text.split()))[:RESUME_LOG_CHARS] if keep_output else ""
        entry = {"event": "claude-call", "verb": verb, "rc": rc, "seconds": seconds, "timed_out": timed_out,
                 "error": error}
        if keep_output:
            entry["output"] = output
        self.journal.append(entry)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        shown = f" out={output!r}" if keep_output else ""
        print(f"{stamp} stage-chain: claude {verb} rc={rc} dur={seconds}s timed_out={timed_out} err={error!r}{shown}",
              file=sys.stderr)

    # --- list
    def prepare(self, refresh: bool = False) -> None:
        """Build the login environment now (up to 20 s) and keep it, so a later bounded `list()` or `attach_command()`
        builds nothing. `refresh=True` builds it again (a long-lived caller). A failure is a LaunchRefused with the reason."""
        if refresh:
            self._env = None
        self._call_env()

    def attach_command(self, short_id: str) -> tuple[list[str], dict]:
        """(argv, environment) for `claude attach <short id>`: the slice prefix, the binary seam and the cleaned
        environment are the adapter's. The caller only spawns it in a terminal."""
        if not isinstance(short_id, str) or not NAME.match(short_id):
            raise LaunchRefused("session id is not a plain argument")
        argv = [self._binary(), "attach", short_id]
        self._guard(argv)
        return [*slice_prefix(), *argv], dict(self._call_env())

    def list(self, timeout: float | None = None) -> list[dict]:
        out = self._run("list", [self._binary(), "agents", "--json", "--all"],
                        timeout if timeout is not None else timeout_for(CALL_TIMEOUT), split_stderr=True)
        if not out.spawned or out.timed_out or out.rc != 0:
            raise AdapterError(f"claude agents failed (rc={out.rc}, timed_out={out.timed_out})")
        try:
            data = json.loads(out.text)
        except ValueError as exc:
            raise AdapterError("claude agents printed output that is not JSON") from exc
        if not isinstance(data, list):
            raise AdapterError("claude agents printed JSON that is not a list")
        return [self._entry(item) for item in data if isinstance(item, dict)
                and isinstance(item.get("sessionId"), str) and world.SESSION_ID.match(item["sessionId"])]

    @staticmethod
    def _entry(item: dict) -> dict:
        keys = ("sessionId", "id", "kind", "state", "pid", "status", "waitingFor", "name", "cwd", "startedAt")
        return {key: item.get(key) for key in keys}

    # --- launch
    def launch(self, name: str, cwd: str, prompt: str, model: str | None = None) -> str:
        if not isinstance(name, str) or not NAME.match(name):
            raise LaunchRefused("session name is not a plain name")
        if not isinstance(prompt, str) or not prompt.strip() or "\n" in prompt or "\x00" in prompt \
                or prompt.startswith("-"):
            raise LaunchRefused("prompt must be one non-empty line that does not start with '-'")
        folder = Path(cwd).expanduser()
        if not folder.is_dir():
            raise LaunchRefused(f"working directory does not exist: {folder}")
        argv = [self._binary(), "--bg", "-n", name, "--remote-control", name, "--settings", LAUNCH_SETTINGS]
        if model is not None:
            if model not in STAGE_MODELS.values():
                raise LaunchRefused(f"model is not one the chain launches: {model!r}")
            argv += ["--model", model]
        argv.append(prompt)
        out = self._run("launch", argv, timeout_for(LAUNCH_TIMEOUT), cwd=str(folder))
        if not out.spawned:
            raise LaunchRefused(f"claude could not be started: {out.text[:200]}")
        ids = sorted(set(BACKGROUNDED.findall(out.text)))
        printed = ids[0] if len(ids) == 1 else None
        if out.timed_out:
            raise LaunchUnknown(f"claude --bg timed out after {out.seconds}s; a session may have started", printed)
        if out.rc != 0:
            raise LaunchUnknown(f"claude --bg exited {out.rc}; a session may have started: {self._brief(out.text)}",
                                printed)
        if printed is None:
            raise LaunchUnknown("claude --bg printed no single 'backgrounded' id; a session may have started: "
                                + self._brief(out.text))
        return printed

    @staticmethod
    def _brief(text: str) -> str:
        return stage_result.mask(" ".join(text.split()))[:200]

    # --- resume
    def resume(self, session_id: str, prompt: str) -> None:
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id):
            raise LaunchRefused("resume needs a full session id")
        if not isinstance(prompt, str) or not prompt.strip() or "\n" in prompt or "\x00" in prompt \
                or prompt.startswith("-"):
            raise LaunchRefused("prompt must be one non-empty line that does not start with '-'")
        try:
            listed = self.list()
        except LaunchRefused:
            raise
        except AdapterError as exc:  # nothing was resumed yet
            raise LaunchRefused(f"cannot list sessions before a resume: {exc}") from exc
        entry = next((s for s in listed if s["sessionId"] == session_id), None)
        if entry is None:
            raise LaunchRefused("session is not listed; nothing to resume")
        state, pid = entry.get("state"), entry.get("pid")
        if state not in RESUMABLE_STATES:  # fail closed: an unknown state may be a running session
            raise LaunchRefused(f"session state {state!r} is not one a resume is allowed from")
        malformed = pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0)
        if world.pid_alive(pid):  # any state: a `stopped` or `done` entry whose process is still there is not ended
            raise LaunchRefused("session may be running (its process is still alive): a resume would start a copy")
        if state in ("working", "blocked") and (malformed or (pid is None and not world.entry_predates_boot(entry))):
            raise LaunchRefused("session may be running (live or not-yet-known pid): a resume would start a copy")
        resume_handling_copies(self, session_id, prompt)

    def resume_once(self, session_id: str, prompt: str) -> str:
        """One `claude --resume <id> --bg <prompt>` call; its output (a copy's note included)."""
        out = self._run("resume", [self._binary(), "--resume", session_id, "--bg", prompt], timeout_for(CALL_TIMEOUT))
        if not out.spawned:
            raise LaunchRefused(f"claude could not be started: {out.text[:200]}")
        if out.timed_out or out.rc != 0:
            raise AdapterError(f"claude --resume failed (rc={out.rc}, timed_out={out.timed_out}): "
                               + self._brief(out.text))
        return out.text

    # --- stop
    def stop(self, session_id: str) -> None:
        if not isinstance(session_id, str) or not (SHORT_ID.match(session_id) or world.SESSION_ID.match(session_id)):
            raise LaunchRefused("stop needs an 8-character id or a full session id (never a name)")
        short = session_id[:8]
        try:
            listed = self.list()
        except LaunchRefused:
            raise
        except AdapterError as exc:
            raise LaunchRefused(f"cannot list sessions before a stop: {exc}") from exc
        matches = [s for s in listed if s["sessionId"].startswith(short)]
        if not matches:
            return  # already gone
        if len(session_id) > 8 and not any(s["sessionId"] == session_id for s in matches):
            return  # a full id that is not listed: the 8-char neighbour is somebody else's session
        if len(matches) != 1 or matches[0].get("kind") != "background":
            raise LaunchRefused("not a single listed background session; refusing to stop it")
        out = self._run("stop", [self._binary(), "stop", short], timeout_for(CALL_TIMEOUT))
        if not out.spawned:
            raise LaunchRefused(f"claude could not be started: {out.text[:200]}")
        if out.timed_out or out.rc != 0:
            raise AdapterError(f"claude stop failed (rc={out.rc}, timed_out={out.timed_out}): " + self._brief(out.text))

    def continue_session(self, session_id: str, prompt: str, deadline: float | None = None) -> None:
        continue_session(self, session_id, prompt, deadline)

    # --- progress
    def progress_at(self, session_id: str, extra: tuple | list = ()) -> float | None:
        """Newest mtime across the transcript, `subagents/*`, tool-results and the `extra` paths (hostq job output).
        A missing extra path is skipped; None when the projects folder cannot be read."""
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id):
            return None
        newest: float | None = None
        for path in extra:
            try:
                mtime = Path(path).stat().st_mtime
            except OSError:
                continue
            newest = mtime if newest is None else max(newest, mtime)
        try:
            for project in self.projects_dir.iterdir():
                paths = [project / f"{session_id}.jsonl"]
                folder = project / session_id
                if folder.is_dir():
                    paths += [p for p in folder.rglob("*") if p.is_file()]
                for path in paths:
                    try:
                        mtime = path.stat().st_mtime
                    except OSError:
                        continue
                    newest = mtime if newest is None else max(newest, mtime)
        except OSError:
            return None
        return newest

    # --- transcript
    def transcript_info(self, session_id: str) -> dict:
        """Does the conversation file exist, and what is the type and error of its last complete entry. Only those two
        fields are read out of the entry: message text, tool output and tokens never leave this function."""
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id):
            return {"found": None, "last": None}
        path = None
        try:
            for project in self.projects_dir.iterdir():
                candidate = project / f"{session_id}.jsonl"
                if candidate.is_file():
                    path = candidate
                    break
        except OSError:
            return {"found": None, "last": None}
        if path is None:
            return {"found": False, "last": None}
        try:
            entries = read_tail_entries(path)
        except OSError:
            return {"found": None, "last": None}
        if not entries:
            return {"found": True, "last": None}
        last = entry_summary(entries[-1])
        extra: list[dict] = []
        try:
            for sub in sorted((path.parent / session_id / "subagents").glob("*.jsonl"))[:SUBAGENT_FILES_MAX]:
                extra += read_tail_entries(sub)
        except OSError:
            pass  # an unreadable subagent file only narrows the scan to the main file
        limit, last_reply_at = limit_reader.find_limit(limit_reader.order(entries, extra))
        last["limit"] = limit
        if limit is not None:
            limit_reader.record_shape(self.shapes_path or stage_result.state_dir() / "limit-shapes.jsonl", session_id, last, limit)
        return {"found": True, "last": last, "last_reply_at": last_reply_at}

    def _transcript_path(self, session_id: str) -> Path | None:
        for project in self.projects_dir.iterdir():
            candidate = project / f"{session_id}.jsonl"
            if candidate.is_file():
                return candidate
        return None

    def _background_unknown(self, session_id: str, reason: str) -> dict:
        self.journal.append({"event": "background-unknown", "session_id": session_id, "reason": reason})
        return background.unknown()

    def background_work(self, session_id: str) -> dict:
        """See `Sessions.background_work`. Reads only the bytes appended since the last call (scan state is kept in a
        small file per session); `last_background_bytes` is the byte count of the latest call, for tests."""
        self.last_background_bytes = 0
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id):
            return background.unknown()
        try:
            path = self._transcript_path(session_id)
        except OSError:
            return self._background_unknown(session_id, "projects folder unreadable")
        if path is None:
            return background.unknown()
        cache = (self.cache_dir or stage_result.state_dir() / "background-scan") / f"{session_id}.json"
        state = background.load_state(cache)
        try:
            state, read = background.scan(path, state)
        except background.ScanError as error:
            return self._background_unknown(session_id, str(error))
        self.last_background_bytes = read
        if not background.save_state(cache, state):
            self.journal.append({"event": "background-state-unsaved", "session_id": session_id})
        return background.summary(state)

    def first_prompt(self, session_id: str) -> str | None:
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id):
            return None
        try:
            for project in self.projects_dir.iterdir():
                candidate = project / f"{session_id}.jsonl"
                if not candidate.is_file():
                    continue
                with candidate.open("rb") as handle:
                    chunk = handle.read(HEAD_BYTES)
                for raw in chunk.split(b"\n"):
                    try:
                        entry = json.loads(raw)
                    except ValueError:
                        continue  # a cut-off last line or a blank one
                    if isinstance(entry, dict) and entry.get("type") == "user":
                        text = _message_text(entry)
                        if text:
                            return short_text(text, PROMPT_CHARS)
                return None
        except OSError:
            return None
        return None

    def user_prompts(self, session_id: str) -> list[str] | None:
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id):
            return None
        deadline = time.monotonic() + PROMPT_READ_BUDGET
        try:
            path = next((p / f"{session_id}.jsonl" for p in self.projects_dir.iterdir()
                         if (p / f"{session_id}.jsonl").is_file()), None)
            if path is None:
                return None
            size = path.stat().st_size
            with path.open("rb") as handle:
                head = handle.read(HEAD_BYTES)
                tail = b""
                if size > HEAD_BYTES:
                    handle.seek(max(size - TAIL_BYTES, HEAD_BYTES))
                    tail = handle.read(TAIL_BYTES)
        except OSError:
            return None
        texts = Prompts()
        texts.partial = size > HEAD_BYTES + TAIL_BYTES  # the middle of the conversation was not read
        # the head's last line and the tail's first line may be cut; a cut line is not JSON and is skipped
        for window in (head, tail):
            found = 0
            for raw in window.split(b"\n"):
                if time.monotonic() > deadline:
                    return None  # a slow read is unknown, never "no match"
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "user":
                    text = _message_text(entry)
                    if text:
                        texts.append(short_text(text, USER_PROMPT_CHARS))
                        found += 1
                        if found >= USER_PROMPTS_MAX:  # each window has its own cap: the newest prompts are never dropped
                            texts.partial = True
                            break
        return texts

    def user_turn_at(self, session_id: str, after: int) -> int | None:
        if not isinstance(session_id, str) or not world.SESSION_ID.match(session_id) or not isinstance(after, int):
            return None
        try:
            path = self._transcript_path(session_id)
            if path is None:
                return None
            return userturn.user_turn_at(userturn.read_since(path, after), after)
        except (OSError, ValueError):
            return None  # unreadable is unsure, and unsure is not a user turn


class Prompts(list):
    """The user prompts read from a conversation file. `partial` is true when part of the conversation was not read (a
    long middle, or a window that hit its cap): no match in it does not prove the session is unrelated."""

    partial = False


TAIL_BYTES = 65536
HEAD_BYTES = 65536
PROMPT_CHARS = 400
USER_PROMPT_CHARS = 20000  # per prompt, for matching only (the windows hold 128 KB at most)
USER_PROMPTS_MAX = 60
PROMPT_READ_BUDGET = 2.0  # seconds for one transcript
SUBAGENT_FILES_MAX = 20  # subagent files scanned for a limit entry


def _message_text(entry: dict) -> str | None:
    """The text of one transcript `user` entry (a plain string or text blocks); None for anything else."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [block.get("text") for block in content if isinstance(block, dict) and block.get("type") == "text"
                 and isinstance(block.get("text"), str)]
        return " ".join(parts) if parts else None
    return None


def short_text(value: object, limit: int) -> str:
    """A masked one-line string of at most `limit` characters (secrets and urls out)."""
    text = " ".join(str(value).split())
    text = re.sub(r"\S*://\S*", "link", stage_result.mask(text))
    return text[:limit]


def read_tail_entries(path: Path) -> list[dict]:
    """The complete JSON entries in the last `TAIL_BYTES` of a conversation file, oldest first. A cut-off first line and
    a half-written last line are skipped. Raises OSError when the file cannot be read."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - TAIL_BYTES))
        chunk = handle.read()
    lines = chunk.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # the cut-off first line is not a whole entry
    return limit_reader.parse_lines(lines)


def entry_summary(entry: dict) -> dict:
    """{"type", "error", "limit"} of one transcript entry: `error` is None unless the entry carries an error (an `error`
    field or `isApiErrorMessage`). A string error is kept as short masked text, a structured one is reduced to its
    `type`. `limit` is None here: only the backward scan in `transcript_info` finds a usage-limit stop."""
    summary = _error_summary(entry)
    summary["limit"] = None
    return summary


def _error_summary(entry: dict) -> dict:
    kind = short_text(entry.get("type", "?"), 40) or "?"
    error = entry.get("error")
    if isinstance(error, dict):
        error = error.get("type") if isinstance(error.get("type"), str) else "error object"
    if error in (None, False, "") and entry.get("isApiErrorMessage") is True:
        error = "api error"
    if error in (None, False, ""):
        return {"type": kind, "error": None}
    return {"type": kind, "error": short_text(error, 80) or "error"}


class FakeSessions:
    """In-memory sessions for tests. Records every call; `fail_next` makes the next launch/resume raise."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.models: list[str | None] = []  # the model of each launch, in order
        self.sessions: dict[str, dict] = {}
        self.progress: dict[str, float] = {}
        self.fail_next: Exception | None = None
        self.fail_list: Exception | None = None  # makes every list() raise
        self.before_launch = None  # test hook: called with (name,) just before a launch is recorded
        self.on_list = None  # test hook: called on every list()
        self.hide_launched = False  # a launched session is not listed (the supervisor has not registered it yet)
        self.transcripts: dict[str, dict] = {}  # session id -> transcript_info answer (default: found, no error entry)
        self.background: dict[str, dict] = {}  # session id -> background_work answer (default: unknown)
        self.on_stop = None  # test hook: called with the session id inside stop(), before it takes effect
        self.stop_changes_state = False  # stop() marks the listed session `stopped` (as `claude stop` does)
        self.progress_effect = None  # test hook: called with the session id on every progress_at()
        self.prompts: dict[str, str] = {}  # session id -> first_prompt answer (default: unreadable, None)
        self.prompt_lists: dict[str, list[str]] = {}  # session id -> user_prompts answer (default: the first prompt, if any)
        self.unreadable: set[str] = set()  # session ids whose transcript cannot be read (user_prompts -> None)
        self.partial: set[str] = set()  # session ids whose prompt_lists answer covers only part of the conversation
        self.user_turns: dict[str, int] = {}  # session id -> the time of the user's newest turn (user_turn_at; default: none)
        self.fail_prepare: Exception | None = None  # makes prepare() raise (e.g. LaunchRefused)
        self.fail_attach: Exception | None = None  # makes attach_command() raise
        self.attach_argv: list[str] = ["claude", "attach"]  # attach_command() returns these plus the short id
        self.attach_env: dict = {}
        self.copy_next = 0  # the next this many resume calls start a copy (a listed session) instead of waking the original
        self.copy_has_id = True  # the copy note names the copy's id (False: a note with no id)
        self.copies: list[str] = []  # the short ids of the copies started so far
        self.stuck_pids: set[int] = set()  # pids whose process stays after a stop (the wait for exit never ends)
        self._counter = 0

    def prepare(self, refresh: bool = False) -> None:
        self.calls.append(("prepare", "refresh") if refresh else ("prepare",))
        if self.fail_prepare is not None:
            raise self.fail_prepare

    def attach_command(self, short_id: str) -> tuple[list[str], dict]:
        self.calls.append(("attach_command", short_id))
        if self.fail_attach is not None:
            raise self.fail_attach
        return [*self.attach_argv, short_id], dict(self.attach_env)

    def list(self, timeout: float | None = None) -> list[dict]:
        self.calls.append(("list",) if timeout is None else ("list", timeout))
        if self.on_list is not None:
            self.on_list()
        if self.fail_list is not None:
            raise self.fail_list
        return [dict(session) for session in self.sessions.values()]

    def launch(self, name: str, cwd: str, prompt: str, model: str | None = None) -> str:
        self.calls.append(("launch", name, cwd, prompt))
        self.models.append(model)
        self._maybe_fail()
        if self.before_launch is not None:
            self.before_launch(name)
        self._counter += 1
        short = f"{self._counter:08x}"
        if not self.hide_launched:
            self.sessions[short] = {"sessionId": f"{short}-0000-4000-8000-000000000000", "id": short, "kind": "background",
                                    "name": name, "state": "working", "pid": 1000 + self._counter}
        return short

    def resume(self, session_id: str, prompt: str) -> None:
        resume_handling_copies(self, session_id, prompt, wait=0.05, poll=0.01, alive=self._alive)

    def resume_once(self, session_id: str, prompt: str) -> str:
        """One resume call: the output the real `claude` prints. With `copy_next` > 0 the call starts a listed copy and
        prints the copy note with its id (`copy_has_id` False: a note with no id)."""
        self.calls.append(("resume", session_id, prompt))
        self._maybe_fail()
        if self.copy_next <= 0:
            return f"note: woke session {session_id[:8]} with its saved options (-n, --settings, --model)."
        self.copy_next -= 1
        self._counter += 1
        short = f"c{self._counter:07x}"
        self.sessions[short] = {"sessionId": f"{short}-0000-4000-8000-000000000000", "id": short, "kind": "background",
                                "name": "copy", "state": "working", "pid": 3000 + self._counter, "copy_of": session_id}
        self.copies.append(short)
        if not self.copy_has_id:
            return f"note: session {session_id[:8]} is already running in the background, so this started a copy."
        return (f"note: session {session_id[:8]} is already running in the background, so this started a copy as "
                f"{short}. `claude attach {session_id[:8]}` opens the original.")

    def _alive(self, pid: object) -> bool:
        return pid in self.stuck_pids

    def stop(self, session_id: str) -> None:
        self.calls.append(("stop", session_id))
        if self.on_stop is not None:
            self.on_stop(session_id)
        for session in self.sessions.values():
            if session["sessionId"].startswith(session_id[:8]) and (self.stop_changes_state or "copy_of" in session):
                session.update(state="stopped", pid=None)

    def continue_session(self, session_id: str, prompt: str, deadline: float | None = None) -> None:
        continue_session(self, session_id, prompt, deadline, wait=0.05, poll=0.01, exit_wait=0.05, exit_poll=0.01,
                         settle=0.02, alive=self._alive)

    def progress_at(self, session_id: str, extra: tuple | list = ()) -> float | None:
        self.calls.append(("progress_at", session_id, tuple(str(p) for p in extra)))
        if self.progress_effect is not None:
            self.progress_effect(session_id)
        return self.progress.get(session_id)

    def transcript_info(self, session_id: str) -> dict:
        self.calls.append(("transcript_info", session_id))
        return self.transcripts.get(session_id, {"found": True, "last": None})

    def background_work(self, session_id: str) -> dict:
        self.calls.append(("background_work", session_id))
        return dict(self.background.get(session_id, background.unknown()))

    def first_prompt(self, session_id: str) -> str | None:
        self.calls.append(("first_prompt", session_id))
        return self.prompts.get(session_id)

    def user_prompts(self, session_id: str) -> list[str] | None:
        self.calls.append(("user_prompts", session_id))
        if session_id in self.unreadable:
            return None
        if session_id in self.prompt_lists:
            found = Prompts(self.prompt_lists[session_id])
            found.partial = session_id in self.partial
            return found
        return [self.prompts[session_id]] if session_id in self.prompts else []

    def user_turn_at(self, session_id: str, after: int) -> int | None:
        self.calls.append(("user_turn_at", session_id, after))
        if session_id in self.unreadable:
            return None
        at = self.user_turns.get(session_id)
        return at if isinstance(at, int) and at > after else None

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
