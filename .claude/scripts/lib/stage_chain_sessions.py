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
from pathlib import Path
from typing import Protocol

import stage_chain
import stage_chain_background as background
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


class AdapterError(Exception):
    """The call may have had an effect (or failed in a way that cannot be told); the outcome is unknown."""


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


def waiting_session_gone(chain: dict, listing: list | None) -> bool | None:
    """`session_ended` for the session a chain stopped by its stage's question is waiting on; None when it waits on none."""
    waiting = stage_chain.waiting_session(chain)
    return None if waiting is None else session_ended(listing, waiting[1])


STOP_WAIT = 10.0  # seconds a stopped session gets to read stopped before nothing is resumed
STOP_POLL = 2.0


def _idle_entry(entry: dict) -> bool:
    """A listed live session that is waiting for nothing: state `blocked`, not busy, not waiting, no `waitingFor`."""
    return entry.get("state") == "blocked" and entry.get("status") not in ("busy", "waiting") and not entry.get("waitingFor")


def _read_idle(adapter: Sessions, session_id: str) -> dict | None:
    """The one listed entry of `session_id` when it is a live, idle background session with no live background work
    (`found` True and `live` 0; `found` None is unknown, never idle); None for a session with no live pid. Raises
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
    if not world.pid_alive(entry.get("pid")):
        return None  # nothing runs: a plain resume (which re-checks the state itself)
    if entry.get("kind") != "background":
        raise LaunchCalledOff("the session is open in a terminal, not a background session")
    if not _idle_entry(entry):
        raise LaunchCalledOff("the session is working or waiting on a question")
    try:
        work = adapter.background_work(session_id)
    except Exception as exc:  # noqa: BLE001
        raise LaunchCalledOff(f"its background work could not be read ({type(exc).__name__})") from exc
    if not isinstance(work, dict) or work.get("found") is not True:
        raise LaunchCalledOff("its background work could not be read")
    if work.get("live") != 0:
        raise LaunchCalledOff("the session has live background work")
    return entry


def continue_session(adapter: Sessions, session_id: str, prompt: str, deadline: float | None = None,
                     wait: float = STOP_WAIT, poll: float = STOP_POLL) -> None:
    """Ask an idle background session to check again. It re-reads the listing and the background work itself and trusts
    nothing decided earlier. A live idle session with no live work is stopped, given `wait` seconds to read stopped
    (never past `deadline`), then resumed; a session with no live pid is resumed as it is.
      precondition no longer holds -> LaunchCalledOff, before any stop (nothing changed);
      stop failed, did not read stopped in time, or the deadline hit after the stop -> LaunchRefused ("stopped, not
        resumed": nothing was resumed, so `chain-resume` may reopen it);
      `resume` refused for certain -> LaunchRefused as it is; any other `resume` error propagates (it MAY have started)."""
    entry = _read_idle(adapter, session_id)
    if entry is not None:
        if deadline is not None and time.monotonic() >= deadline:
            raise LaunchCalledOff("too little of this tick is left to stop and resume the session")
        try:
            adapter.stop(session_id)
        except Exception as exc:  # noqa: BLE001 - a failed stop resumes nothing
            raise LaunchRefused(f"the session could not be stopped, nothing was resumed ({type(exc).__name__}: {exc})") from exc
        limit = time.monotonic() + wait
        if deadline is not None:
            limit = min(limit, deadline)
        while True:
            try:
                listed = adapter.list()
                ended = session_ended(listed, session_id) is True \
                    or not any(isinstance(e, dict) and e.get("sessionId") == session_id for e in listed)
            except Exception as exc:  # noqa: BLE001
                raise LaunchRefused(f"the session was stopped but not resumed: the sessions could not be listed "
                                    f"({type(exc).__name__})") from exc
            if ended:
                break
            if time.monotonic() + poll > limit:
                raise LaunchRefused("the session was stopped but not resumed: it did not read stopped in time")
            time.sleep(poll)
    adapter.resume(session_id, prompt)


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
        self._log(verb, rc, seconds, timed_out, (err_text if split_stderr and spawned else "") or text[:2000])
        return Outcome(spawned, rc, text, seconds, timed_out)

    def _log(self, verb: str, rc: int | None, seconds: float, timed_out: bool, text: str) -> None:
        error = stage_result.mask(" ".join(text.split()))[:300] if (rc != 0 or timed_out) else ""
        entry = {"event": "claude-call", "verb": verb, "rc": rc, "seconds": seconds, "timed_out": timed_out,
                 "error": error}
        self.journal.append(entry)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"{stamp} stage-chain: claude {verb} rc={rc} dur={seconds}s timed_out={timed_out} err={error!r}",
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
    @staticmethod
    def _predates_boot(entry: dict) -> bool:
        """True when the listing's own start time is before this boot: no process of that session can exist, so a
        `working` state with no pid is a leftover of a reboot, not a session that is only just starting."""
        started, booted = entry.get("startedAt"), world.boot_time()
        if not isinstance(started, int) or isinstance(started, bool) or booted is None or not 0 < started < 10 ** 14:
            return False
        return started / 1000 < booted - 5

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
        if state in ("working", "blocked") and (malformed or world.pid_alive(pid)
                                                or (pid is None and not self._predates_boot(entry))):
            raise LaunchRefused("session may be running (live or not-yet-known pid): a resume would start a copy")
        out = self._run("resume", [self._binary(), "--resume", session_id, "--bg", prompt], timeout_for(CALL_TIMEOUT))
        if not out.spawned:
            raise LaunchRefused(f"claude could not be started: {out.text[:200]}")
        if out.timed_out or out.rc != 0:
            raise AdapterError(f"claude --resume failed (rc={out.rc}, timed_out={out.timed_out}): "
                               + self._brief(out.text))
        if COPY_NOTE.search(out.text):
            raise AdapterError("claude --resume started a copy of the session instead of continuing it")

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
            with path.open("rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, size - TAIL_BYTES))
                chunk = handle.read()
                partial_first = size > TAIL_BYTES
        except OSError:
            return {"found": None, "last": None}
        lines = chunk.split(b"\n")
        if partial_first:
            lines = lines[1:]  # the cut-off first line is not a whole entry
        for raw in reversed(lines):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue  # a half-written last line: the entry before it is the last complete one
            if isinstance(entry, dict):
                return {"found": True, "last": entry_summary(entry)}
        return {"found": True, "last": None}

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


def entry_summary(entry: dict) -> dict:
    """{"type", "error"} of one transcript entry: `error` is None unless the entry carries an error (an `error` field
    or `isApiErrorMessage`). A string error is kept as short masked text, a structured one is reduced to its `type`."""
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
        self.fail_prepare: Exception | None = None  # makes prepare() raise (e.g. LaunchRefused)
        self.fail_attach: Exception | None = None  # makes attach_command() raise
        self.attach_argv: list[str] = ["claude", "attach"]  # attach_command() returns these plus the short id
        self.attach_env: dict = {}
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
        self.calls.append(("resume", session_id, prompt))
        self._maybe_fail()

    def stop(self, session_id: str) -> None:
        self.calls.append(("stop", session_id))
        if self.on_stop is not None:
            self.on_stop(session_id)
        if self.stop_changes_state:
            for session in self.sessions.values():
                if session["sessionId"] == session_id:
                    session.update(state="stopped", pid=None)

    def continue_session(self, session_id: str, prompt: str, deadline: float | None = None) -> None:
        continue_session(self, session_id, prompt, deadline, wait=0.05, poll=0.01)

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

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
