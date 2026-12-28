#!/usr/bin/env python3
"""host_stacks.py — map Docker compose stacks to worktrees/branches, and reap idle ones.

Subcommands (via host-status.sh / stack-reap.sh):
  status [--json]                     one row per compose project: containers, worktree, branch, idle time
  reap [--min-idle-hours H] [--dry-run]
                                      stop (never remove) the containers of idle worktree stacks
  stop <dir> [--reason R] [--dry-run] stop the running containers of every compose project whose working_dir
                                      is inside the worktree that <dir> belongs to (hostq calls this when a
                                      job is lost or cancelled: docker work outlives the job's process tree);
                                      --ids-file F records the stopped container ids
  start <ids-file> [--reason R]       start the containers a stop --ids-file recorded (a preempted job's rerun)

Idle time of a stack = now - the newest of these signals for its worktree:
  - mtime of every modified/untracked file (git status) and of the git index (stage/commit activity)
  - the newest hostq event (enqueue/start/end) whose cwd or label names the worktree
  - a live process whose cwd is inside the worktree (idle = 0)
A stack is reapable only when ALL hold: its working_dir is a git worktree under */.claude/worktrees/,
it has at least one running container, idle >= the minimum, and no hostq job for it is open (anything not
done/cancelled/lost/timeout, read from `hostq.sh status --json`; a job counts when its cwd is the worktree
or inside it, or its label names the slug). If the queue cannot be read, nothing is reaped
(reason=hostq-status-unavailable) and `hostq_open` reads true for every worktree stack, so host-status.sh
can show an open job that does not exist while hostq is down.
Reaping is `docker stop` only: containers, images, volumes and the worktree's files are untouched, so
`make up` brings the stack back and no in-progress code or data is lost. Hubs, primary clones and
non-worktree projects (scratch, prod-like) are never reaped.

Every reap decision (including skips with reasons) is logged to $STACK_REAP_LOG with UTC time, epoch,
project, idle seconds, the deciding state, rc and duration of each docker call.

Env: STACK_REAP_MIN_IDLE_HOURS (default 6), STACK_REAP_LOG (default ~/.local/state/hostq/reap.log),
     HOSTQ_EVENTS (default ~/.local/state/hostq/events.jsonl), STACK_DOCKER (docker binary, test seam),
     STACK_PROC_DIR (default /proc, test seam), STACK_DOCKER_TIMEOUT (default 120),
     HOSTQ_BIN (status command, default <scripts>/hostq.sh; honoured only under HOSTQ_NO_UNIT=1),
     HOSTQ_STATUS_TIMEOUT (seconds for `status --json`, default 10; invalid or <= 0 falls back to 10).
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

DOCKER = os.environ.get("STACK_DOCKER", "docker")
PROC = os.environ.get("STACK_PROC_DIR", "/proc")
EVENTS = os.environ.get(
    "HOSTQ_EVENTS", os.path.expanduser("~/.local/state/hostq/events.jsonl")
)
LOG = os.environ.get(
    "STACK_REAP_LOG", os.path.expanduser("~/.local/state/hostq/reap.log")
)
DOCKER_TIMEOUT = int(os.environ.get("STACK_DOCKER_TIMEOUT", "120"))
_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# the status command is a test seam: honoured only under HOSTQ_NO_UNIT=1, ignored otherwise
HOSTQ_BIN = (
    os.environ.get("HOSTQ_BIN") if os.environ.get("HOSTQ_NO_UNIT") == "1" and os.environ.get("HOSTQ_BIN") else None
) or os.path.join(_SCRIPTS, "hostq.sh")
# the states hostq.sh sets when a job is over; every other state counts as open (fail closed)
TERMINAL_STATES = ("done", "cancelled", "lost", "timeout")
WORKTREE_MARKER = "/.claude/worktrees/"
FMT = "{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Label \"com.docker.compose.project\"}}\t{{.Label \"com.docker.compose.project.working_dir\"}}"


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    now = int(time.time())
    line = f"{utc(now)} epoch={now} {msg}"
    print(line, file=sys.stderr)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        print(f"host_stacks: cannot write {LOG}: {exc}", file=sys.stderr)


def _status_timeout():
    raw = os.environ.get("HOSTQ_STATUS_TIMEOUT", "10")
    try:
        val = float(raw)
    except ValueError:
        val = 0
    if not val > 0 or val == float("inf"):
        log(f"bad HOSTQ_STATUS_TIMEOUT={raw!r}, using 10s")
        return 10.0
    return val


STATUS_TIMEOUT = _status_timeout()


def run(cmd, timeout=30):
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=False
    )


def list_containers():
    res = run([DOCKER, "ps", "-a", "--format", FMT], timeout=DOCKER_TIMEOUT)
    if res.returncode != 0:
        raise SystemExit(f"host_stacks: docker ps failed rc={res.returncode}: {res.stderr.strip()}")
    rows = []
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 5 and parts[3]:
            rows.append(dict(zip(("id", "name", "state", "project", "wd"), parts)))
    return rows


def git_out(wd, *args):
    res = run(["git", "-C", wd, *args])
    return res.stdout if res.returncode == 0 else ""


def newest_mtime(paths, base):
    newest = 0.0
    for rel in paths:
        try:
            newest = max(newest, os.lstat(os.path.join(base, rel)).st_mtime)
        except OSError:
            continue
    return newest


def hostq_activity(wd, slug):
    """Return the newest hostq event epoch naming this worktree (0 when none).

    Only the idle signal comes from events; whether a job is still open comes from hostq_open_jobs()."""
    newest, seen = 0, {}
    try:
        with open(EVENTS) as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                cwd, label = ev.get("cwd", ""), ev.get("label", "")
                if ev.get("event") == "enqueue":
                    seen[ev["id"]] = (cwd, label)
                cwd, label = seen.get(ev.get("id"), (cwd, label))
                if not (cwd.startswith(wd) or f" {slug} " in f" {label} "):
                    continue
                newest = max(newest, int(ev.get("epoch", 0)))
    except OSError:
        pass
    return newest


def hostq_open_jobs():
    """(cwd, label) pairs of the hostq jobs that are not finished, or None when the queue cannot be read.

    Fail closed: a row is closed only when its state is exactly one of TERMINAL_STATES; any other state
    (including a missing or non-string one) is open. Any launch error, timeout, nonzero exit or unexpected
    shape returns None, which callers treat as "every worktree stack has an open job"."""
    cmd = [HOSTQ_BIN, "status", "--json"]
    started = time.time()
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
        )
    except OSError as exc:
        log(f"hostq-status-unavailable reason=launch-error err={exc}")
        return None
    try:
        out, err = proc.communicate(timeout=STATUS_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        log(f"hostq-status-unavailable reason=timeout after={STATUS_TIMEOUT}s")
        return None
    if proc.returncode != 0:
        log(
            f"hostq-status-unavailable reason=rc rc={proc.returncode} "
            f"duration={time.time() - started:.1f}s err={err.strip().replace(chr(10), ' | ')[:300]}"
        )
        return None
    try:
        payload = json.loads(out)
    except ValueError:
        log("hostq-status-unavailable reason=bad-json")
        return None
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        log("hostq-status-unavailable reason=bad-shape")
        return None
    open_jobs = []
    for row in jobs:
        if not isinstance(row, dict):
            log("hostq-status-unavailable reason=bad-row")
            return None
        if row.get("state") in TERMINAL_STATES:
            continue
        pair = []
        for key in ("cwd", "label"):
            val = row.get(key)
            if val is None:
                val = ""
            if not isinstance(val, str):
                log(f"hostq-status-unavailable reason=bad-field field={key}")
                return None
            pair.append(val)
        open_jobs.append(tuple(pair))
    return open_jobs


def job_blocks(wd, slug, open_jobs):
    """True when an open job's cwd is the worktree or inside it, or its label names the slug."""
    root = wd.rstrip("/")
    for cwd, label in open_jobs:
        if cwd and (cwd.rstrip("/") == root or cwd.startswith(root + "/")):
            return True
        if f" {slug} " in f" {label} ":
            return True
    return False


def live_cwd_pids(wd):
    """PIDs of processes whose cwd is inside the worktree."""
    pids = []
    try:
        entries = os.listdir(PROC)
    except OSError:
        return pids
    for ent in entries:
        if not ent.isdigit():
            continue
        try:
            cwd = os.readlink(os.path.join(PROC, ent, "cwd"))
        except OSError:
            continue
        if cwd == wd or cwd.startswith(wd + "/"):
            pids.append(int(ent))
    return pids


def worktree_info(wd, now, open_jobs):
    """Branch, last-activity epoch and the signal that set it, for a worktree path.

    open_jobs is hostq_open_jobs()'s result; None (queue unreadable) reports hostq_open and hostq_unknown
    true for every stack, so host-status.sh can show an open job that does not exist while hostq is down."""
    branch = git_out(wd, "branch", "--show-current").strip() or "(detached)"
    slug = os.path.basename(wd)
    signals = {}
    changed = [
        line[3:].split(" -> ")[-1]
        for line in git_out(wd, "status", "--porcelain", "-uall").splitlines()
    ]
    signals["file-edit"] = newest_mtime(changed, wd)
    gitdir = git_out(wd, "rev-parse", "--absolute-git-dir").strip()
    if gitdir:
        signals["git-index"] = newest_mtime(["index", "HEAD"], gitdir)
    hq_epoch = hostq_activity(wd, slug)
    signals["hostq-event"] = float(hq_epoch)
    hq_unknown = open_jobs is None
    hq_open = True if hq_unknown else job_blocks(wd, slug, open_jobs)
    pids = live_cwd_pids(wd)
    if pids:
        signals["live-process"] = float(now)
    last_signal = max(signals, key=signals.get)
    return {
        "branch": branch,
        "slug": slug,
        "last_activity": int(signals[last_signal]),
        "last_signal": last_signal if signals[last_signal] else "none",
        "hostq_open": hq_open,
        "hostq_unknown": hq_unknown,
        "live_pids": pids,
    }


def build_stacks():
    now = int(time.time())
    projects = {}
    for row in list_containers():
        proj = projects.setdefault(
            row["project"], {"project": row["project"], "wd": row["wd"], "running": 0, "total": 0, "ids": []}
        )
        proj["total"] += 1
        if row["state"] == "running":
            proj["running"] += 1
            proj["ids"].append(row["id"])
    stacks = []
    queried, open_jobs = False, None
    for proj in sorted(projects.values(), key=lambda p: p["project"]):
        wd = proj["wd"]
        is_worktree = WORKTREE_MARKER in wd + "/" and os.path.exists(wd)
        proj["kind"] = "worktree" if is_worktree else "other"
        proj["now"] = now
        if is_worktree:
            if not queried:  # one status call per run, and none without a worktree stack
                open_jobs, queried = hostq_open_jobs(), True
            info = worktree_info(wd, now, open_jobs)
            proj.update(info)
            proj["idle"] = max(0, now - info["last_activity"]) if info["last_activity"] else None
        else:
            proj.update(
                branch=git_out(wd, "branch", "--show-current").strip() if os.path.isdir(wd) else "?",
                slug=os.path.basename(wd), last_activity=0, last_signal="n/a",
                hostq_open=False, hostq_unknown=False, live_pids=[], idle=None,
            )
        stacks.append(proj)
    return stacks


def human(seconds):
    if seconds is None:
        return "-"
    h, rem = divmod(int(seconds), 3600)
    return f"{h // 24}d{h % 24:02d}h" if h >= 24 else f"{h}h{rem // 60:02d}m"


def cmd_status(args):
    stacks = build_stacks()
    if args.json:
        print(json.dumps(stacks, indent=2))
        return 0
    print(f"{'PROJECT':<46} {'RUN/ALL':<8} {'IDLE':<8} {'LAST':<13} BRANCH  (worktree)")
    for st in stacks:
        where = st["wd"].replace(os.path.expanduser("~/code/"), "")
        print(
            f"{st['project']:<46} {st['running']}/{st['total']:<6} {human(st['idle']):<8} "
            f"{st['last_signal']:<13} {st['branch']}  ({where})"
        )
    return 0


def reap_one(st, min_idle):
    proj = st["project"]
    base = f"project={proj} branch={st['branch']} idle={st['idle']}s min={min_idle}s signal={st['last_signal']}"
    if st["kind"] != "worktree":
        return log(f"skip {base} reason=not-a-worktree-stack")
    if st["running"] == 0:
        return log(f"skip {base} reason=nothing-running")
    if st["hostq_unknown"]:
        return log(f"skip {base} reason=hostq-status-unavailable")
    if st["live_pids"]:
        return log(f"skip {base} reason=live-process pids={st['live_pids'][:5]}")
    if st["hostq_open"]:
        return log(f"skip {base} reason=hostq-job-queued-or-running")
    if st["idle"] is None or st["idle"] < min_idle:
        return log(f"skip {base} reason=not-idle-long-enough")
    if ARGS.dry_run:
        return log(f"would-reap {base} containers={st['running']}")
    started = time.time()
    res = run([DOCKER, "stop", *st["ids"]], timeout=DOCKER_TIMEOUT)
    err = res.stderr.strip().replace("\n", " | ")[:300]
    log(
        f"reaped {base} containers={st['running']} rc={res.returncode} "
        f"duration={time.time() - started:.1f}s" + (f" err={err}" if res.returncode else "")
    )
    return res.returncode


def cmd_reap(args):
    min_idle = int(float(args.min_idle_hours) * 3600)
    log(f"reap-start min_idle_hours={args.min_idle_hours} dry_run={args.dry_run}")
    failures = 0
    for st in build_stacks():
        rc = reap_one(st, min_idle)
        failures += 1 if rc else 0
    log(f"reap-end failures={failures}")
    return 1 if failures else 0


def worktree_root(path):
    """The worktree directory containing path (…/.claude/worktrees/<slug>), or None when it is not in one."""
    head, marker, rest = path.rstrip("/").partition(WORKTREE_MARKER.rstrip("/") + "/")
    slug = rest.split("/", 1)[0]
    return f"{head}{WORKTREE_MARKER}{slug}" if marker and slug else None


def cmd_stop(args):
    """Stop the running containers of the worktree stacks under args.dir. Never touches hubs or primary clones."""
    root = worktree_root(os.path.abspath(args.dir))
    base = f"reason={args.reason} dir={args.dir}"
    if root is None:
        log(f"stop-skip {base} why=not-in-a-worktree")
        return 0
    ids, projects = [], set()
    for row in list_containers():
        wd = row["wd"]
        if row["state"] == "running" and (wd == root or wd.startswith(root + "/")):
            ids.append(row["id"])
            projects.add(row["project"])
    if not ids:
        log(f"stop-skip {base} worktree={root} why=nothing-running")
        return 0
    if args.dry_run:
        log(f"would-stop {base} worktree={root} projects={sorted(projects)} containers={len(ids)}")
        return 0
    started = time.time()
    if args.ids_file:  # written before the stop, so a restart covers a stop that timed out halfway
        with open(args.ids_file, "w") as fh:
            fh.write("\n".join(ids) + "\n")
    res = run([DOCKER, "stop", *ids], timeout=DOCKER_TIMEOUT)
    err = res.stderr.strip().replace("\n", " | ")[:300]
    log(
        f"stopped {base} worktree={root} projects={sorted(projects)} containers={len(ids)} "
        f"rc={res.returncode} duration={time.time() - started:.1f}s" + (f" err={err}" if res.returncode else "")
    )
    return 1 if res.returncode else 0


def cmd_start(args):
    """Start the containers a `stop --ids-file` recorded (hostq restarts a preempted job's stack before its rerun)."""
    try:
        with open(args.ids_file) as fh:
            ids = [line.strip() for line in fh if line.strip()]
    except OSError as exc:
        log(f"start-skip reason={args.reason} ids_file={args.ids_file} why=unreadable err={exc}")
        return 0
    if not ids:
        return 0
    started = time.time()
    res = run([DOCKER, "start", *ids], timeout=DOCKER_TIMEOUT)
    err = res.stderr.strip().replace("\n", " | ")[:300]
    log(
        f"started reason={args.reason} containers={len(ids)} rc={res.returncode} "
        f"duration={time.time() - started:.1f}s" + (f" err={err}" if res.returncode else "")
    )
    return 1 if res.returncode else 0


def main():
    global ARGS
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_status = sub.add_parser("status")
    p_status.add_argument("--json", action="store_true")
    p_reap = sub.add_parser("reap")
    p_reap.add_argument(
        "--min-idle-hours", default=os.environ.get("STACK_REAP_MIN_IDLE_HOURS", "6")
    )
    p_reap.add_argument("--dry-run", action="store_true")
    p_stop = sub.add_parser("stop")
    p_stop.add_argument("dir")
    p_stop.add_argument("--reason", default="manual")
    p_stop.add_argument("--dry-run", action="store_true")
    p_stop.add_argument("--ids-file", default="")
    p_start = sub.add_parser("start")
    p_start.add_argument("ids_file")
    p_start.add_argument("--reason", default="manual")
    ARGS = parser.parse_args()
    return {"status": cmd_status, "reap": cmd_reap, "stop": cmd_stop, "start": cmd_start}[ARGS.cmd](ARGS)


if __name__ == "__main__":
    sys.exit(main())
