"""The program that runs inside a plan's tmux window (`stage-chain.sh window <owner key>`): the plan's live chat while the
user looks at it, a status screen otherwise.

It only looks. It takes no lock and writes nothing to the state directory except `window-view.log` (rotated at 1 MB).
It never runs `claude` itself: the argv of an attach comes from the Sessions adapter (`attach_command`). Only a
confirmed `q` then `y` exits 0 (the window then disappears and the pass reads it as the user's own close); every other
way the program ends exits non-zero. Imports the windows module, stage_chain_text, the Sessions adapter, the store and
the standard library (never the CLI)."""

from __future__ import annotations

import dataclasses
import datetime
import os
import select
import signal
import subprocess
import sys
import termios
import textwrap
import time
import tty
import zoneinfo
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stage_chain  # noqa: E402
import stage_chain_sessions as sessions_mod  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_chain_text as text  # noqa: E402
import stage_chain_usage as stage_usage  # noqa: E402
import stage_chain_windows as cw  # noqa: E402
import stage_chain_world as world  # noqa: E402
import stage_result  # noqa: E402

VIEWED_EVERY = 2.0  # loop cadence while the window is viewed
UNVIEWED_EVERY = 5.0
ENDING_EVERY = 1.0  # cadence while a child is being ended (the 5 s SIGKILL rule needs a finer one)
AGENTS_EVERY = 10.0  # `claude agents` is asked at most this often
LIST_TIMEOUT = 5.0
LEAVE_AFTER = 60.0  # the chat process does not outlive this long without a viewer
KILL_AFTER = 5.0
MOVED_NOTICE = 2.0
ACTIVE_QUIET = 60.0  # a switch of a viewed window waits for this much quiet at the keyboard
PROMPT_TIMEOUT = 10.0
STALE_AFTER = 180
REBUILD_EVERY = 600.0  # the adapter (login environment) is rebuilt at most this often
RETRY_PREPARE = 60.0
LOG_MAX = 1024 * 1024
MIN_WIDTH = 54
MAX_FAILURES = 5  # consecutive rounds that raised before the program gives up (non-zero)
# The key that leaves the attached chat. Verified on the real `claude attach` (2026-12-28, research/live-check.md): Ctrl+Z
# ends the attach at once, from an idle and from a busy session, and nothing reaches the session. Ctrl+C and Ctrl+D need
# a second press and `claude` takes them as input; the left arrow turns the attach into the agent list (never use it).
DETACH_KEY: str | None = "Ctrl+Z"

STALE_LINE = "WATCHER NOT RUNNING - this may be out of date"
FOOTER_CHAT = "Enter: chat   q: close window   make plan-window reopens"
FOOTER_RECHECK = "Enter: re-check   q: close window   make plan-window reopens"
PROMPT_LINE = "Close this window? y/N"
ENDED_STATES = ("stopped", "failed", "done")  # rows in these states may still carry a stale pid
NEEDS_CHECK = "check"  # next_view's internal answer: the fresh `claude agents` read is due

EXIT_BAD_KEY, EXIT_NO_STATE, EXIT_SIGNAL, EXIT_ERROR, EXIT_PLANS = 2, 3, 143, 1, 4


# ----------------------------------------------------------------------------- the log

LOG_CONTEXT = {"key": ""}  # set by main: every line of a shared log names its window and process


def log_path() -> Path:
    return store.state_dir() / "window-view.log"


def log(message: str) -> None:
    """One line in window-view.log (rotated at 1 MB, mode 0600); never raises."""
    try:
        path = log_path()
        if path.exists() and path.stat().st_size > LOG_MAX:
            os.replace(path, path.with_name(path.name + ".1"))
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        who = f"[{LOG_CONTEXT['key']} pid={os.getpid()}] " if LOG_CONTEXT["key"] else ""
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(f"{stamp} {who}{stage_result.mask(' '.join(str(message).split()))[:400]}\n")
    except Exception:  # noqa: BLE001 - logging must never break the screen
        pass


# ----------------------------------------------------------------------------- what the plan is doing

def owner_view(key: str, chains: list[dict], runs: list[dict]) -> tuple[dict | None, dict | None, dict | None]:
    """(run, chain, session) of an owner. The chain is the newest non-terminal one (else the newest); the session is
    the newest entry without `closed_at` of that chain (else its last entry); the run is the newest unfinished one
    (else the newest). Practice runs and shadow chains never count."""
    mine_runs = [r for r in runs if not r.get("practice") and f"{r.get('repo')}/{r.get('plan')}" == key]
    mine_chains = []
    for c in chains:
        if c.get("shadow"):
            continue
        parent = c.get("parent")
        if isinstance(parent, dict) and isinstance(parent.get("master_id"), str):
            if f"{parent.get('master_repo')}/{parent.get('master')}" == key:
                mine_chains.append(c)
        elif f"{c.get('repo')}/{c.get('plan')}" == key:
            mine_chains.append(c)
    run = None
    if mine_runs:
        unfinished = [r for r in mine_runs if cw.masters.is_unfinished(r)]
        run = cw._newest(unfinished or mine_runs, "master_id")
    chain = None
    if mine_chains:
        live = [c for c in mine_chains if c.get("state") not in stage_chain.TERMINAL]
        chain = cw._newest(live or mine_chains, "chain_id")
    return run, chain, current_session(chain)


def current_session(chain: dict | None) -> dict | None:
    entries = [s for s in (chain or {}).get("sessions", []) if isinstance(s, dict) and (s.get("session_id") or s.get("short_id"))]
    if not entries:
        return None
    open_ones = [s for s in entries if not stage_chain.is_int(s.get("closed_at"))]
    pool = open_ones or entries[-1:]
    return max(pool, key=lambda s: (s["at"] if stage_chain.is_int(s.get("at")) else 0))


def session_key(session: dict | None) -> str | None:
    return (session.get("session_id") or session.get("short_id")) if session else None


@dataclasses.dataclass(frozen=True)
class Check:
    """The answer of one fresh `claude agents` read for one session."""
    attachable: bool
    reason: str
    session_key: str | None
    arg: str | None = None


def check_session(session: dict | None, rows: list[dict]) -> Check:
    """Pure: may the window attach to `session`, given the listed rows? Fail closed: anything but exactly one running
    background row with a pid is not attachable."""
    key = session_key(session)
    if key is None:
        return Check(False, "not started", None)
    sid, short = session.get("session_id"), session.get("short_id")
    matches = [r for r in rows if isinstance(r, dict) and ((sid and r.get("sessionId") == sid)
                                                           or (not sid and short and r.get("id") == short))]
    if not matches:
        return Check(False, "ended", key)
    if len(matches) > 1:
        return Check(False, "list unreadable", key)
    row = matches[0]
    if row.get("kind") != "background" or row.get("state") in ENDED_STATES or not world.pid_alive(row.get("pid")):
        return Check(False, "ended", key)
    arg = next((v for v in (row.get("id"), short, (sid or "")[:8]) if isinstance(v, str) and sessions_mod.NAME.match(v)), None)
    if arg is None:
        return Check(False, "list unreadable", key)
    return Check(True, "", key, arg)


def fresh_check(sessions, session: dict | None, ready: bool = True) -> Check:
    """The fresh, bounded read: `list(timeout=~5 s)`. An error is "unreadable", a LaunchRefused a login problem."""
    key = session_key(session)
    if key is None:
        return Check(False, "not started", None)
    if not ready:
        return Check(False, "login environment error", key)
    try:
        rows = sessions.list(timeout=LIST_TIMEOUT)
    except sessions_mod.LaunchRefused as exc:
        log(f"fresh check: login environment error: {exc}")
        return Check(False, "login environment error", key)
    except Exception as exc:  # noqa: BLE001 - AdapterError and anything else: unreadable
        log(f"fresh check: list unreadable: {type(exc).__name__}: {exc}")
        return Check(False, "list unreadable", key)
    return check_session(session, rows)


# ----------------------------------------------------------------------------- the pure decision

@dataclasses.dataclass(frozen=True)
class ViewFacts:
    viewed: bool
    prompt: bool
    session_key: str | None  # the plan's current session
    attached_key: str | None  # the session the live child is attached to (None: no child)
    suppressed_key: str | None  # a session the user left or whose child ended: no re-attach until it changes or the window is revisited
    check: Check | None
    check_age: float = 0.0
    unviewed_for: float = 0.0
    idle: float = 10 ** 9  # seconds since the user's last key in this window
    moved_pending: bool = False  # the 2 s `stage moved on` notice is still showing


def next_view(f: ViewFacts) -> tuple[str, str]:
    """(view, reason). view: attach | status | keep | detach. reason: ended, not started, list unreadable, login
    environment error, or empty when an attach is possible (NEEDS_CHECK: the fresh read is due)."""
    if f.prompt:
        return "keep", ""
    if f.attached_key is not None:
        if not f.viewed and f.unviewed_for >= LEAVE_AFTER:
            return "detach", ""
        if f.session_key != f.attached_key:
            if not f.viewed or f.idle >= ACTIVE_QUIET:
                return "detach", "moved"
        return "keep", ""
    reason = f.check.reason if f.check is not None else ""
    if f.session_key is None:
        return "status", "not started"
    if f.moved_pending or not f.viewed or f.suppressed_key == f.session_key:
        return "status", reason
    if f.check is None or f.check.session_key != f.session_key or f.check_age >= AGENTS_EVERY:
        return "status", NEEDS_CHECK
    return ("attach", "") if f.check.attachable else ("status", reason)


@dataclasses.dataclass(frozen=True)
class ScreenFacts:
    reason: str = ""
    attachable: bool = False
    detached: bool = False
    prompt: bool = False
    tick_stamp: int | None = None
    off: bool = False
    moved_on: str | None = None
    session_gone: bool | None = None  # the waiting session was closed (True), live (False), unknown (None)
    hold: dict | None = None  # the usage hold (`stage_chain_usage.hold_view`), None when none is in force


def wrap_items(line: str, width: int) -> list[str]:
    """A fixed string wrapped to `width`, breaking only at the three-space gaps between key items; an item that is
    itself wider than the width is wrapped at its spaces."""
    width = max(1, width)
    rows: list[str] = []
    current = ""
    for item in line.split("   "):
        pieces = [item] if len(item) <= width else textwrap.wrap(item, width, break_long_words=True) or [""]
        for piece in pieces:
            if not current:
                current = piece
            elif len(current) + 3 + len(piece) <= width:
                current += "   " + piece
            else:
                rows.append(current)
                current = piece
    if current or not rows:
        rows.append(current)
    return rows


def _clock(stamp: int) -> str:
    """The `updated` time in Pacific (the user reads Pacific whatever zone the host is in); UTC when the zone data is
    missing."""
    moment = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc)
    try:
        return moment.astimezone(zoneinfo.ZoneInfo("America/Los_Angeles")).strftime("%H:%M:%S")
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return moment.strftime("%H:%M:%S UTC")


def _body(owner: dict, chain: dict | None, run: dict | None, facts: ScreenFacts, now: int) -> list[str]:
    lines: list[str] = []
    stale = facts.off or not (stage_chain.is_int(facts.tick_stamp) and now - facts.tick_stamp <= STALE_AFTER)
    if stale:
        lines.append(STALE_LINE)
    item = run if run is not None else chain
    if item is None:
        return lines + [f"{owner.get('title') or owner.get('key')}", "status not available", f"updated {_clock(now)}"]
    if cw.waits_on_user(chain) or cw.waits_on_user(run):
        needed = text.master_next_action(run, chain) if (run is not None and cw.waits_on_user(run)) else text.next_action(chain, facts.session_gone, None, facts.hold)
        lines.append(f"YOU: {needed}")
    lines.append(f"updated {_clock(now)}")
    lines.append(str(owner.get("title") or owner.get("key")))
    if run is not None:
        since = run.get("state_since") if stage_chain.is_int(run.get("state_since")) else now
        lines += [text.master_where(run), f"{run['state']} for {text.age(now - since)}", text.master_next_action(run, chain)]
    if chain is not None:
        since = chain.get("state_since") if stage_chain.is_int(chain.get("state_since")) else now
        label = f"{chain['plan']}: " if run is not None else ""
        lines.append(f"{label}{text.chain_where(chain)}")
        lines.append(f"{chain['state']} for {text.age(now - since)}")
        if run is None:
            lines.append(f"next: {text.next_action(chain, facts.session_gone, None, facts.hold)}")
        elif run.get("state") != "needs-user":
            lines.append(f"step next: {text.next_action(chain, facts.session_gone, None, facts.hold)}")
        if chain.get("pr_url"):
            lines.append(f"PR: {chain['pr_url']}")
        elif chain.get("pr"):
            lines.append(f"PR: {chain['pr']}")
    return lines


def status_lines(owner: dict, chain: dict | None, run: dict | None, facts: ScreenFacts, width: int, height: int,
                 now: int) -> list[str]:
    """The status screen as at most `height` lines of at most `width` characters. The footer is pinned to the last rows
    and the body is cut with a `...` line; every fixed string wraps at the key-item gaps."""
    width, height = max(1, width), max(1, height)
    fixed: list[str] = []
    footer = wrap_items(FOOTER_CHAT if facts.attachable else FOOTER_RECHECK, width)
    if facts.prompt:
        # the question is never dropped: it replaces every other fixed line, and on a tiny screen it outranks the footer
        reserved = (wrap_items(PROMPT_LINE, width) + footer)[:height]
    else:
        if facts.moved_on:
            fixed += wrap_items(f"stage moved on: {facts.moved_on}", width)
        if not facts.attachable and facts.reason and facts.reason != NEEDS_CHECK:
            fixed += wrap_items(facts.reason, width)
        if facts.detached and DETACH_KEY and facts.attachable:
            fixed += wrap_items(f"detached - {DETACH_KEY} returns here", width)
        limit = max(len(footer), height // 2, 2 if width >= MIN_WIDTH else 1)
        if len(fixed) + len(footer) > limit:
            fixed = fixed[:max(0, limit - len(footer))]
        reserved = fixed + footer
        if len(reserved) > height:
            reserved = reserved[-height:]
    room = height - len(reserved)
    body: list[str] = []
    try:
        raw = _body(owner, chain, run, facts, now)
    except Exception as exc:  # noqa: BLE001 - a malformed record shows one plain line, the loop goes on
        log(f"status screen failed: {type(exc).__name__}: {exc}")
        raw = [str(owner.get("title") or owner.get("key")), "status not available", f"updated {_clock(now)}"]
    for line in raw:
        body += textwrap.wrap(line, width, subsequent_indent="  ", break_long_words=True) or [""]
    if len(body) > room:
        # one spare row shows the first (most important) line, not just the cut marker
        body = body[:room] if room <= 1 else body[:room - 1] + ["..."]
    return (body + reserved)[:height]


# ----------------------------------------------------------------------------- the terminal

class Term(Protocol):
    def size(self) -> tuple[int, int]: ...
    def write(self, data: str) -> None: ...
    def read_key(self, timeout: float) -> str: ...
    def to_child(self) -> None: ...
    def to_screen(self) -> None: ...
    def close(self) -> None: ...


class RealTerm:
    """stdin/stdout as a terminal. `to_child` flushes typed-ahead input and hands the terminal back in its original
    state; `close` always leaves echo on and the normal screen."""

    def __init__(self) -> None:
        self.fd = sys.stdin.fileno()
        try:
            self.saved = termios.tcgetattr(self.fd)
        except termios.error:
            self.saved = None

    def size(self) -> tuple[int, int]:
        try:
            cols, rows = os.get_terminal_size(sys.stdout.fileno())
        except OSError:
            return MIN_WIDTH, 10
        if cols < 1 or rows < 1:  # a terminal that does not report its size
            return MIN_WIDTH, 10
        return cols, rows

    def write(self, data: str) -> None:
        try:
            sys.stdout.write(data)
            sys.stdout.flush()
        except OSError:
            pass

    def read_key(self, timeout: float) -> str:
        try:
            ready, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
            if not ready:
                return ""
            data = os.read(self.fd, 64)
            if not data:  # end of input (the pane's tty is gone): do not spin until a signal arrives
                time.sleep(min(timeout, 0.5))
            return data.decode("utf-8", errors="ignore")
        except (OSError, ValueError):
            time.sleep(min(timeout, 0.5))
            return ""

    def to_child(self) -> None:
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)  # keys typed on the status screen never reach the session
        except termios.error:
            pass
        self._restore()
        self.write("\x1b[?1049l\x1b[?25h")

    def to_screen(self) -> None:
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)  # keys typed into a chat that just ended are not for this screen
            tty.setcbreak(self.fd)
        except termios.error:
            pass
        # a chat that was killed can leave mouse reporting and bracketed paste on: switch them off, hide the cursor
        self.write("\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?1049h\x1b[?25l")

    def _restore(self) -> None:
        if self.saved is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSANOW, self.saved)
            except termios.error:
                pass

    def close(self) -> None:
        self._restore()
        self.write("\x1b[?1049l\x1b[0m\x1b[?25h")


class Clock:
    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> int:
        return store.now()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class Child(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


class Spawner(Protocol):
    def spawn(self, argv: list[str], env: dict) -> Child: ...


class RealSpawner:
    """Runs the argv the Sessions adapter gave for an attach (this is the module's only process start)."""

    def spawn(self, argv: list[str], env: dict) -> Child:
        return subprocess.Popen(argv, env=env)


# ----------------------------------------------------------------------------- the program

class Program:
    """The loop. `tick()` does one round of work, `on_key()` reacts to one key; `run()` drives both. Every collaborator is
    injected: the Windows, the Sessions adapter, the terminal, the clock and the child spawner (all interfaces)."""

    def __init__(self, key: str, win, sessions, term, clock=None, spawner=None) -> None:
        self.key, self.win, self.sessions, self.term = key, win, sessions, term
        self.clock, self.spawner = clock or Clock(), spawner or RealSpawner()
        self.window_id: str | None = None
        self.sessions_ready = False
        self.failures = 0  # consecutive ticks that raised
        self.stopping = False
        self.built_at: float | None = None
        self.child: Child | None = None
        self.attached_key: str | None = None
        self.attached_session: dict | None = None
        self.ending: tuple[float, bool] | None = None  # (since, killed) while a child is being ended
        self.ending_why = ""
        self.suppressed_key: str | None = None
        self.detached = False
        self.check: Check | None = None
        self.checked_at = 0.0
        self.gone: tuple[str, str, bool | None, float] | None = None  # (chain id, session id, gone, checked_at)
        self.unviewed_since: float | None = None
        self.last_key_at = -10 ** 9
        self.prompt_since: float | None = None
        self.moved_on: str | None = None
        self.moved_until = 0.0
        self.exit_code: int | None = None
        self.last_lines: list[str] | None = None  # None forces a full repaint
        self.last_shown: tuple | None = None
        self.title_cache: tuple[float, str] | None = None
        self.tick_logged: set[str] = set()

    # ---- start
    def start(self) -> None:
        """First act: find the own window and mark it; a refused mark or a missing window is logged and the program goes on."""
        try:
            self.window_id = self.win.own_window()
        except Exception as exc:  # noqa: BLE001
            log(f"own_window failed: {type(exc).__name__}: {exc}")
        if self.window_id is None:
            log("own window not found: the window is treated as not viewed")
        else:
            try:
                if not self.win.mark(self.window_id, self.key):
                    log(f"mark refused for {self.window_id}")
            except Exception as exc:  # noqa: BLE001
                log(f"mark failed: {type(exc).__name__}: {exc}")
        self.term.to_screen()

    def _log_once(self, key: str, message: str) -> None:
        if key not in self.tick_logged:
            self.tick_logged.add(key)
            log(message)

    def _build_sessions(self, now: float) -> None:
        """Prepare (the first time) or refresh (later) the adapter's login environment, up to 20 s, never inside a
        bounded read."""
        first = self.built_at is None
        self.built_at = now
        started = time.monotonic()
        try:
            self.sessions.prepare() if first else self.sessions.prepare(refresh=True)
            if not self.sessions_ready:
                self.check = None  # the login-environment verdict is stale: read afresh
            self.sessions_ready = True
            log(f"prepare ok in {time.monotonic() - started:.1f}s")
        except sessions_mod.LaunchRefused as exc:
            self.sessions_ready = False
            log(f"prepare refused after {time.monotonic() - started:.1f}s: {exc}")
        except Exception as exc:  # noqa: BLE001
            self.sessions_ready = False
            log(f"prepare failed after {time.monotonic() - started:.1f}s: {type(exc).__name__}: {exc}")

    def _sessions_due(self, now: float) -> bool:
        if self.built_at is None:
            return True
        return now - self.built_at >= (REBUILD_EVERY if self.sessions_ready else RETRY_PREPARE)

    # ---- facts
    def _viewed(self) -> bool:
        if self.window_id is None:
            return False
        try:
            return bool(self.win.viewed(self.window_id))
        except Exception as exc:  # noqa: BLE001 - a tmux error is "not viewed", never "viewed"
            self._log_once("viewed", f"viewed failed: {type(exc).__name__}")
            return False

    def _idle(self) -> float:
        if self.window_id is None:
            return 10 ** 9
        try:
            return float(self.win.client_activity(self.window_id))
        except Exception as exc:  # noqa: BLE001
            self._log_once("activity", f"client_activity failed: {type(exc).__name__}")
            return 0.0  # unknown counts as "typing": a switch waits

    def interval(self, viewed: bool) -> float:
        if self.ending is not None:
            return ENDING_EVERY
        return VIEWED_EVERY if viewed else UNVIEWED_EVERY

    def _title(self, chain: dict | None, run: dict | None, now: float) -> str:
        if self.title_cache and now - self.title_cache[0] < 60:
            return self.title_cache[1]
        item = run if run is not None else chain
        title = text.plan_title(item["repo"], item["plan"], cw.NAME_CAP) if item else self.key
        self.title_cache = (now, title)
        return title

    # ---- one round
    def tick(self) -> None:
        now = self.clock.monotonic()
        wall = self.clock.now()
        if self.ending is not None:
            self._poll_ending(now)
        elif self.child is not None and self.child.poll() is not None:
            self._child_exited(now)
        if self.child is None and self.ending is None and self._sessions_due(now):
            self._build_sessions(now)
        viewed = self._viewed()
        if viewed:
            self.unviewed_since = None
        else:
            if self.unviewed_since is None:
                self.unviewed_since = now
            self.suppressed_key = None  # the window was left: a later visit may attach again
        chains, runs, unreadable = cw.read_state()
        run, chain, session = owner_view(self.key, chains, runs)
        skey = session_key(session)
        if self.suppressed_key is not None and skey != self.suppressed_key:
            self.suppressed_key = None
        if self.prompt_since is not None and now - self.prompt_since >= PROMPT_TIMEOUT:
            self.prompt_since = None
            self.last_lines = None
        if self.moved_on and now >= self.moved_until:
            self.moved_on = None
        if self.ending is not None:
            return
        self._refresh_gone(chain, now)
        facts = self._facts(now, viewed, skey)
        view, reason = next_view(facts)
        if reason == NEEDS_CHECK:
            self.check = fresh_check(self.sessions, session, self.sessions_ready)
            self.checked_at = now
            view, reason = next_view(self._facts(now, viewed, skey))
        if view == "detach":
            if reason == "moved" and viewed and skey is not None:
                self.moved_on = str((chain or {}).get("link") or "next stage")
                self.moved_until = float("inf")  # the 2 s count starts when the old chat is gone
            self._begin_ending(now, reason)
            return
        if view == "attach":
            self._attach(session, run, chain, now, wall)
            return
        if view == "keep":
            return
        self._draw(run, chain, session, reason, now, wall)

    def _refresh_gone(self, chain: dict | None, now: float) -> None:
        """The cached "its waiting session was closed" fact, read from `claude agents` at most every AGENTS_EVERY seconds and
        only for a chain stopped on its stage's question (the same rule as the other surfaces: `waiting_session_gone`).
        Never from `_draw`. An error, a timeout or an unready login environment leaves None (today's text)."""
        waiting = stage_chain.waiting_session(chain) if chain is not None else None
        if waiting is None:
            self.gone = None
            return
        known = self.gone
        if known is not None and known[0] == chain["chain_id"] and known[1] == waiting[1] and now - known[3] < AGENTS_EVERY:
            return
        gone: bool | None = None
        if self.sessions_ready:
            try:
                gone = sessions_mod.waiting_session_gone(chain, self.sessions.list(timeout=LIST_TIMEOUT))
            except Exception as exc:  # noqa: BLE001 - unreadable is "unknown"
                log(f"gone check: list unreadable: {type(exc).__name__}: {exc}")
        self.gone = (chain["chain_id"], waiting[1], gone, now)

    def _gone_for(self, chain: dict | None) -> bool | None:
        waiting = stage_chain.waiting_session(chain) if chain is not None else None
        known = self.gone
        if waiting is None or known is None or known[0] != chain["chain_id"] or known[1] != waiting[1]:
            return None
        return known[2]

    def _facts(self, now: float, viewed: bool, skey: str | None) -> ViewFacts:
        unviewed_for = 0.0 if self.unviewed_since is None else now - self.unviewed_since
        weighing_switch = self.attached_key is not None and viewed and skey != self.attached_key
        return ViewFacts(viewed=viewed, prompt=self.prompt_since is not None, session_key=skey,
                         attached_key=self.attached_key, suppressed_key=self.suppressed_key, check=self.check,
                         check_age=now - self.checked_at, unviewed_for=unviewed_for,
                         idle=self._idle() if weighing_switch else 10 ** 9,
                         moved_pending=self.moved_on is not None and now < self.moved_until)

    def _draw(self, run, chain, session, reason: str, now: float, wall: int) -> None:
        if self.prompt_since is not None:
            return  # nothing is drawn over the prompt
        check = self.check
        attachable = bool(check and check.attachable and check.session_key == session_key(session))
        shown = "" if attachable or reason == NEEDS_CHECK else reason
        facts = ScreenFacts(reason=shown, attachable=attachable, detached=self.detached, prompt=False,
                            tick_stamp=store.read_heartbeat(), off=store.read_off() is not False,
                            moved_on=self.moved_on, session_gone=self._gone_for(chain), hold=self._hold(wall))
        self._paint(run, chain, facts, wall, now)

    @staticmethod
    def _hold(wall: int) -> dict | None:
        """The usage hold as `chain-ls` shows it; unreadable state shows no hold (the window never fails for it)."""
        try:
            return stage_usage.hold_view(cw.read_state_named()[0], wall)
        except Exception:  # noqa: BLE001
            return None

    def _paint(self, run, chain, facts: ScreenFacts, wall: int, now: float) -> None:
        cols, rows = self.term.size()
        owner = {"key": self.key, "title": self._title(chain, run, now)}
        lines = status_lines(owner, chain, run, facts, cols, rows, wall)
        viewed = self.unviewed_since is None
        # an unviewed window ignores the clock line alone (a repaint every 5 s would light up tmux's activity flag)
        shown = lines if viewed else [("updated" if line.startswith("updated ") else line) for line in lines]
        if self.last_lines is not None and (shown, cols, rows) == self.last_shown:
            return
        full = self.last_lines is None or self.last_shown is None or self.last_shown[1:] != (cols, rows)
        self.last_lines, self.last_shown = lines, (shown, cols, rows)
        if full:
            self.term.write("\x1b[H\x1b[2J" + "\r\n".join(lines))
        else:  # same layout: overwrite in place, no clear, no flicker
            self.term.write("\x1b[H" + "".join(f"{line}\x1b[K\r\n" for line in lines[:-1]) + f"{lines[-1]}\x1b[K\x1b[J")

    # ---- attach, end
    def _attach(self, session, run, chain, now: float, wall: int) -> None:
        arg = self.check.arg if self.check else None
        try:
            argv, env = self.sessions.attach_command(arg)
        except Exception as exc:  # noqa: BLE001 - LaunchRefused or any adapter error: a reason on screen, not a crash
            log(f"attach_command failed: {type(exc).__name__}: {exc}")
            self.check = Check(False, "login environment error", session_key(session))
            self.checked_at = now
            self._draw(run, chain, session, "login environment error", now, wall)
            return
        self.term.to_child()
        self.last_lines = None
        log(f"attach {argv[-1]} for {session_key(session)}")
        try:
            self.child = self.spawner.spawn(argv, env)
        except OSError as exc:
            log(f"attach spawn failed: {type(exc).__name__}: {exc}")
            self.term.to_screen()
            self.check = Check(False, "ended", session_key(session))
            self.checked_at = now
            self._draw(run, chain, session, "ended", now, wall)
            return
        self.attached_key, self.attached_session = session_key(session), session
        self.detached = False
        post = fresh_check(self.sessions, session, self.sessions_ready)
        if not post.attachable:
            log(f"post-spawn read says {post.reason!r}: ending the attach")
            self.check, self.checked_at = Check(False, "ended", session_key(session)), now
            self.suppressed_key = session_key(session)  # no flash-and-die loop: Enter, a revisit or a new session lifts it
            self._begin_ending(now, "post-spawn")

    def _begin_ending(self, now: float, why: str) -> None:
        if self.child is None:
            self._finish_ending()
            return
        if self.ending is None:
            self.ending, self.ending_why = (now, False), why
            try:
                self.child.terminate()
            except OSError:
                pass

    def _poll_ending(self, now: float) -> None:
        since, killed = self.ending
        if self.child is None or self.child.poll() is not None:
            self._finish_ending()
        elif not killed and now - since >= KILL_AFTER:
            self.ending = (since, True)
            log("attach child ignored SIGTERM: SIGKILL")
            try:
                self.child.kill()
            except OSError:
                pass

    def _finish_ending(self) -> None:
        why = self.ending_why
        self.child, self.attached_key, self.ending, self.ending_why = None, None, None, ""
        self.term.to_screen()
        self.last_lines = None
        if why == "moved":
            self.check = None  # the new session gets its own fresh read
            if self.moved_on:
                self.moved_until = self.clock.monotonic() + MOVED_NOTICE

    def _child_exited(self, now: float) -> None:
        code = self.child.poll()
        key, session = self.attached_key, self.attached_session
        self.child, self.attached_key = None, None
        self.term.to_screen()
        self.last_lines = None
        self.suppressed_key = key  # no re-attach until the session changes or the window is left and revisited
        log(f"attach child exited rc={code}")
        after = fresh_check(self.sessions, session, self.sessions_ready)
        if DETACH_KEY and code == 0 and after.attachable:
            self.detached, self.check = True, after
        else:
            self.detached = False
            self.check = Check(False, "" if after.attachable else after.reason, key)
        self.checked_at = now

    # ---- keys
    def on_key(self, chunk: str) -> None:
        """One read of keys. A `q` and its `y` are never taken from the same read: the prompt answers to the first key
        of a later one, so typed-ahead keys cannot close the window."""
        if self.child is not None or self.ending is not None or not chunk or chunk.startswith("\x1b"):
            return
        ch = chunk[0]
        if self.prompt_since is not None and self.clock.monotonic() - self.prompt_since >= PROMPT_TIMEOUT:
            self.prompt_since = None  # the question has expired: a late `y` is just a key
            self.last_lines = None
        if self.prompt_since is not None:
            if ch in ("y", "Y"):
                self.exit_code = 0
                return
            self.prompt_since = None
            self.last_lines = None
        elif ch in ("q", "Q"):
            self.prompt_since = self.clock.monotonic()
            self._show_prompt()
            return
        elif ch in ("\r", "\n"):
            self.check, self.suppressed_key, self.detached = None, None, False
        self.tick()

    def _show_prompt(self) -> None:
        chains, runs, _unreadable = cw.read_state()
        run, chain, _session = owner_view(self.key, chains, runs)
        facts = ScreenFacts(reason=self.check.reason if self.check else "", attachable=False, prompt=True,
                            tick_stamp=store.read_heartbeat(), off=store.read_off() is not False,
                            session_gone=self._gone_for(chain))
        self._paint(run, chain, facts, self.clock.now(), self.clock.monotonic())

    # ---- the loop
    def run(self) -> int:
        try:
            self.start()
            while self.exit_code is None:
                self.guarded(self.tick)
                if self.exit_code is not None:
                    break
                viewed = self.unviewed_since is None
                wait = self.interval(viewed)
                if self.child is not None or self.ending is not None:
                    self.clock.sleep(wait)
                else:
                    chunk = self.term.read_key(wait)
                    if chunk:
                        self.guarded(self.on_key, chunk)
        finally:
            self.shutdown()
        return self.exit_code if self.exit_code is not None else EXIT_ERROR

    def guarded(self, step, *args) -> None:
        """One round of work that must not end the program: an internal error is logged and shown as one line, and the
        loop goes on; only repeated failures (MAX_FAILURES in a row) end it (non-zero)."""
        try:
            step(*args)
            self.failures = 0
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            log(f"{getattr(step, '__name__', 'step')} failed ({self.failures}): {type(exc).__name__}: {exc}")
            if self.failures >= MAX_FAILURES:
                raise
            if self.child is None and self.prompt_since is None:
                self.term.write("\x1b[H\x1b[2Jstatus not available")
                self.last_lines = None

    def shutdown(self) -> None:
        """End any child (SIGTERM, SIGKILL after 5 s) and leave the terminal usable, even when signalled again."""
        self.stopping = True  # main's signal handler ignores further signals from here on
        try:
            child = self.child
            if child is not None:
                try:
                    child.terminate()
                    deadline = time.monotonic() + KILL_AFTER
                    while child.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.1)
                    if child.poll() is None:
                        child.kill()
                except OSError:
                    pass
            self.child = None
        finally:
            self.term.close()
            log(f"window ended exit_code={self.exit_code}")


# ----------------------------------------------------------------------------- entry

def known_owner(key: str) -> tuple[bool, str]:
    """(ok, why not). A key is acceptable when it is `plans`, or names an owner; an unreadable state is not a reason to
    refuse (the screen then says `status not available` and recovers)."""
    if not isinstance(key, str) or not stage_chain.SAFE_ARG.match(key):
        return False, "owner key is not a plain name"
    chains, runs, unreadable = cw.read_state()
    if key == cw.PLANS_KEY or unreadable:
        return True, ""
    if any(o["key"] == key for o in cw.owners_of(chains, runs)):
        return True, ""
    return False, f"no plan or master run owns {key}"


class LogStream:
    """A text sink that turns every line written into a log line (stands in for stderr while the window runs)."""

    def __init__(self) -> None:
        self.pending = ""

    def write(self, data: str) -> int:
        self.pending += data
        *lines, self.pending = self.pending.split("\n")
        for line in lines:
            if line.strip():
                log(f"stderr: {line}")
        return len(data)

    def flush(self) -> None:
        pass


def main(argv: list[str], win=None, sessions=None, term=None, clock=None, spawner=None) -> int:
    """`window <owner key>`. Every way out but a confirmed `q` then `y` is non-zero, an escaped exception included."""
    saved_stderr = sys.stderr
    try:
        return _main(argv, win, sessions, term, clock, spawner)
    finally:
        sys.stderr = saved_stderr
        LOG_CONTEXT["key"] = ""


class SignalGuard:
    """SIGTERM/SIGHUP end the program (unless it is already stopping), Ctrl+C does nothing; install/restore are paired."""

    def __init__(self, program, label: str = "") -> None:
        self.program = program  # anything with a `stopping` flag
        self.label = label  # log prefix, e.g. "overview: "
        self.old: dict = {}

    def on_signal(self, number, _frame) -> None:
        log(f"{self.label}signal {number}")
        if not self.program.stopping:
            raise SystemExit(EXIT_SIGNAL)

    def install(self) -> None:
        self.old = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        for number in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, self.on_signal)
        signal.signal(signal.SIGINT, lambda *_: None)  # a handler (not SIG_IGN), so a child gets the default

    def restore(self) -> None:
        for number, handler in self.old.items():
            signal.signal(number, handler)
        self.old = {}


def exit_code_of(exc: SystemExit) -> int:
    """A SystemExit's code as a non-zero process exit code."""
    return exc.code if isinstance(exc.code, int) and exc.code != 0 else EXIT_ERROR


def _main(argv: list[str], win, sessions, term, clock, spawner) -> int:
    try:
        if len(argv) != 2 or argv[0] != "window":
            print("usage: stage-chain.sh window <owner key>", file=sys.stderr)
            return EXIT_BAD_KEY
        key = argv[1]
        ok, why = known_owner(key)
        if not ok:
            log(f"refused start: {why}")
            print(f"stage-chain window: {why}", file=sys.stderr)
            return EXIT_BAD_KEY if "plain" in why else EXIT_NO_STATE
        if key == cw.PLANS_KEY:
            print("the overview runs as `stage-chain.sh window plans` (stage_chain_overview.py)", file=sys.stderr)
            log("window plans: not the chat program; the overview has its own")
            return EXIT_PLANS
        LOG_CONTEXT["key"] = key
        store.ensure_state()
        program = Program(key, win or cw.RealWindows(), sessions or sessions_mod.RealSessions(), term or RealTerm(),
                          clock, spawner)
        log(f"window started key={key}")
        sys.stderr = LogStream()  # the adapter prints its call lines to stderr: they belong in the log, not on the screen

        guard = SignalGuard(program)
        guard.install()
        try:
            return program.run()
        finally:
            guard.restore()
    except SystemExit as exc:
        return exit_code_of(exc)
    except BaseException as exc:  # noqa: BLE001 - one top-level handler: anything escaped is a non-zero exit
        log(f"uncaught {type(exc).__name__}: {exc}")
        print(f"stage-chain window: {type(exc).__name__}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
