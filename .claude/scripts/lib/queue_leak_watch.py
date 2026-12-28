#!/usr/bin/env python3
"""queue_leak_watch.py — find heavy work that bypassed the hostq queue, so each gap becomes a hook rule.

  scan     one pass (cron runs it every minute via queue-leak-watch.sh): records new leaks, prints nothing
  report [--hours H] [--json]
           leaks recorded in the last H hours (default 24), newest first, grouped by command

A leak is one of:
  proc     a process tree started by a Claude session (a child of a `claude` process) whose processes OUTSIDE any
           queue cgroup hold >= LEAK_MIN_MB (400) of RSS. Queued = inside a `hostq-*.service` unit or a capped.sh
           `run-*.scope`, or carrying HOSTQ_JOB_ID (hostq's setsid fallback). MCP servers (Playwright's browser)
           are recorded as `exempt`, not as leaks: they are tools of the session itself.
  docker   a container start (docker events) while no hostq job was running for its compose working_dir (or, for a
           container with no compose labels, while no job ran at all). A start within 60 s of the same container's
           `die` is a restart policy, not a launch, and is skipped.
Each new leak is one JSONL line in $HOSTQ_DIR/leaks.jsonl (UTC ts + integer epoch, kind, rss_mb, command, the
session's cwd). A process tree is recorded once (pid + start time). Every scan appends one line to leak-watch.log:
start/end, rc, duration, counts, and the docker call's rc and error text. Files rotate at 5 MB.

Env: HOSTQ_DIR (~/.local/state/hostq) · LEAK_MIN_MB (400) · LEAK_PROC (/proc, test seam) · LEAK_DOCKER (docker
binary; empty skips the docker check) · LEAK_MCP_RE (regex for exempt session tools)
Why: the queue only covers commands the hook recognises; on 2026-12-24 unrecognised builds and containers
livelocked the host. This turns "did something skip the queue?" into a log (plans/stronghold/open/
example-host-memory-livelock).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

STATE = Path(os.environ.get("HOSTQ_DIR") or Path.home() / ".local/state/hostq")
LEAKS = STATE / "leaks.jsonl"
LOG = STATE / "leak-watch.log"
SEEN = STATE / "leak-watch.state.json"
PROC = Path(os.environ.get("LEAK_PROC", "/proc"))
DOCKER = os.environ.get("LEAK_DOCKER", "docker")
MIN_KIB = int(os.environ.get("LEAK_MIN_MB", "400")) * 1024
MCP_RE = re.compile(os.environ.get("LEAK_MCP_RE", r"@playwright/mcp|mcp-server|chrome-devtools-mcp|/mcp\b"))
QUEUED_CGROUP = re.compile(r"/(hostq-[^/]+\.service|run-[^/]+\.scope)(/|$)")
MAX_BYTES = 5 * 1024 * 1024
UID = os.getuid()


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append(path: Path, line: str) -> None:
    if path.exists() and path.stat().st_size > MAX_BYTES:
        path.replace(path.with_name(path.name + ".1"))
    with path.open("a") as fh:
        fh.write(line + "\n")


def read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


class Proc:
    __slots__ = ("pid", "ppid", "start", "comm", "rss", "cgroup", "children")

    def __init__(self, pid: int, ppid: int, start: str, comm: str, rss: int, cgroup: str) -> None:
        self.pid, self.ppid, self.start, self.comm, self.rss, self.cgroup = pid, ppid, start, comm, rss, cgroup
        self.children: list[Proc] = []

    def cmdline(self) -> str:
        return read(PROC / str(self.pid) / "cmdline").replace("\0", " ").strip()[:300] or self.comm

    def queued(self) -> bool:
        return bool(QUEUED_CGROUP.search(self.cgroup)) or b"HOSTQ_JOB_ID=" in environ(self.pid)


def environ(pid: int) -> bytes:
    try:
        return (PROC / str(pid) / "environ").read_bytes()
    except OSError:
        return b""


def snapshot() -> dict[int, Proc]:
    procs: dict[int, Proc] = {}
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        status = read(entry / "status")
        uid = re.search(r"^Uid:\s+(\d+)", status, re.M)
        if not uid or int(uid.group(1)) != UID:
            continue
        stat = read(entry / "stat")
        if ") " not in stat:
            continue
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
        fields = stat[stat.rindex(") ") + 2:].split()
        rss = re.search(r"^VmRSS:\s+(\d+)", status, re.M)
        cgroup = read(entry / "cgroup").strip().rsplit("::", 1)[-1]
        procs[int(entry.name)] = Proc(int(entry.name), int(fields[1]), fields[19], comm,
                                      int(rss.group(1)) if rss else 0, cgroup)
    for proc in procs.values():
        parent = procs.get(proc.ppid)
        if parent:
            parent.children.append(proc)
    return procs


def unqueued(root: Proc) -> tuple[int, Proc | None]:
    """RSS (KiB) of the tree's processes outside the queue, and the biggest of them."""
    total, biggest, stack = 0, None, [root]
    while stack:
        proc = stack.pop()
        if proc.comm == "claude" or proc.queued():
            continue  # a nested session, or queued work and everything under it
        total += proc.rss
        if biggest is None or proc.rss > biggest.rss:
            biggest = proc
        stack.extend(proc.children)
    return total, biggest


def scan_procs(seen: dict, now: float) -> list[dict]:
    found = []
    procs = snapshot()
    for claude in (p for p in procs.values() if p.comm == "claude"):
        cwd = ""
        try:
            cwd = os.readlink(PROC / str(claude.pid) / "cwd")
        except OSError:
            pass
        for child in claude.children:
            if child.comm == "claude":
                continue
            rss, biggest = unqueued(child)
            key = f"{child.pid}:{child.start}"
            if rss < MIN_KIB or biggest is None or key in seen:
                continue
            seen[key] = int(now)
            root_cmd = child.cmdline()
            found.append({
                "kind": "exempt" if MCP_RE.search(root_cmd) else "proc",
                "rss_mb": rss // 1024, "command": root_cmd, "biggest": biggest.cmdline(),
                "biggest_rss_mb": biggest.rss // 1024, "cgroup": child.cgroup, "claude_pid": claude.pid,
                "session_cwd": cwd,
            })
    alive = {f"{p.pid}:{p.start}" for p in procs.values()}
    for key in [k for k in seen if ":" in k and not k.startswith("docker:") and k not in alive]:
        del seen[key]
    return found


def hostq_jobs() -> list[dict]:
    jobs = []
    for job in (STATE / "jobs").glob("*/"):
        def get(key: str) -> str:
            return read(job / key).strip()
        start = get("start")
        if start.isdigit():
            end = get("end")
            jobs.append({"start": int(start), "end": int(end) if end.isdigit() else None, "cwd": get("cwd"),
                         "label": get("label")})
    return jobs


def related(a: str, b: str) -> bool:
    a, b = a.rstrip("/") + "/", b.rstrip("/") + "/"
    return a.startswith(b) or b.startswith(a)


def scan_docker(seen: dict, now: float, log: dict) -> list[dict]:
    if not DOCKER:
        log["docker"] = "skipped"
        return []
    since = int(seen.get("docker:since", now - 120))
    t0 = time.monotonic()
    try:
        out = subprocess.run([DOCKER, "events", "--since", str(since), "--until", str(int(now)), "--filter",
                              "type=container", "--filter", "event=start", "--filter", "event=die", "--format",
                              "{{json .}}"], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.update(docker_rc=-1, docker_error=str(exc)[:200])
        return []
    log.update(docker_rc=out.returncode, docker_secs=round(time.monotonic() - t0, 2))
    if out.returncode != 0:
        log["docker_error"] = out.stderr.strip()[:200]
        return []
    seen["docker:since"] = int(now)
    events = [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]
    last_die: dict[str, float] = {}
    jobs = hostq_jobs()
    found = []
    for ev in sorted(events, key=lambda e: e.get("timeNano", 0)):
        cid = ev.get("id") or (ev.get("Actor") or {}).get("ID", "")
        t = ev.get("timeNano", 0) / 1e9 or ev.get("time", 0)
        action = ev.get("Action") or ev.get("status")
        if action == "die":
            last_die[cid] = t
            continue
        if cid in last_die and t - last_die[cid] < 60:
            continue  # restart policy
        attrs = (ev.get("Actor") or {}).get("Attributes") or {}
        wd = attrs.get("com.docker.compose.project.working_dir", "")
        running = [j for j in jobs if j["start"] <= t + 5 and (j["end"] is None or j["end"] >= t - 5)]
        if any(related(wd, j["cwd"]) for j in running if wd) or (not wd and running):
            continue
        found.append({
            "kind": "docker", "container": attrs.get("name", cid[:12]), "image": attrs.get("image", ""),
            "project": attrs.get("com.docker.compose.project", ""), "working_dir": wd, "event_epoch": int(t),
            "jobs_running": [j["label"] for j in running],
        })
    return found


def scan() -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    t0, now = time.monotonic(), time.time()
    log: dict = {"ts": iso(now), "epoch": int(now), "event": "scan"}
    try:
        seen = json.loads(read(SEEN) or "{}")
    except ValueError:
        seen = {}
    rc = 0
    leaks: list[dict] = []
    try:
        leaks = scan_procs(seen, now) + scan_docker(seen, now, log)
    except Exception as exc:  # noqa: BLE001 - the log line must say why a scan died
        rc, log["error"] = 1, f"{type(exc).__name__}: {exc}"[:300]
    for leak in leaks:
        append(LEAKS, json.dumps({"ts": iso(now), "epoch": int(now), **leak}))
    SEEN.write_text(json.dumps(seen))
    log.update(rc=rc, leaks=len(leaks), secs=round(time.monotonic() - t0, 2))
    append(LOG, json.dumps(log))
    return rc


def report(hours: float, as_json: bool) -> int:
    cutoff = time.time() - hours * 3600
    rows = []
    for path in (LEAKS.with_name(LEAKS.name + ".1"), LEAKS):
        for line in read(path).splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("epoch", 0) >= cutoff:
                rows.append(row)
    rows.sort(key=lambda r: -r.get("epoch", 0))
    if as_json:
        print(json.dumps(rows))
        return 0
    print(f"queue leaks in the last {hours:g} h: {sum(r['kind'] != 'exempt' for r in rows)} "
          f"(+{sum(r['kind'] == 'exempt' for r in rows)} exempt session tools); times UTC")
    for r in rows:
        if r["kind"] == "docker":
            print(f"{r['ts']}  docker  {r['container']} ({r['image']})  wd={r['working_dir'] or '-'}  "
                  f"jobs={','.join(r['jobs_running']) or 'none'}")
        else:
            print(f"{r['ts']}  {r['kind']:<6}  {r['rss_mb']}M  {r['command'][:110]}  [{r['session_cwd']}]")
            if r["biggest"] != r["command"]:
                print(f"{'':22}  biggest {r['biggest_rss_mb']}M: {r['biggest'][:110]}")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["scan"]:
        return scan()
    if argv[:1] == ["report"]:
        hours = float(argv[argv.index("--hours") + 1]) if "--hours" in argv else 24.0
        return report(hours, "--json" in argv)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
