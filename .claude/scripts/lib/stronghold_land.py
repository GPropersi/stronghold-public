#!/usr/bin/env python3
"""Core of stronghold-land.sh: lands a gated, reviewed stronghold branch on main and updates the live tree in
one locked step (stdlib plus the stage-chain modules). The cwd selects the checkout; the live tree is the
primary clone of the same repository (SL_LIVE_DIR overrides it).

    stronghold_land.py land <branch> [--plan <repo>/<plan>]
                                       cwd = the branch's worktree: fetch, merge a docs-class main (plans, changelog,
                                       notes; code on main refuses) and carry the gate pass over a changed gate
                                       tree (lib/land_carry.py, no lock; exit 75 queued, 90 too big alone), then lock,
                                       pre-check the hook rule and the live tree, pause chains, re-check the chain
                                       policy for --plan, push, ff the live tree, then close the plan's issue
                                       (a failed close warns with the retry command and still exits 0)
    stronghold_land.py revert          restore every code path to its content before the newest landing, then land it
    stronghold_land.py recover         finish a landing that pushed but did not update the live tree or write its
                                       landed record (writes the missing record, fast-forwards, resumes chains)

Landing file (lib/stage_chain_landing.py) pauses `stage-chain.sh tick` and `masters`: `running` while this
process works, `held` from just before the push until the live tree is updated (it stays `held` when the
fast-forward fails or this process dies after that point). It also stores branch, plan and origin_main so
`recover` can rebuild a landed record that was never written. Records: <git-common-dir>/stronghold-gate/
landed-<gate_tree>-<sha7>.json (written right after a successful push; keyed by the landed sha so a revert or
a second landing of an identical tree never overwrites an earlier record). Timestamped START/END with rc and
duration for every phase go to stderr and /tmp/claude/stronghold-land-<sha7>.txt.
Exit: 0 landed | 1 push refused | 3 precondition (incl. live tree cannot fast-forward) | 4 could not run
(lock, fetch, hook missing, pass wait timeout, push timeout, landed record not written).
Env: SL_STATE_DIR (land.lock dir), SL_LOCK_WAIT (120), SL_PASS_WAIT (330), SL_PUSH_TIMEOUT (180),
SL_LIVE_DIR, SL_LOG_DIR, SL_WORKTREES_DIR (revert), SL_SYSTEMCTL, SL_STAGE_CHAIN (the stage-chain.sh used for
the policy check, default the script next to this one), SL_PLAN_LIFECYCLE (the plan-lifecycle.sh used to close
the plan, default likewise), SL_POLICY_TIMEOUT (60), plus the gate's SG_* variables.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import land_carry  # noqa: E402
import main_merge  # noqa: E402
import stage_chain_alerts as alerts  # noqa: E402
import stage_chain_landing as landing  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stronghold_gate as gate  # noqa: E402
import stronghold_land_units as units  # noqa: E402
import stronghold_paths  # noqa: E402
import stronghold_prepush as prepush  # noqa: E402

MAIN_REF = "refs/heads/main"
PLAN_ARG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
SCRIPT = LIB_DIR.parent / "stronghold-land.sh"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"  # the same variable `stage-chain.sh policy` reads
FF_TIMEOUT = 120


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def timestamp() -> str:
    return gate.now_iso(precise=True)


class Run:
    """Timestamped phase log on stderr and in /tmp/claude/stronghold-land-<tag>.txt (never fails the landing)."""

    def __init__(self, tag: str) -> None:
        folder = Path(os.environ.get("SL_LOG_DIR") or "/tmp/claude")
        self.path = folder / f"stronghold-land-{tag}.txt"
        with contextlib.suppress(OSError):
            folder.mkdir(parents=True, exist_ok=True)

    def say(self, text: str) -> None:
        line = f"{timestamp()} stronghold-land: {text}"
        print(line, file=sys.stderr)
        with contextlib.suppress(OSError), self.path.open("a") as handle:
            handle.write(line + "\n")

    @contextlib.contextmanager
    def phase(self, name: str):
        started, code = time.monotonic(), 0
        self.say(f"{name} START")
        try:
            yield
        except gate.Stop as stop:
            code = stop.code
            raise
        except BaseException:
            code = 1
            raise
        finally:
            self.say(f"{name} END rc={code} duration={time.monotonic() - started:.1f}s")


# ----------------------------------------------------------------------------- locks and paths

def state_dir() -> Path:
    return Path(os.environ.get("SL_STATE_DIR") or Path.home() / ".local" / "state" / "stronghold")


@contextlib.contextmanager
def land_lock(wait: float):
    """The land lock (`stronghold-sync.sh` takes the same file). Exit 4 after `wait` seconds."""
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / "land.lock", os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise gate.Stop(4, f"the land lock {folder / 'land.lock'} is still held after {wait:g}s") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def live_dir(root: Path) -> Path:
    override = os.environ.get("SL_LIVE_DIR")
    if override:
        return Path(override)
    common = gate.git_out(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        raise gate.Stop(4, "cannot find the git common dir")
    return Path(os.path.realpath(common)).parent


def recovery_command() -> str:
    """Writes a missing landed record, fast-forwards the live tree and removes the landing file."""
    return f"{SCRIPT} recover (run it inside the stronghold checkout)"


# ----------------------------------------------------------------------------- checks

def merge_docs_main(root: Path) -> bool:
    """Merge a docs-class origin/main (plans, changelog, notes) into the branch; True when it moved HEAD.

    Any code change on main refuses (exit 3), as does a conflict; the checkout stays clean."""
    try:
        return main_merge.merge_docs_main(root) is not None
    except main_merge.MainMergeBlocked as exc:
        raise gate.Stop(3, exc.message) from None


def precheck_hook(root: Path, sha: str, origin_main: str) -> None:
    """Exactly what the pre-push hook will check, through the same functions."""
    try:
        prepush.check_ref(root, False, MAIN_REF, sha, origin_main)
    except prepush.Deny as exc:
        raise gate.Stop(3, f"the pre-push hook would refuse this push: {exc}") from None


def dirty_live_paths(live: Path) -> set[str]:
    result = gate.git(live, "status", "--porcelain", "-z", "--untracked-files=all")
    if result.returncode != 0:
        raise gate.Stop(3, f"cannot read the live tree status: {result.stderr.strip()[:200]}")
    paths, parts = set(), result.stdout.split("\0")
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.add(entry[3:])
        if entry[0] in "RC" or entry[1] in "RC":
            if index < len(parts):
                paths.add(parts[index])
            index += 1
    return paths


def check_live_on_main(live: Path) -> None:
    if gate.git(live, "rev-parse", "--is-inside-work-tree").returncode != 0:
        raise gate.Stop(3, f"{live} is not a git work tree")
    if gate.git_out(live, "symbolic-ref", "-q", "HEAD") != MAIN_REF:
        raise gate.Stop(3, f"the live tree {live} is not on main")


def live_main_message(live: Path, live_main: str, origin_main: str) -> str:
    """Why live main differs from origin/main, with the command that actually fixes the direction it differs in."""
    head = f"live main {live_main[:7]} differs from origin/main {origin_main[:7]}: "
    if gate.git(live, "merge-base", "--is-ancestor", origin_main, live_main).returncode == 0:
        return head + ("live main is AHEAD of origin/main (docs commits not pushed yet): run "
                       "`stronghold-sync.sh` first to push them, then land again")
    return head + f"update the live tree first (git -C {live} merge --ff-only origin/main)"


def check_live_tree(live: Path, root: Path, sha: str, origin_main: str) -> None:
    """The live tree must be able to fast-forward to `sha`; refusals happen before anything is pushed."""
    check_live_on_main(live)
    live_main = gate.git_out(live, "rev-parse", MAIN_REF)
    if live_main != origin_main:
        raise gate.Stop(3, live_main_message(live, live_main, origin_main))
    diff = gate.git(root, "diff", "--name-only", "--no-renames", "-z", origin_main, sha)
    incoming = {name for name in diff.stdout.split("\0") if name}
    clash = sorted(incoming & dirty_live_paths(live))
    if clash:
        raise gate.Stop(3, "the live tree has uncommitted or untracked files the landing would change: "
                           + ", ".join(clash[:8]) + (" ..." if len(clash) > 8 else ""))


# ----------------------------------------------------------------------------- pausing chains

def begin_landing(sha: str, recovery: str, meta: dict) -> None:
    state, data = landing.read()
    if state == "held":
        raise gate.Stop(3, f"a previous landing is still held ({landing.recovery_text(data)}): finish it first")
    if state == "running" and data.get("pid") != os.getpid() and landing.pid_alive(data.get("pid")):
        raise gate.Stop(4, f"another landing is running (pid {data.get('pid')})")
    landing.write("running", sha, recovery, meta)


def hold_passes(stack: contextlib.ExitStack) -> None:
    """Hold tick-lock and masters-lock: a pass already running finishes first, and none starts until released."""
    wait = env_float("SL_PASS_WAIT", 330.0)
    for name in ("tick-lock", "masters-lock"):
        try:
            stack.enter_context(store.locked(wait=wait, name=name))
        except store.LockBusy as exc:
            raise gate.Stop(4, f"a chain pass is still running ({exc}): nothing was pushed") from None


def alert_held(sha: str, what: str = "the live tree was not updated") -> None:
    """One needs-user alert, enqueued and flushed here because the paused tick cannot deliver it. Never raises."""
    try:
        stamp = store.now()
        alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": alerts.GLOBAL_STAGE,
                        "text": f"landing {sha[:7]} reached main but {what}; chains are paused",
                        "command": f"{SCRIPT} recover", "episode": f"landing-held@{sha[:7]}", "slot": "landing",
                        "urgent": True}, None, stamp)
        chains, bad = store.load_chains()
        events, error = alerts.flush(stamp, chains, bool(bad), alerts.RealSender())
        store.append_events_quietly(events)
        if error:
            print(f"stronghold-land: alert not delivered: {error}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - the alert is best effort; the held file already pauses chains
        print(f"stronghold-land: could not send the alert: {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)


# ----------------------------------------------------------------------------- the landing

def write_landed(root: Path, branch: str, sha: str, origin_main: str, plan: str | None = None,
                 recovered: bool = False) -> None:
    tree = stronghold_paths.gate_tree(root, sha)
    record = {
        "schema": gate.SCHEMA, "sha": sha, "gate_tree": tree, "branch": branch, "landed_at": timestamp(),
        "previous_main_sha": origin_main, "previous_gate_tree": stronghold_paths.gate_tree(root, origin_main),
    }
    if recovered:
        record["recovered"] = True  # written by `recover`, not by the landing process itself
    if plan:
        record["plan"] = plan  # readers match branch AND plan, so a reused branch name never matches an old landing
    gate.write_atomic(landed_path(root, tree, sha), record)


def landed_path(root: Path, tree: str, sha: str) -> Path:
    """`landed-<gate_tree>-<sha7>.json`: keyed by the landed sha so a record is never overwritten by another landing
    of the same tree (a revert lands the tree of an earlier landing). A sha7 clash with a different sha takes the
    full sha."""
    folder = gate.gate_dir(root)
    path = folder / f"landed-{tree}-{sha[:7]}.json"
    existing = gate.read_record(path)
    if path.exists() and not (existing and existing.get("sha") == sha):
        return folder / f"landed-{tree}-{sha}.json"
    return path


def refuse_planless_chain_land() -> None:
    """A session that belongs to a stage chain must land with `--plan`, or its authority would never be re-checked.
    No session id means the user's own terminal; a chain state that cannot be read counts as a chain session."""
    session = os.environ.get(SESSION_ENV, "")
    if not session:
        return
    try:
        owned = store.chain_owns_session(session)
    except (store.StoreError, OSError):
        owned = True
    if owned:
        raise gate.Stop(2, "this session belongs to a stage chain: land with `--plan <repo>/<plan>` so the chain's "
                           "authority is re-checked before the push")


def chain_authority(plan: str | None, run: Run) -> None:
    """Re-run the chain `policy` check for `--plan` once every lock is held, right before the push.

    Passes only on exit 0 with a JSON object, or exit 1 with an empty stderr (the user's own session, which
    `stage-chain.sh policy` never withdraws: deny_policy is silent for it). Every other result refuses the push
    (exit 1): a denial naming a chain session, a crash (any other exit code, or exit 1 with stderr), a timeout or an
    unreadable answer. Without `--plan` there is nothing to ask."""
    if not plan:
        return
    script = os.environ.get("SL_STAGE_CHAIN") or str(LIB_DIR.parent / "stage-chain.sh")
    timeout = env_float("SL_POLICY_TIMEOUT", 60.0)
    try:
        done = subprocess.run([script, "policy", plan], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise gate.Stop(1, f"chain authority could not be checked ({type(exc).__name__}): nothing was pushed") from None
    run.say(f"policy {plan} rc={done.returncode} {done.stderr.strip()[:120]}".rstrip())
    if done.returncode == 0:
        try:
            ok = isinstance(json.loads(done.stdout), dict)
        except ValueError:
            ok = False
        if not ok:
            raise gate.Stop(1, "chain authority answered without valid JSON: nothing was pushed")
        return
    if done.returncode == 1 and not done.stderr.strip():
        return  # silent denial: the user's own session
    if "policy denied for a chain session" in done.stderr:
        raise gate.Stop(1, "chain authority withdrawn while the landing waited for its locks: nothing was pushed")
    raise gate.Stop(1, f"chain authority check failed (exit {done.returncode}: {done.stderr.strip()[:120]}): "
                       "nothing was pushed")


def close_landed_plan(plan: str | None, run: Run) -> None:
    """Close the landed plan's issue and update its status (`plan-lifecycle.sh close-plan`). A failure only warns and
    prints the exact retry command: the landing already happened."""
    if not plan:
        return
    repo, _, name = plan.partition("/")
    script = os.environ.get("SL_PLAN_LIFECYCLE") or str(LIB_DIR.parent / "plan-lifecycle.sh")
    retry = f"{script} close-plan {repo} {name}"
    try:
        done = subprocess.run([script, "close-plan", repo, name], capture_output=True, text=True, timeout=120)
        code, detail = done.returncode, (done.stderr.strip() or done.stdout.strip())[-200:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        code, detail = -1, type(exc).__name__
    run.say(f"close-plan {plan} rc={code} {detail}".rstrip())
    if code != 0:
        print(f"stronghold-land: warning: the plan's issue was not closed ({detail}); retry: {retry}", file=sys.stderr)


def push_main(root: Path, sha: str, recovery: str) -> None:
    timeout = env_float("SL_PUSH_TIMEOUT", 180.0)
    try:
        pushed = subprocess.run(["git", "push", "origin", f"{sha}:{MAIN_REF}"], cwd=root, capture_output=True,
                                text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise gate.Stop(4, f"git push timed out after {timeout:g}s: it may have reached main, so the landing stays "
                           f"held (chains paused); recover with: {recovery}") from None
    if pushed.returncode != 0:
        landing.remove()
        raise gate.Stop(1, "push refused: " + (pushed.stderr.strip() or pushed.stdout.strip())[-400:])


def restart_units(root: Path, sha: str, previous: str, run: Run) -> None:
    diff = gate.git(root, "diff", "--name-only", "--no-renames", "-z", previous, sha)
    changed = [n for n in diff.stdout.split("\0") if n and stronghold_paths.classify(n) == "code"]
    systemctl = os.environ.get("SL_SYSTEMCTL", "systemctl")
    for action in units.plan_restarts(root, sha, changed):
        if not action.user:
            run.say(f"restart needed (system unit): run `{' '.join(action.command())}`")
            continue
        steps = ([[systemctl, "--user", "daemon-reload"]] if action.reload else []) + [action.command(systemctl)]
        for command in steps:
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=60)
                run.say(f"{' '.join(command)} rc={result.returncode} {result.stderr.strip()[:120]}".rstrip())
            except (OSError, subprocess.TimeoutExpired) as exc:
                run.say(f"{' '.join(command)} failed: {type(exc).__name__}")


def fast_forward_live(live: Path, target: str) -> str | None:
    """Fast-forward the live tree to `target`. None on success, else the failure text (a timeout included)."""
    try:
        done = gate.git(live, "merge", "--ff-only", target, timeout=FF_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"git merge timed out after {FF_TIMEOUT}s"
    return None if done.returncode == 0 else done.stderr.strip()[:200]


def land(root: Path, branch: str, plan: str | None = None) -> int:
    """Without the lock: fetch, merge a docs main and carry the gate pass over a changed gate tree (its 75 and
    90 are this command's exit codes). Then land under the lock; when the merge made there changed the gate tree
    again, release the lock and carry again, at most MAX_ROUNDS times."""
    for _ in range(land_carry.MAX_ROUNDS):
        gate.check_checkout(root, branch)
        land_carry.prepare(root, branch)
        try:
            return land_locked(root, branch, plan)
        except land_carry.GateTreeMoved:
            continue
    raise gate.Stop(3, f"main gained notes {land_carry.MAX_ROUNDS} times while landing: run `land` again")


def land_locked(root: Path, branch: str, plan: str | None = None) -> int:
    sha = gate.git_out(root, "rev-parse", "HEAD")
    run = Run((sha or "unknown")[:7])
    started = False  # the landing file is ours and still `running`
    with contextlib.ExitStack() as stack:
        with run.phase("lock"):
            stack.enter_context(land_lock(env_float("SL_LOCK_WAIT", 120.0)))
        try:
            with run.phase("checks"):
                gate.check_checkout(root, branch)
                gate.check_hooks_path(root)
            with run.phase("fetch"):
                gate.fetch_main(root)
            gate.check_hook_file(root)
            with run.phase("merge"):
                if merge_docs_main(root) and land_carry.carry_pending(root):
                    raise land_carry.GateTreeMoved()
                gate.check_live_only(root)
            sha, origin_main = gate.git_out(root, "rev-parse", "HEAD"), gate.git_out(root, "rev-parse", f"origin/{gate.MAIN}")
            live = live_dir(root)
            recovery = recovery_command()
            meta = {"branch": branch, "plan": plan, "origin_main": origin_main}
            with run.phase("precheck"):
                precheck_hook(root, sha, origin_main)
                check_live_tree(live, root, sha, origin_main)
            begin_landing(sha, recovery, meta)
            started = True
            with run.phase("pause-chains"):
                hold_passes(stack)
            with run.phase("chain-authority"):
                chain_authority(plan, run)
        except BaseException:
            if started:
                landing.remove()
            raise
        landing.write("held", sha, recovery, meta)
        with run.phase("push"):
            push_main(root, sha, recovery)
        with run.phase("record"):
            try:
                write_landed(root, branch, sha, origin_main, plan)
            except (OSError, RuntimeError) as exc:
                alert_held(sha, "its landed record was not written")
                raise gate.Stop(4, f"{sha[:7]} is on main but its landed record could not be written ({exc}); "
                                   f"chains stay paused. Recover with: {recovery}") from None
        with run.phase("live-update"):
            failure = fast_forward_live(live, sha)
            if failure:
                alert_held(sha)
                raise gate.Stop(3, f"{sha[:7]} is on main but the live tree could not fast-forward "
                                   f"({failure}); chains stay paused. Recover with: {recovery}")
        landing.remove()
    restart_units(root, sha, origin_main, run)
    close_landed_plan(plan, run)
    print(f"landed {sha[:7]} on main; live tree updated")
    return 0


# ----------------------------------------------------------------------------- recover and revert

def recover_record(root: Path, data: dict, run: Run) -> bool:
    """Write the landed record a landing never wrote (it pushed, then died or failed). True when one was written.
    Only for a landing file whose sha is on origin/main and that no landed record names yet; needs the branch and
    origin_main the landing stored."""
    sha, previous, branch = str(data.get("sha")), str(data.get("origin_main")), data.get("branch")
    if not (prepush.SHA.match(sha) and prepush.SHA.match(previous) and isinstance(branch, str) and branch):
        run.say("recover: the landing file lacks sha, branch or origin_main: no landed record written")
        return False
    if gate.git(root, "merge-base", "--is-ancestor", sha, f"origin/{gate.MAIN}").returncode != 0:
        run.say(f"recover: {sha[:7]} is not on origin/main (the push never happened): no landed record written")
        return False
    if any(record.get("sha") == sha for _path, record in gate.landed_files(root)):
        return False
    plan = data.get("plan")
    write_landed(root, branch, sha, previous, plan if isinstance(plan, str) else None, recovered=True)
    run.say(f"recover: wrote the landed record for {sha[:7]}")
    return True


def cmd_recover() -> int:
    root = gate.checkout_root()
    run = Run("recover")
    live = live_dir(root)
    with land_lock(env_float("SL_LOCK_WAIT", 120.0)):
        with run.phase("fetch"):
            gate.fetch_main(live)
        _state, data = landing.read()
        wrote = False
        with run.phase("record"):
            if data:
                try:
                    wrote = recover_record(root, data, run)
                except (OSError, RuntimeError) as exc:
                    raise gate.Stop(4, f"cannot write the landed record: {exc}") from None
        with run.phase("live-update"):
            check_live_on_main(live)  # the landing file stays when the live tree is not on main
            failure = fast_forward_live(live, f"origin/{gate.MAIN}")
            if failure:
                raise gate.Stop(3, f"the live tree still cannot fast-forward: {failure}")
        landing.remove()
    if wrote and isinstance(data.get("plan"), str):
        close_landed_plan(data["plan"], run)
    print("landed record and live tree up to date; chains resume")
    return 0


def entries_by_path(entries: set[bytes]) -> dict[bytes, bytes]:
    return {entry.split(b"\t", 1)[1]: entry for entry in entries}


def restore_lines(now: set[bytes], before: set[bytes]) -> bytes:
    """`update-index --index-info -z` input restoring every code path of `now` to its `before` entry."""
    current, old = entries_by_path(now), entries_by_path(before)
    records = []
    for path, entry in sorted(old.items()):
        if current.get(path) != entry:
            mode, _kind, obj = entry.split(b"\t", 1)[0].split(b" ")
            records.append(mode + b" " + obj + b"\t" + path)
    for path in sorted(set(current) - set(old)):
        records.append(b"0 " + b"0" * 40 + b"\t" + path)
    return b"\0".join(records) + b"\0"


def worktree_for_revert(root: Path, live: Path, branch: str) -> Path:
    folder = Path(os.environ.get("SL_WORKTREES_DIR") or live / ".claude" / "worktrees")
    path = folder / branch.replace("/", "-")
    if path.exists() or gate.git(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0:
        raise gate.Stop(3, f"{path} or branch {branch} already exists: remove it (git worktree remove, git branch -D) first")
    added = gate.git(root, "worktree", "add", "--no-track", "-b", branch, str(path), f"origin/{gate.MAIN}")
    if added.returncode != 0:
        raise gate.Stop(4, f"cannot create the revert worktree: {added.stderr.strip()[:200]}")
    return path


def commit_restore(wt: Path, lines: bytes, landed: str, previous: str) -> str:
    update = subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=wt, input=lines, capture_output=True)
    if update.returncode != 0:
        raise gate.Stop(4, f"update-index failed: {update.stderr.decode(errors='replace')[:200]}")
    message = (f"Revert landing {landed[:7]}: restore code to {previous[:7]}\n\n"
               f"Restores every code path to its content at {previous}; document paths are unchanged.\n")
    commit = gate.git(wt, "commit", "--no-verify", "-q", "-m", message)
    if commit.returncode != 0:
        raise gate.Stop(4, f"commit failed: {commit.stderr.strip()[:200]}")
    gate.git(wt, "reset", "--hard", "-q", "HEAD")
    return gate.git_out(wt, "rev-parse", "HEAD")


def cmd_revert() -> int:
    root = gate.checkout_root()
    run = Run("revert")
    with run.phase("fetch"):
        gate.fetch_main(root)
    dated = [(p, r) for p, r in gate.landed_files(root) if isinstance(r.get("landed_at"), str)]
    if not dated:
        raise gate.Stop(3, "no landed record: there is nothing to revert")
    record_file, record = max(dated, key=lambda item: item[1]["landed_at"])
    landed, previous = str(record.get("sha")), str(record.get("previous_main_sha"))
    if gate.is_reverted(record) or not (prepush.SHA.match(landed) and prepush.SHA.match(previous)):
        raise gate.Stop(3, f"the newest landing {landed[:7]} is already reverted or its record is unreadable")
    now = prepush.code_entries(root, f"origin/{gate.MAIN}")
    at_landing, before = prepush.code_entries(root, landed), prepush.code_entries(root, previous)
    if now is None or at_landing is None or before is None:
        raise gate.Stop(3, "cannot read the code of the landing, its predecessor or origin/main")
    if now != at_landing:
        raise gate.Stop(3, f"revert needs the normal route: code changed on main after landing {landed[:7]}")
    if now == before:
        raise gate.Stop(3, "main's code already equals the code before the landing: nothing to revert")
    branch = f"stronghold/revert-{landed[:7]}"
    live = live_dir(root)
    with run.phase("worktree"):
        wt = worktree_for_revert(root, live, branch)
        commit_restore(wt, restore_lines(now, before), landed, previous)
    code = land(wt, branch)
    if code == 0:
        mark_reverted(record_file, landed, gate.git_out(wt, "rev-parse", "HEAD"))
        print(f"reverted landing {landed[:7]}; the revert worktree {wt} can be removed (make wt-rm)")
    return code


def mark_reverted(record_file: Path, landed: str, by: str) -> None:
    record = gate.read_record(record_file)
    if record and record.get("sha") == landed:
        record["reverted"] = {"at": timestamp(), "by": by}
        gate.write_atomic(record_file, record)


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 2 and argv[0] == "land":
            refuse_planless_chain_land()
            return land(gate.checkout_root(), argv[1])
        if len(argv) == 4 and argv[0] == "land" and argv[2] == "--plan" and PLAN_ARG.match(argv[3]):
            return land(gate.checkout_root(), argv[1], argv[3])
        if argv == ["revert"]:
            return cmd_revert()
        if argv == ["recover"]:
            return cmd_recover()
    except gate.Stop as stop:
        print(f"stronghold-land: {stop.message}", file=sys.stderr)
        return stop.code
    except subprocess.TimeoutExpired as exc:
        print(f"stronghold-land: {' '.join(map(str, exc.cmd))[:80]} timed out", file=sys.stderr)
        return 4
    print("usage: stronghold-land.sh land <branch> [--plan <repo>/<plan>] | revert | recover", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
