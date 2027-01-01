#!/usr/bin/env python3
"""The watcher's removal of merged PRs' worktrees (stdlib only).

The state machine (`stage_chain.queue_cleanup`) appends an entry to a chain's `cleanup` list when a PR, or a part of a
split, merges. Each tick, after the sessions are closed, `run_cleanup` takes the entries that are due and removes a
worktree only when every check holds at removal time (see `CleanupPass._judge`). It never changes a chain's state, never
launches or blocks anything and never sends a message: a failure is logged (`worktree-cleanup` events) and retried, and
what is merely in use is postponed.

Every outside call goes through a `CleanupWorld` (Real / Fake). The state lock is never held across one: the pass reads
the chains under the lock, judges with the lock released, and takes the lock again to record each outcome (the attempt of
a removal is saved before `remove` starts, so a killed removal is not retried forever). Under the test seams the real
world runs only the stubs named by STAGE_CHAIN_CLEANUP (a folder holding executables `gh`, `wt-resolve` and `wt`) and does
nothing at all when the seam is unset, so a test tick can never reach GitHub, git worktrees or a real removal.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import plan_parse  # noqa: E402
import stage_chain  # noqa: E402
import stage_chain_sessions  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_result  # noqa: E402
import wt_stop  # noqa: E402

GH_TIMEOUT = 60  # one PR lookup
READ_TIMEOUT = 20  # one local lookup (worktree resolve, git HEAD, git status, session list)
REMOVE_TIMEOUT = 120  # one `wt.sh rm` (only what comes before the delete itself is ended by it)
KILL_GRACE = 2  # seconds to collect the output of a killed call before its pipes are let go
# a deferred entry is looked at again after this long (also the first retry delay; later ones double)
DEFER_S = stage_chain.CLEANUP_DELAY_S
APPLY_LOCK_WAIT = 5.0  # the state lock is waited for this long to record an outcome; a busy lock leaves the entry for next tick
RESERVE_SHARE = 1 / 3  # the share of the tick budget kept for the alert round (the tick's own ALERT_RESERVE_SHARE)
MIN_WORK_SHARE = 1 / 3  # work on an entry starts only with this share of the budget left before that reserve
MIN_REMOVE_S = 30  # `wt.sh rm` is started only with this long left before the alert reserve (it is not cut short mid-stop)
MIN_STOP_S = 45  # `wt_stop.py stop` is started only with this long left before the alert reserve (it is not cut short mid-stop)
STOP_TIMEOUT = 60  # one `wt_stop.py stop` (its own wait for what it signalled is inside this)
ISSUE_CLOSE_TIMEOUT = 120  # one `plan-lifecycle.sh close-issues`
ISSUE_OPEN_DEFER_S = 600  # a topic still in open/ is looked at again after this long (counts no attempt)
ISSUE_OPEN_GIVE_UP_S = 24 * 3600  # a topic still in open/ this long after the chain finished is skipped
MAX_STOP_ATTEMPTS = 3  # the first stop and two retries
STOP_FINAL = ("clear", "stopped", "skipped", "reopened", "unresolved")  # `stopped_inside` results that are never retried
STOP_RESULTS = tuple(wt_stop.EXIT)  # what `wt_stop.py` prints as `result`
MAX_REASON = 160
NOT_RUN = "this call does nothing under the test seams (no STAGE_CHAIN_CLEANUP stub)"


class OutOfTime(Exception):
    """The tick has no time left for this call: the entry is held, nothing is counted."""


# ----------------------------------------------------------------------------- the world

class CleanupWorld:
    """Every outside call of the pass. Timeouts are given by the caller (what is left of the tick)."""

    def active(self) -> bool:
        raise NotImplementedError

    def prs_for_branch(self, repo_dir: str, branch: str, timeout: float) -> dict:
        """{"exit": int | None, "prs": [{"number", "state", "head"}], "error": str}: every PR of the branch, any state."""
        raise NotImplementedError

    def worktree_of(self, repo_dir: str, branch: str, timeout: float) -> dict:
        """{"kind": "none" | "linked" | "primary", "path": str | None, "error": str}; a non-empty error is a failed lookup."""
        raise NotImplementedError

    def head(self, path: str, timeout: float) -> str | None:
        raise NotImplementedError

    def porcelain(self, path: str, timeout: float) -> str | None:
        raise NotImplementedError

    def live_session_cwds(self, timeout: float) -> dict[str, str] | None:
        """Session id -> listed cwd (possibly empty) of every session that is not gone; None when unreadable."""
        raise NotImplementedError

    def delete_running(self, repo_dir: str, path: str, timeout: float) -> bool | None:
        """Is the per-worktree removal lock of `wt.sh rm` held? None when that cannot be told."""
        raise NotImplementedError

    def remove(self, repo_dir: str, branch: str, live_sessions: list[str], timeout: float) -> dict:
        """{"result": "removed" | "in-use" | "failed" | "timeout", "error": str} of `wt.sh rm --unattended`."""
        raise NotImplementedError

    def stop_session(self, path: str, session_id: str, live_sessions: list[str], keep_stack: bool, timeout: float) -> dict:
        """{"result": "clear" | "stopped" | "refused" | "stuck" | "error" | "failed" | "timeout", "error": str} of
        `wt_stop.py stop <path> --session <id>` (never `--unattended`): stops what that session started inside the worktree."""
        raise NotImplementedError

    def close_issues(self, topic: str, timeout: float) -> dict:
        """{"result": "done" | "failed" | "timeout", "error": str} of `plan-lifecycle.sh close-issues stronghold <topic>`."""
        raise NotImplementedError

    def orphan_candidates(self, timeout: float) -> list[str] | None:
        """The `<repo>/.claude/worktrees/<slug>` directories that hold a process (cwd, also ` (deleted)`) or a hostq job
        (its cwd) and are missing or not in that repository's `git worktree list --porcelain`. Leftovers that are only a
        SHARED_DAEMONS executable do not count. None when the processes, the queue or a worktree list cannot be read."""
        raise NotImplementedError

    def stop_orphan(self, path: str, live_sessions: list[str], exclude_exes: tuple[str, ...], timeout: float) -> dict:
        """{"result": as `stop_session`, "error": str} of `wt_stop.py stop <path> --unattended --live-sessions <ids>`
        with one `--exclude-exe` per name."""
        raise NotImplementedError


WORKTREE_DIR = re.compile(r"^(?P<repo>/.+?)/\.claude/worktrees/(?P<slug>[^/]+)(?:/.*)?$")
SHARED_DAEMONS = ("adb",)  # executables that serve every worktree: never signalled, never a reason to stop a directory


def is_shared_daemon(proc: wt_stop.Proc) -> bool:
    return os.path.basename((proc.exe or "").removesuffix(" (deleted)")) in SHARED_DAEMONS or wt_stop.comm_of(proc) in SHARED_DAEMONS


def seam_tool(name: str) -> str | None:
    """Under the test seams: the stub `name` of the STAGE_CHAIN_CLEANUP folder, or None when there is none."""
    folder = stage_result.seam_env("STAGE_CHAIN_CLEANUP")
    path = Path(folder) / name if folder else None
    return str(path) if path is not None and path.is_file() else None


def limit_for(cap: float) -> float:
    """`cap`, shortened to STAGE_CHAIN_TIMEOUT_TENTHS under the test seams."""
    seam = stage_result.seam_env("STAGE_CHAIN_TIMEOUT_TENTHS")
    if seam and seam.isdigit() and int(seam) > 0:
        return min(cap, int(seam) / 10)
    return float(cap)


def log_call(what: str, rc: object, started: float, error: str = "") -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} stage-chain: cleanup {what}: rc={rc} in {time.monotonic() - started:.1f}s"
          + (f": {error}" if error else ""), file=sys.stderr)


def run_group(what: str, argv: list[str], cwd: Path, timeout: float) -> tuple[int | None, str, str]:
    """(returncode, stdout, stderr) of one call in its own process group with a hard timeout; the whole group is ended on
    a timeout (rc None). A call that cannot be started is rc 127. Logged with its result and duration."""
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
    except OSError as exc:
        log_call(what, 127, started, type(exc).__name__)
        return 127, "", f"could not run: {type(exc).__name__}"
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            proc.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:  # a child that left the group still holds the pipes: let go of them
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError, ValueError):
                        pipe.close()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=KILL_GRACE)
        log_call(what, None, started, f"timed out after {timeout:g}s")
        return None, "", f"timed out after {timeout:g}s"
    text = stage_result.mask(" ".join((err or "").split())[-200:])
    log_call(what, proc.returncode, started, text if proc.returncode else "")
    return proc.returncode, out or "", text


class RealCleanupWorld(CleanupWorld):
    def __init__(self, sessions: stage_chain_sessions.Sessions | None) -> None:
        self.sessions = sessions

    def active(self) -> bool:
        return not stage_result.test_mode() or stage_result.seam_env("STAGE_CHAIN_CLEANUP") is not None

    def tool(self, name: str, script: str) -> str | None:
        """The real script, or under the test seams its stub (None when there is none: the call fails, runs nothing)."""
        if stage_result.test_mode():
            return seam_tool(name)
        return str(stage_result.SCRIPTS_DIR / script)

    def prs_for_branch(self, repo_dir: str, branch: str, timeout: float) -> dict:
        gh = self.tool("gh", "gh-bot.sh")
        if gh is None:
            return {"exit": None, "prs": [], "error": NOT_RUN}
        argv = [gh, "pr", "list", "--head", branch, "--state", "all", "--json", "number,state,headRefOid"]
        rc, out, err = run_group(f"pr list {repo_dir} {branch}", argv, repo_root(repo_dir), min(timeout, limit_for(GH_TIMEOUT)))
        if rc is None or rc != 0:
            return {"exit": rc, "prs": [], "error": err or "gh failed"}
        try:
            data = json.loads(out)
            prs = [{"number": item["number"], "state": item["state"], "head": item["headRefOid"]} for item in data]
        except (ValueError, KeyError, TypeError):
            return {"exit": rc, "prs": [], "error": "gh printed a PR list that cannot be read"}
        return {"exit": rc, "prs": prs, "error": ""}

    def worktree_of(self, repo_dir: str, branch: str, timeout: float) -> dict:
        script = self.tool("wt-resolve", "wt-resolve.sh")
        if script is None:
            return {"kind": "none", "path": None, "error": NOT_RUN}
        rc, out, err = run_group(f"wt-resolve {repo_dir} {branch}", [script, repo_dir, "--branch", branch],
                                 stage_result.stronghold_root(), min(timeout, limit_for(READ_TIMEOUT)))
        if rc != 0:
            return {"kind": "none", "path": None, "error": err or "wt-resolve failed"}
        try:
            data = json.loads(out)
            kind, path = data["kind"], data.get("worktree_abs")
        except (ValueError, KeyError, TypeError, AttributeError):
            return {"kind": "none", "path": None, "error": "wt-resolve printed an answer that cannot be read"}
        if kind not in ("none", "linked", "primary") or (kind != "none" and not (isinstance(path, str) and path)):
            return {"kind": "none", "path": None, "error": "wt-resolve printed an answer that cannot be read"}
        return {"kind": kind, "path": path if kind != "none" else None, "error": ""}

    def git_text(self, what: str, path: str, args: list[str], timeout: float) -> str | None:
        if stage_result.test_mode() and stage_result.seam_env("STAGE_CHAIN_CLEANUP") is None:
            return None
        rc, out, _err = run_group(f"git {what}", ["git", "-C", path, *args], stage_result.stronghold_root(),
                                  min(timeout, limit_for(READ_TIMEOUT)))
        return out.strip() if rc == 0 else None

    def head(self, path: str, timeout: float) -> str | None:
        return self.git_text("rev-parse HEAD", path, ["rev-parse", "HEAD"], timeout) or None

    def porcelain(self, path: str, timeout: float) -> str | None:
        return self.git_text("status", path, ["status", "--porcelain"], timeout)

    def live_session_cwds(self, timeout: float) -> dict[str, str] | None:
        if self.sessions is None:
            return None
        try:
            listing = self.sessions.list(min(timeout, limit_for(READ_TIMEOUT)))
        except Exception as exc:  # noqa: BLE001 - an unreadable list is "unknown", which keeps the worktree
            log_call("session list", "error", time.monotonic(), f"{type(exc).__name__}: {stage_result.mask(str(exc))[:MAX_REASON]}")
            return None
        if not isinstance(listing, list):
            return None
        return {str(e.get("sessionId")): e["cwd"] if isinstance(e.get("cwd"), str) else ""
                for e in listing if isinstance(e, dict) and e.get("sessionId") and not stage_chain_sessions.listed_gone(e)}

    def delete_running(self, repo_dir: str, path: str, timeout: float) -> bool | None:
        rc, common, _err = run_group(f"git-common-dir {repo_dir}", ["git", "-C", str(repo_root(repo_dir)), "rev-parse",
                                                                    "--path-format=absolute", "--git-common-dir"],
                                     stage_result.stronghold_root(), min(timeout, limit_for(READ_TIMEOUT)))
        if rc != 0 or not common.strip():
            return None
        lock = Path(common.strip()) / "wt-rm" / f"{Path(path).name}.lock"  # wt.sh `_wt_rm_paths`
        try:
            fd = os.open(lock, os.O_RDONLY)
        except FileNotFoundError:
            return False  # no removal ever ran for this name
        except OSError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        finally:
            os.close(fd)  # also releases a lock this call just took
        return False

    def remove(self, repo_dir: str, branch: str, live_sessions: list[str], timeout: float) -> dict:
        script = self.tool("wt", "wt.sh")
        if script is None:
            return {"result": "failed", "error": NOT_RUN}
        argv = [script, "rm", "--unattended", "--live-sessions", ",".join(live_sessions), repo_dir, branch]
        rc, _out, err = run_group(f"wt.sh rm {repo_dir} {branch}", argv, stage_result.stronghold_root(),
                                  min(timeout, limit_for(REMOVE_TIMEOUT)))
        if rc is None:
            return {"result": "timeout", "error": err}
        if rc == 0:
            return {"result": "removed", "error": ""}
        return {"result": "in-use" if rc == 4 else "failed", "error": err or f"wt.sh exited {rc}"}

    def stop_session(self, path: str, session_id: str, live_sessions: list[str], keep_stack: bool, timeout: float) -> dict:
        if stage_result.test_mode():
            script = seam_tool("wt-stop")
            if script is None:
                return {"result": "failed", "error": NOT_RUN}
            argv = [script]
        else:
            argv = [sys.executable, str(LIB_DIR / "wt_stop.py")]
        argv += ["stop", path, "--session", session_id, "--live-sessions", ",".join(live_sessions)]
        if keep_stack:
            argv.append("--keep-stack")
        argv.append("--json")
        return self.run_stop(path, argv, timeout)

    def stop_orphan(self, path: str, live_sessions: list[str], exclude_exes: tuple[str, ...], timeout: float) -> dict:
        if stage_result.test_mode():
            script = seam_tool("wt-stop")
            if script is None:
                return {"result": "failed", "error": NOT_RUN}
            argv = [script]
        else:
            argv = [sys.executable, str(LIB_DIR / "wt_stop.py")]
        argv += ["stop", path, "--unattended", "--live-sessions", ",".join(live_sessions)]
        for name in exclude_exes:
            argv += ["--exclude-exe", name]
        argv.append("--json")
        return self.run_stop(path, argv, timeout)

    def run_stop(self, path: str, argv: list[str], timeout: float) -> dict:
        rc, out, err = run_group(f"wt_stop {path}", argv, stage_result.stronghold_root(), min(timeout, limit_for(STOP_TIMEOUT)))
        if rc is None:
            return {"result": "timeout", "error": err}
        try:
            data = json.loads(out)
            result = data["result"]
        except (ValueError, KeyError, TypeError):
            return {"result": "failed", "error": err or f"wt_stop exited {rc} with an answer that cannot be read"}
        reason = data.get("reason") if isinstance(data.get("reason"), str) else ""
        if result not in STOP_RESULTS or (rc == 0) != (result in ("clear", "stopped")):
            return {"result": "failed", "error": err or reason or f"wt_stop exited {rc} with result {str(result)[:20]!r}"}
        return {"result": result, "error": reason}

    def close_issues(self, topic: str, timeout: float) -> dict:
        script = self.tool("plan-lifecycle", "plan-lifecycle.sh")
        if script is None:
            return {"result": "failed", "error": NOT_RUN}
        rc, _out, err = run_group(f"plan-lifecycle close-issues {topic}", [script, "close-issues", "stronghold", topic],
                                  stage_result.stronghold_root(), min(timeout, limit_for(ISSUE_CLOSE_TIMEOUT)))
        if rc is None:
            return {"result": "timeout", "error": err}
        if rc == 0:
            return {"result": "done", "error": ""}
        return {"result": "failed", "error": err or f"plan-lifecycle exited {rc}"}

    def registered_worktrees(self, repo: str, timeout: float) -> set[str] | None:
        """Real paths of the worktrees `git worktree list --porcelain` names for `repo`; None when that call fails."""
        rc, out, _err = run_group(f"git worktree list {repo}", ["git", "-C", repo, "worktree", "list", "--porcelain"],
                                  stage_result.stronghold_root(), min(timeout, limit_for(READ_TIMEOUT)))
        if rc != 0:
            return None
        return {os.path.realpath(line[len("worktree "):]) for line in out.splitlines() if line.startswith("worktree ")}

    def orphan_candidates(self, timeout: float) -> list[str] | None:
        if stage_result.test_mode() and stage_result.seam_env("STAGE_CHAIN_CLEANUP") is None:
            return None
        try:
            procs = wt_stop.scan_procs()
            jobs = wt_stop.load_jobs(procs)
        except wt_stop.ScanError as exc:
            log_call("orphan scan", "error", time.monotonic(), stage_result.mask(str(exc))[:MAX_REASON])
            return None
        own = wt_stop.ancestry()
        places = {p.cwd for p in procs if p.cwd and p.pid not in own and not is_shared_daemon(p)}
        places |= {j.cwd for j in jobs if j.cwd and j.state in wt_stop.ACTIVE}
        root = os.path.realpath(stage_result.stronghold_root())
        under: dict[str, set[str]] = {}
        for place in places:
            found = WORKTREE_DIR.match(place)
            if found is None:
                continue
            repo = found.group("repo")
            if os.path.realpath(repo) != root and os.path.dirname(os.path.realpath(repo)) != root:
                continue  # not a worktree of this stronghold or one of its sub-repos
            under.setdefault(repo, set()).add(f"{repo}/.claude/worktrees/{found.group('slug')}")
        orphans: list[str] = []
        for repo, paths in sorted(under.items()):
            registered = self.registered_worktrees(repo, timeout)
            if registered is None:
                return None  # the list cannot be read: no directory can be judged
            orphans += [path for path in sorted(paths) if not os.path.isdir(path) or os.path.realpath(path) not in registered]
        return orphans


class FakeCleanupWorld(CleanupWorld):
    """Test double: scripted answers, every call recorded in `calls`. `worktrees` maps (repo_dir, branch) to the lookup
    answer, `prs` the same to the PR answer, `heads` and `porcelains` map a path; `removal` is the answer of `remove`
    (or a list of them, one per call); `after_remove` is called with (repo_dir, branch) when a removal succeeds."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.on = True
        self.worktrees: dict[tuple[str, str], dict] = {}
        self.prs: dict[tuple[str, str], dict] = {}
        self.heads: dict[str, str | None] = {}
        self.porcelains: dict[str, str | None] = {}
        self.sessions: dict[str, str] | None = {}
        self.running: dict[str, bool | None] = {}
        self.removal: dict | list[dict] = {"result": "removed", "error": ""}
        self.before_remove = None  # test hook: called with (repo_dir, branch) just before `remove` answers
        self.stopping: dict | list[dict] = {"result": "stopped", "error": ""}  # answer of `stop_session` (or one per call)
        self.before_stop = None  # test hook: called with (path, session_id) just before `stop_session` answers
        self.closing: dict | list[dict] = {"result": "done", "error": ""}  # answer of `close_issues` (or one per call)
        self.orphans: list[str] | None = []  # answer of `orphan_candidates` (None: unreadable)
        self.orphan_stopping: dict | list[dict] = {"result": "stopped", "error": ""}  # answer of `stop_orphan` (or one per call)

    def active(self) -> bool:
        return self.on

    def prs_for_branch(self, repo_dir: str, branch: str, timeout: float) -> dict:
        self.calls.append(("prs", repo_dir, branch))
        return dict(self.prs.get((repo_dir, branch), {"exit": 0, "prs": [], "error": ""}))

    def worktree_of(self, repo_dir: str, branch: str, timeout: float) -> dict:
        self.calls.append(("worktree", repo_dir, branch))
        return dict(self.worktrees.get((repo_dir, branch), {"kind": "none", "path": None, "error": ""}))

    def head(self, path: str, timeout: float) -> str | None:
        self.calls.append(("head", path))
        return self.heads.get(path)

    def porcelain(self, path: str, timeout: float) -> str | None:
        self.calls.append(("porcelain", path))
        return self.porcelains.get(path, "")

    def live_session_cwds(self, timeout: float) -> dict[str, str] | None:
        self.calls.append(("sessions",))
        return None if self.sessions is None else dict(self.sessions)

    def delete_running(self, repo_dir: str, path: str, timeout: float) -> bool | None:
        self.calls.append(("running", path))
        return self.running.get(path, False)

    def remove(self, repo_dir: str, branch: str, live_sessions: list[str], timeout: float) -> dict:
        self.calls.append(("remove", repo_dir, branch, tuple(live_sessions)))
        if self.before_remove is not None:
            self.before_remove(repo_dir, branch)
        answer = self.removal.pop(0) if isinstance(self.removal, list) else self.removal
        return dict(answer)

    def stop_session(self, path: str, session_id: str, live_sessions: list[str], keep_stack: bool, timeout: float) -> dict:
        self.calls.append(("stop", path, session_id, tuple(live_sessions), keep_stack))
        if self.before_stop is not None:
            self.before_stop(path, session_id)
        answer = self.stopping.pop(0) if isinstance(self.stopping, list) else self.stopping
        return dict(answer)

    def close_issues(self, topic: str, timeout: float) -> dict:
        self.calls.append(("close-issues", topic))
        answer = self.closing.pop(0) if isinstance(self.closing, list) else self.closing
        return dict(answer)

    def orphan_candidates(self, timeout: float) -> list[str] | None:
        self.calls.append(("orphans",))
        return None if self.orphans is None else list(self.orphans)

    def stop_orphan(self, path: str, live_sessions: list[str], exclude_exes: tuple[str, ...], timeout: float) -> dict:
        self.calls.append(("stop-orphan", path, tuple(live_sessions), tuple(exclude_exes)))
        answer = self.orphan_stopping.pop(0) if isinstance(self.orphan_stopping, list) else self.orphan_stopping
        return dict(answer)


# ----------------------------------------------------------------------------- pure checks

def entry_key(entry: dict) -> tuple:
    return entry["repo_dir"], entry["branch"], entry["pr"]


def holding_session(chain: dict, queued_at: int) -> bool:
    """Does a session of this chain hold the worktree? One that is not closed and started before the entry was queued
    (the `at` of its first entry; a missing `at` counts as before). Listed or gone for fewer than GONE_TICKS_TO_CLOSE ticks, waiting for an
    answer, with no `session_id`: all the same, until the watcher sets `closed_at`. A session started at or after
    `queued_at` does not hold it. The listed cwd cannot show this: chain sessions are listed in `~/code`."""
    first: dict[object, object] = {}
    still_open = set()
    for index, entry in enumerate(chain["sessions"]):
        sid = entry.get("session_id")
        key = sid if isinstance(sid, str) and sid else f"#{index}"
        first.setdefault(key, entry.get("at"))
        if not stage_chain.is_int(entry.get("closed_at")):
            still_open.add(key)
    return any(not stage_chain.is_int(first[key]) or first[key] < queued_at for key in still_open)


def uses_branch(other: dict, chain: dict, entry: dict) -> str | None:
    """Why `other` (a chain that is not terminal and not this one) uses the entry's branch, or None. A chain with no PR
    yet is seen through its plan's `branch:`; an unreadable plan of a chain of the same repository keeps the worktree."""
    repo_dir, branch = entry["repo_dir"], entry["branch"]
    for repo_key, branch_key in (("pr_repo_dir", "pr_branch"), ("wait_repo_dir", "wait_branch")):
        if (other.get(repo_key), other.get(branch_key)) == (repo_dir, branch):
            return "follows the PR"
    for item in other.get("cleanup") or []:
        # the same merged PR, or a chain that sorts after this one, never defers: two chains must not wait on each other
        if item.get("state") == "pending" and (item["repo_dir"], item["branch"]) == (repo_dir, branch) \
                and item["pr"] != entry["pr"] and other["chain_id"] < chain["chain_id"]:
            return "has it queued for removal"
    if other["repo"] != chain["repo"]:
        return None
    if other.get("split_branch") == branch:
        return "splits it"
    try:
        plan = stage_result.find_plan(other["repo"], other["plan"])
        if plan is None:
            return "has a plan that cannot be read"
        return "plans it" if stage_result.plan_branch(plan) == branch else None
    except Exception as exc:  # noqa: BLE001 - whatever stops the plan from being read keeps the worktree
        return f"has a plan that cannot be read ({type(exc).__name__})"


def other_chain_using(chain: dict, chains: list[dict], entry: dict) -> str | None:
    for other in chains:
        if other["chain_id"] == chain["chain_id"] or other["state"] in stage_chain.TERMINAL:
            continue
        why = uses_branch(other, chain, entry)
        if why:
            return f"chain {other['chain_id']} {why}"
    return None


def inside(cwd: str, path: str) -> bool:
    base = os.path.realpath(path)
    there = os.path.realpath(cwd) if cwd else ""
    return bool(there) and (there == base or there.startswith(base + "/"))


def repo_root(repo_dir: str) -> Path:
    root = stage_result.stronghold_root()
    return root if repo_dir == "stronghold" else root / repo_dir


def worktree_path_problem(repo_dir: str, path: str) -> str | None:
    """Why `path` is not a removable worktree of the repository (None when it is: a direct child of its
    `.claude/worktrees/`, never the primary clone)."""
    base = repo_root(repo_dir) / ".claude" / "worktrees"
    real = Path(os.path.realpath(path))
    if real.parent != Path(os.path.realpath(base)):
        return "the worktree is not under the repository's .claude/worktrees"
    return None


def backoff(attempts: int) -> int:
    """Seconds until the next try after the `attempts`-th failure: 300, 600, 1200 ..."""
    return DEFER_S * 2 ** max(attempts - 1, 0)


# ----------------------------------------------------------------------------- the pass

class Verdict:
    """What the checks decided about one entry: `defer` (in use: wait, count nothing), `kept` (unsafe for good), `fail`
    (a read failed: counts an attempt), `done` (nothing to remove), `held` (no time or switched off: change nothing) or
    `remove` (every check holds)."""

    def __init__(self, kind: str, reason: str = "", live: list[str] | None = None) -> None:
        self.kind, self.reason, self.live = kind, stage_result.mask(" ".join(reason.split()))[:MAX_REASON], live or []
        self.path: str | None = None  # of a `remove` verdict: the checkout that was judged and the HEAD it was at
        self.head: str | None = None


class CleanupPass:
    def __init__(self, world: CleanupWorld, now: int, deadline: float, budget: float) -> None:
        self.world, self.now, self.deadline, self.budget = world, now, deadline, budget

    # --- time
    def left(self) -> float:
        return self.deadline - time.monotonic() - self.budget * RESERVE_SHARE

    def have_time(self) -> bool:
        return self.left() >= self.budget * MIN_WORK_SHARE

    def timeout(self) -> float:
        """What one call may take: what is left before the alert reserve (the call itself caps it further)."""
        left = self.left()
        if left <= 0:
            raise OutOfTime
        return left

    # --- the pass
    def run(self) -> None:
        for chain, chains, entry in self.due():
            if store.launch_hold() or not self.have_time():
                return
            try:
                self.one(chain, chains, entry)
            except OutOfTime:
                continue  # held: nothing was counted
            except (store.LockBusy, store.StoreError, OSError) as exc:
                self.log_quiet(chain, entry, "held", f"state not recorded ({type(exc).__name__})")

    def due(self) -> list[tuple[dict, list[dict], dict]]:
        """(chain, every chain, entry) of each pending entry whose time has come, read under the state lock."""
        try:
            with store.locked(wait=APPLY_LOCK_WAIT):
                chains, bad = store.load_chains()
        except (store.LockBusy, store.StoreError):
            return []
        if bad:  # a chain file that cannot be read may follow a branch: nothing is removed until every file reads
            print(f"stage-chain: worktree cleanup waits: {len(bad)} chain file(s) unreadable", file=sys.stderr)
            return []
        return [(c, chains, e) for c in chains for e in c.get("cleanup") or []
                if e["state"] == "pending" and e["next_at"] <= self.now]

    def one(self, chain: dict, chains: list[dict], entry: dict) -> None:
        verdict = self.judge(chain, chains, entry)
        if verdict.kind == "held":
            return
        if verdict.kind == "remove":
            self.remove(chain, entry, verdict)
        elif verdict.kind == "defer":
            self.record(chain, entry, {"next_at": self.now + DEFER_S, "reason": verdict.reason}, "deferred", verdict.reason,
                        quiet=True)
        elif verdict.kind == "done":
            self.record(chain, entry, {"state": "done", "reason": verdict.reason}, "done", verdict.reason)
        elif verdict.kind == "kept":
            self.record(chain, entry, {"state": "kept", "reason": verdict.reason}, "kept", verdict.reason)
        else:
            self.fail(chain, entry, verdict.reason)

    def judge(self, chain: dict, chains: list[dict], entry: dict) -> Verdict:
        repo_dir, branch = entry["repo_dir"], entry["branch"]
        found = self.world.worktree_of(repo_dir, branch, self.timeout())
        if found["error"]:
            return Verdict("fail", f"the worktree could not be looked up: {found['error']}")
        if found["kind"] == "none":
            return Verdict("done", "the worktree is already gone")
        path = found["path"]
        if found["kind"] == "primary":
            return Verdict("kept", "the branch is checked out in the primary clone")
        running = self.world.delete_running(repo_dir, path, self.timeout())
        if running is not False:
            return Verdict("defer", "a removal of the worktree is still running" if running
                           else "could not tell whether a removal is running")
        if holding_session(chain, entry["queued_at"]):
            return Verdict("defer", "a session of this chain that started before the merge is still open")
        other = other_chain_using(chain, chains, entry)
        if other:
            return Verdict("defer", other)
        problem = worktree_path_problem(repo_dir, path)
        if problem:
            return Verdict("kept", problem)
        return self.judge_checkout(entry, path)

    def judge_checkout(self, entry: dict, path: str) -> Verdict:
        """The checks that read the PR and the checkout: one MERGED PR at exactly what is checked out, nothing
        uncommitted, nothing running inside."""
        prs = self.world.prs_for_branch(entry["repo_dir"], entry["branch"], self.timeout())
        if prs["error"] or prs["exit"] != 0:
            return Verdict("fail", f"the PR could not be read: {prs['error'] or 'gh failed'}")
        if len(prs["prs"]) != 1:
            return Verdict("kept", f"{len(prs['prs'])} PRs found for the branch, not exactly one")
        pr = prs["prs"][0]
        if pr["state"] != "MERGED" or pr["number"] != entry["pr"]:
            return Verdict("kept", f"PR {pr['number']} is {pr['state']}, not the merged PR {entry['pr']}")
        if entry["head"] is not None and pr["head"] != entry["head"]:
            return Verdict("kept", "the merged PR's head is not the head recorded at the merge")
        head = self.world.head(path, self.timeout())
        if head is None:
            return Verdict("fail", "the worktree's HEAD could not be read")
        if head != pr["head"]:
            return Verdict("kept", "the worktree is not at the merged PR's head")
        dirty = self.world.porcelain(path, self.timeout())
        if dirty is None:
            return Verdict("fail", "the worktree's git status could not be read")
        if dirty:
            return Verdict("kept", "the worktree has uncommitted changes")
        cwds = self.world.live_session_cwds(self.timeout())
        if cwds is None:
            return Verdict("fail", "the session list could not be read")
        if any(inside(cwd, path) for cwd in cwds.values()):
            return Verdict("defer", "a live session works inside the worktree")
        if store.launch_hold() or not self.have_time():
            return Verdict("held")  # rechecked right before the removal
        verdict = Verdict("remove", live=sorted(cwds))
        verdict.path, verdict.head = path, head
        return verdict

    # --- the outcomes
    def remove(self, chain: dict, entry: dict, verdict: Verdict) -> None:
        """Count the attempt and save it, remove, then record the outcome."""
        first = entry["attempts"] + 1
        if not self.record(chain, entry, {"attempts": first, "next_at": self.now + backoff(first)}, None, ""):
            return  # the entry or the lock is gone: nothing is removed
        if self.left() < MIN_REMOVE_S:  # too little time to let `wt.sh rm` stop what it must: not started, attempt given back
            self.record(chain, entry, {"attempts": first - 1, "next_at": self.now + DEFER_S}, None, "")
            return
        if self.world.head(verdict.path, self.timeout()) != verdict.head or self.world.porcelain(verdict.path, self.timeout()):
            # `wt.sh rm` finds the worktree again by branch: the checkout judged must still be as it was
            self.record(chain, entry, {"attempts": first - 1, "next_at": self.now + DEFER_S,
                                       "reason": "the worktree changed while it was being checked"}, "deferred",
                        "the worktree changed while it was being checked", quiet=True)
            return
        answer = self.world.remove(entry["repo_dir"], entry["branch"], verdict.live, self.timeout_or_zero())
        if answer["result"] == "removed":
            self.record(chain, entry, {"state": "done", "reason": "removed"}, "done", "removed")
        elif answer["result"] == "in-use":
            self.record(chain, entry, {"attempts": first - 1, "next_at": self.now + DEFER_S,
                                       "reason": "the removal found the worktree in use"}, "deferred",
                        f"in use: {answer['error']}", quiet=True)
        else:
            self.fail(chain, entry, f"the removal {answer['result']}: {answer['error']}", counted=first)

    def timeout_or_zero(self) -> float:
        return max(self.left(), 0.0)

    def fail(self, chain: dict, entry: dict, reason: str, counted: int | None = None) -> None:
        """A failed read or removal. A removal's attempt was already counted (`counted`); a read's is counted now."""
        attempts = counted if counted is not None else entry["attempts"] + 1
        text = stage_result.mask(" ".join(reason.split()))[:MAX_REASON]
        if attempts >= stage_chain.CLEANUP_MAX_ATTEMPTS:
            self.record(chain, entry, {"attempts": attempts, "state": "gave-up", "reason": text}, "gave-up", text)
        else:
            self.record(chain, entry, {"attempts": attempts, "next_at": self.now + backoff(attempts), "reason": text},
                        "retry", text)

    # --- recording
    def record(self, chain: dict, entry: dict, change: dict, outcome: str | None, reason: str, quiet: bool = False) -> bool:
        """Apply `change` to the entry as it is on disk now (under the state lock, the chain reloaded) and log `outcome`.
        False when the chain or the entry is gone or no longer pending, or the lock was busy: nothing is applied."""
        with store.locked(wait=APPLY_LOCK_WAIT):
            try:
                fresh = store.load_chain(chain["chain_id"])
            except store.StoreError:
                return False
            target = next((e for e in fresh.get("cleanup") or [] if entry_key(e) == entry_key(entry)), None)
            if target is None or target["state"] != "pending":
                return False
            target.update(change)
            store.save_chain(fresh)
            if outcome is not None and (not quiet or self.quiet_ok(self.entry_log_key(chain, entry), reason)):
                store.append_events_quietly([self.cleanup_event(chain, entry, outcome, reason)])
        return True

    def quiet_ok(self, key: str, reason: str) -> bool:
        """`store.should_log` for the full throttle `key` that cannot raise: True (log it) when the throttle fails."""
        try:
            return store.should_log(key, reason, self.now)
        except Exception:  # noqa: BLE001 - logging is never a reason to stop
            return True

    @staticmethod
    def entry_log_key(chain: dict, entry: dict) -> str:
        return f"cleanup:{chain['chain_id']}:{entry['pr']}"

    def cleanup_event(self, chain: dict, entry: dict, outcome: str, reason: str) -> dict:
        return {"ts": self.now, "chain": chain["chain_id"], "event": "worktree-cleanup",
                "repo_dir": entry["repo_dir"], "branch": entry["branch"], "outcome": outcome,
                "reason": reason[:MAX_REASON]}

    def log_quiet(self, chain: dict, entry: dict, outcome: str, reason: str) -> None:
        if self.quiet_ok(self.entry_log_key(chain, entry), reason):
            store.append_events_quietly([self.cleanup_event(chain, entry, outcome, reason)], rotate=False)


def run_cleanup(world: CleanupWorld, now: int, deadline: float, budget: float) -> None:
    """One removal pass over every chain's due `cleanup` entries, finished chains included. `deadline` is the tick's end
    (monotonic) and `budget` its length: no call outlives what is left before the alert reserve, and an entry's work
    starts only with a third of the budget left. Does nothing while the kill switch is set or under the test seams with no
    stub named. Never raises for a failed call; the caller wraps it for anything else."""
    if not world.active() or store.launch_hold():
        return
    CleanupPass(world, now, deadline, budget).run()


# ----------------------------------------------------------------------------- the stage-end stop

def stage_candidates(chain: dict, sid: str, now: int) -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
    """Where the closed session worked: the (repo_dir, branch) pairs to look up (the stage's own newest record written
    by that session first, then the plan's frontmatter `branch:`), and the (repo_dir, slug) of the frontmatter
    `worktree:` for a worktree the branch lookup no longer finds. An unreadable plan only drops its part."""
    pairs: list[tuple[str, str]] = []
    try:
        mine = [rec for _path, rec in stage_result.iter_records(chain["repo"], chain["plan"], now)
                if rec.get("session_id") == sid]
    except (KeyError, TypeError, ValueError, OSError) as exc:
        log_call(f"stage records of {chain['plan']}", "unreadable", time.monotonic(), type(exc).__name__)
        mine = []
    if mine and all(isinstance(mine[-1].get(k), str) and stage_chain.SAFE_ARG.match(mine[-1][k])
                    for k in ("repo_dir", "branch")):
        pairs.append((mine[-1]["repo_dir"], mine[-1]["branch"]))
    try:
        plan = stage_result.find_plan(chain["repo"], chain["plan"])
        front = plan_parse.parse_plan(plan).frontmatter if plan is not None else {}
        found = stage_result.find_repo_dir(chain["repo"], plan)
    except (stage_result.Ambiguous, OSError, ValueError) as exc:
        log_call(f"plan of {chain['plan']}", "unreadable", time.monotonic(), type(exc).__name__)
        return pairs, None
    branch = str(front.get("branch") or "").strip()
    if branch and found is not None and (found[0], branch) not in pairs:
        pairs.append((found[0], branch))
    name = Path(str(front.get("worktree") or "").strip()).name
    slug = (found[0], name) if name and found is not None and found[0] != "~/code" else None
    return pairs, slug


def has_open_entry(entries: list[dict], sid: str) -> bool:
    return any(e.get("session_id") == sid and not stage_chain.is_int(e.get("closed_at")) for e in entries)


def has_live_open(entries: list[dict], live: dict[str, str]) -> bool:
    return any(e.get("session_id") in live and not stage_chain.is_int(e.get("closed_at")) for e in entries)


def keeps_stack(chain: dict, chains: list[dict], index: int, live: dict[str, str], path: str, repo_dir: str,
                branch: str) -> bool:
    """Is another live session working in the worktree? `live` is every listed, not gone session; the closed one is
    not in it. Yes when a listed cwd is at or below the worktree, when a later session of this chain is open and live
    (chain sessions are listed in `~/code` while they work in a worktree), or when an unfinished chain of the same repo
    and branch has an open live session."""
    if any(inside(cwd, path) for cwd in live.values()) or has_live_open(chain["sessions"][index + 1:], live):
        return True
    same = {"repo_dir": repo_dir, "branch": branch, "pr": 0}
    return any(other["chain_id"] != chain["chain_id"] and other["state"] not in stage_chain.TERMINAL
               and has_live_open(other["sessions"], live) and uses_branch(other, chain, same) is not None
               for other in chains)


class StopPass(CleanupPass):
    """Stops what a closed stage session started inside the chain's worktree (`wt_stop.py`); `run_stage_stops` is the
    entry point. No state lock is held across a call, and the only thing that changes in a chain is the entry's
    `stopped_inside` and `stop_attempts`."""

    def run(self) -> None:
        for chain, chains, index in self.due_stops():
            if store.launch_hold() or not self.have_time():
                return
            try:
                self.one(chain, chains, index)
            except OutOfTime:
                continue  # held: nothing was counted
            except (store.LockBusy, store.StoreError, OSError) as exc:
                print(f"stage-chain: stage stop not recorded ({type(exc).__name__}) chain {chain['chain_id']}", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001 - one entry that cannot be judged must not block the ones after it
                with contextlib.suppress(store.LockBusy, store.StoreError, OSError):
                    self.finish(chain, index, "error", f"the stop could not be judged: {type(exc).__name__}", count=True)

    def due_stops(self) -> list[tuple[dict, list[dict], int]]:
        """(chain, every chain, entry index) of each closed entry with a stop still to try, read under the state lock."""
        try:
            with store.locked(wait=APPLY_LOCK_WAIT):
                chains, bad = store.load_chains()
        except (store.LockBusy, store.StoreError):
            return []
        if bad:  # whether another chain works in the worktree cannot be told
            print(f"stage-chain: stage stops wait: {len(bad)} chain file(s) unreadable", file=sys.stderr)
            return []
        return [(c, chains, i) for c in chains for i, e in enumerate(c["sessions"]) if self.pending(e)]

    def pending(self, entry: dict) -> bool:
        """A closed entry whose mark is not final, with attempts left, set on an earlier tick than this one (so a session
        the watcher has just stopped has had time to read as gone). A retry after a non-final result waits DEFER_S from
        that result, so the attempts are spread over time and not used up within a few ticks."""
        mark = entry.get("stopped_inside")
        if not (isinstance(mark, dict) and mark.get("result") not in STOP_FINAL and stage_chain.is_int(entry.get("closed_at"))
                and stage_chain.is_int(entry.get("stop_attempts")) and entry["stop_attempts"] < MAX_STOP_ATTEMPTS
                and self.now > entry["closed_at"]):
            return False
        return not stage_chain.is_int(mark.get("at")) or self.now - mark["at"] >= DEFER_S

    def fresh(self, chain: dict, index: int) -> tuple[dict, list[dict], int] | None:
        """The chains as they are on disk now, with the entry found again (same session and close time, still pending):
        a resume saved since `due_stops` read them is seen. None when nothing can be told or the entry is gone."""
        old = chain["sessions"][index]
        with store.locked(wait=APPLY_LOCK_WAIT):
            chains, bad = store.load_chains()
        now_chain = next((c for c in chains if c["chain_id"] == chain["chain_id"]), None)
        if bad or now_chain is None:
            return None
        found = next((i for i, e in enumerate(now_chain["sessions"]) if e.get("session_id") == old.get("session_id")
                      and e.get("closed_at") == old.get("closed_at") and self.pending(e)), None)
        return None if found is None else (now_chain, chains, found)

    def one(self, chain: dict, chains: list[dict], index: int) -> None:
        current = self.fresh(chain, index)
        if current is None:
            return
        chain, chains, index = current
        sid = chain["sessions"][index].get("session_id")
        if not isinstance(sid, str) or not sid:
            self.finish(chain, index, "skipped", "the entry has no session id")
            return
        if has_open_entry(chain["sessions"][index + 1:], sid):
            self.finish(chain, index, "reopened", "the chain resumed the session")
            return
        cwds = self.world.live_session_cwds(self.timeout())
        if cwds is None:
            return  # unreadable: held, nothing counted
        if sid in cwds:
            self.finish(chain, index, "reopened", "the session is listed again")
            return
        kind, where, repo_dir, branch = self.resolve(chain, sid)
        if kind == "unresolved":
            self.finish(chain, index, "unresolved", where)
            return
        if kind == "error":
            self.finish(chain, index, "error", where, count=True)
            return
        # a worktree found only by the plan's `worktree:` name has no branch to match other chains on: keep the stack
        keep = not branch or keeps_stack(chain, chains, index, cwds, where, repo_dir, branch)
        if store.launch_hold() or not self.have_time():
            return  # held, rechecked right before the call
        given = self.timeout_or_zero()
        if given < MIN_STOP_S:
            return  # too little of the tick is left for a stop to finish: held, nothing counted
        answer = self.world.stop_session(where, sid, sorted(cwds), keep, given)
        # a stop started with at least MIN_STOP_S left was given a real chance: a timeout counts as an attempt, so a
        # hung stop reaches MAX_STOP_ATTEMPTS (a smaller allowance never starts one, above)
        self.finish(chain, index, answer["result"], answer["error"], count=True)

    def resolve(self, chain: dict, sid: str) -> tuple[str, str, str, str]:
        """("ok", path, repo_dir, branch), ("unresolved", why, "", "") or ("error", why, "", "")."""
        pairs, slug = stage_candidates(chain, sid, self.now)
        for repo_dir, branch in pairs:
            found = self.world.worktree_of(repo_dir, branch, self.timeout())
            if found["error"]:
                return "error", f"the worktree could not be looked up: {found['error']}", "", ""
            if found["kind"] == "primary":
                return "unresolved", "the branch is checked out in the primary clone", "", ""
            if found["kind"] == "linked":
                problem = worktree_path_problem(repo_dir, found["path"])
                return ("unresolved", problem, "", "") if problem else ("ok", found["path"], repo_dir, branch)
        if slug is not None:
            path = repo_root(slug[0]) / ".claude" / "worktrees" / slug[1]
            if path.is_dir():
                problem = worktree_path_problem(slug[0], str(path))
                return ("unresolved", problem, "", "") if problem else ("ok", str(path), slug[0], pairs[-1][1] if pairs else "")
        return "unresolved", "no worktree resolves for the stage's branch or plan", "", ""

    def finish(self, chain: dict, index: int, result: str, reason: str, count: bool = False) -> None:
        """Record the result on the entry as it is on disk now (under the state lock, the chain reloaded) and log it. A
        final result always logs (`clear` aside); a non-final one is rate limited, so a stuck stop retried twice logs once."""
        entry = chain["sessions"][index]
        text = stage_result.mask(" ".join(reason.split()))[:MAX_REASON]
        with store.locked(wait=APPLY_LOCK_WAIT):
            try:
                fresh = store.load_chain(chain["chain_id"])
            except store.StoreError:
                return
            target = next((e for e in fresh["sessions"] if e.get("session_id") == entry.get("session_id")
                           and e.get("closed_at") == entry.get("closed_at") and self.pending(e)), None)
            if target is None:
                return
            target["stopped_inside"] = {"result": result, "at": self.now}
            if count:
                target["stop_attempts"] += 1
            store.save_chain(fresh)
            stop_key = f"stage-stop:{chain['chain_id']}:{entry.get('session_id')}"
            if result != "clear" and (result in STOP_FINAL or self.quiet_ok(stop_key, f"{result}:{text}")):
                store.append_events_quietly([{"ts": self.now, "chain": chain["chain_id"], "event": "stage-stop",
                                              "session": str(entry.get("session_id") or "")[:8], "outcome": result,
                                              "reason": text}])


# ----------------------------------------------------------------------------- the issue-close safety net

class IssuePass(CleanupPass):
    """The safety net for a finished stronghold chain's topic: once the topic is in `completed/`, run
    `plan-lifecycle.sh close-issues stronghold <topic>` (safe and repeatable). The chain's `issue_close` (set when it
    finished) is the only thing that changes; a failure is retried with backoff, then `gave-up`, and never alerts."""

    def run(self) -> None:
        for chain in self.due_issues():
            if store.launch_hold() or not self.have_time():
                return
            try:
                self.one(chain)
            except OutOfTime:
                continue  # held: nothing was counted
            except (store.LockBusy, store.StoreError, OSError) as exc:
                print(f"stage-chain: issue close not recorded ({type(exc).__name__}) chain {chain['chain_id']}", file=sys.stderr)

    def due_issues(self) -> list[dict]:
        try:
            with store.locked(wait=APPLY_LOCK_WAIT):
                chains, _bad = store.load_chains()
        except (store.LockBusy, store.StoreError):
            return []
        return [c for c in chains if c["state"] == "finished" and c["repo"] == "stronghold" and not c["shadow"]
                and isinstance(c.get("issue_close"), dict) and c["issue_close"]["state"] == "pending"
                and c["issue_close"]["next_at"] <= self.now]

    def one(self, chain: dict) -> None:
        try:
            plan = stage_result.find_plan(chain["repo"], chain["plan"])
        except (stage_result.Ambiguous, OSError) as exc:
            self.fail(chain, f"the plan could not be found: {type(exc).__name__}")
            return
        if plan is None:
            self.fail(chain, "the plan file is not in open/ or completed/")
            return
        topic = plan.parent.name
        if plan.parent.parent.name == "open":
            if self.now - chain["state_since"] >= ISSUE_OPEN_GIVE_UP_S:
                self.apply(chain, {"state": "skipped", "reason": "the topic is still in open/"}, "skipped",
                            "the topic is still in open/ a day after the chain finished")
            else:
                self.apply(chain, {"next_at": self.now + ISSUE_OPEN_DEFER_S}, None, "")
            return
        timeout = self.timeout()
        if store.launch_hold() or not self.have_time():
            return  # held, rechecked right before the call
        answer = self.world.close_issues(topic, timeout)
        if answer["result"] == "done":
            self.apply(chain, {"state": "done"}, "done", f"issues of {topic} closed")
        else:
            self.fail(chain, f"close-issues {answer['result']}: {answer['error']}")

    def fail(self, chain: dict, reason: str) -> None:
        attempts = chain["issue_close"]["attempts"] + 1
        text = stage_result.mask(" ".join(reason.split()))[:MAX_REASON]
        if attempts >= stage_chain.CLEANUP_MAX_ATTEMPTS:
            self.apply(chain, {"attempts": attempts, "state": "gave-up", "reason": text}, "gave-up", text)
        else:
            self.apply(chain, {"attempts": attempts, "next_at": self.now + backoff(attempts), "reason": text}, "retry", text)

    def apply(self, chain: dict, change: dict, outcome: str | None, reason: str) -> None:
        """Apply `change` to the chain's `issue_close` as it is on disk now (still pending) and log `outcome`."""
        with store.locked(wait=APPLY_LOCK_WAIT):
            try:
                fresh = store.load_chain(chain["chain_id"])
            except store.StoreError:
                return
            target = fresh.get("issue_close")
            if not isinstance(target, dict) or target.get("state") != "pending":
                return
            target.update(change)
            store.save_chain(fresh)
            if outcome is not None:
                store.append_events_quietly([{"ts": self.now, "chain": chain["chain_id"], "event": "issue-close",
                                              "outcome": outcome, "reason": reason[:MAX_REASON]}])


def run_issue_closes(world: CleanupWorld, now: int, deadline: float, budget: float) -> None:
    """One pass over the finished stronghold chains whose issue close is pending (see `IssuePass`). Same time rules as
    `run_cleanup`: nothing starts without a third of the budget left before the alert reserve, and the call's cap is what
    is left. Does nothing while the kill switch is set, in observe mode, or under the test seams with no stub named."""
    if not world.active() or store.launch_hold():
        return
    IssuePass(world, now, deadline, budget).run()


def run_stage_stops(world: CleanupWorld, now: int, deadline: float, budget: float) -> None:
    """One pass over the closed stage sessions whose stop is pending: `wt_stop.py` stops what each started inside its
    worktree (see `StopPass`). Same time rules as `run_cleanup`; does nothing while the kill switch is set, in observe
    mode, or under the test seams with no stub named. Never raises for a failed call; the caller wraps it."""
    if not world.active() or store.launch_hold():
        return
    StopPass(world, now, deadline, budget).run()
