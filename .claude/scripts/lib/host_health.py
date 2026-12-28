#!/usr/bin/env python3
"""host_health.py — is this host healthy right now, and if not, what is the culprit? `make host-health`.

  host_health.py [--window MIN] [--json]          one snapshot (events from the last MIN minutes, default 60)
  host_health.py --watch [SEC] [--for SEC]        one line per sample (default every 2 s) plus each new flag

Snapshot blocks: memory (MemAvailable vs the hostq reserve, swap, shmem, PSI cpu/memory/io, load), memory zones
(each slice's use vs MemoryHigh/Max, its PSI and OOM kills), GPU (VRAM), the hostq queue, disk (/ and the /tmp
tmpfs), the biggest cgroups (memory + swap, with the first process's name), failed user services, and recent
events: kernel global OOM kills (victims and the task that invoked the killer), memory-cgroup kills (contained),
earlyoom kills, governor preempts, lost hostq jobs and queue leaks. Then a verdict and one flag per problem, worst
first, each naming what to look at.

--watch adds what a snapshot cannot see: a swap jump or a MemAvailable drop between two samples. *Why:* the
2026-12-25 GPU-load OOMs filled swap in ~3 s while MemAvailable stayed above 8.9 GB, so a MemAvailable-only check
(and earlyoom) missed them; only the swap jump and the kernel's kill lines showed it.

Exit: 0 ok | 1 warn | 2 crit (watch: the worst level seen).
Env (tests point these at fixtures): HH_PROC (/proc), HH_CGROUP (/sys/fs/cgroup), HH_UID, HH_NCPU, HOSTQ_DIR,
HH_HOSTQ (hostq.sh; "" skips), HH_NVIDIA_SMI ("" skips), HH_JOURNALCTL ("" skips the journal), HH_SYSTEMCTL ("" skips),
HH_STAGE_CHAIN (stage-chain.sh for the watcher block; "" skips),
HH_DISKS (colon-separated mount points, default /:/tmp), HH_HOSTQ_TIMEOUT (seconds to wait for `hostq status`,
default 5), HH_TMP_ROOTS (colon-separated dirs whose biggest children are listed, default /tmp), HH_DU (du binary;
"" skips the /tmp size scan; HH_DU_TIMEOUT, default 5 s). Every external call has a timeout and a failed call is
reported as "unavailable", never as healthy.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROC = Path(os.environ.get("HH_PROC") or "/proc")
CGROUP = Path(os.environ.get("HH_CGROUP") or "/sys/fs/cgroup")
UID = int(os.environ.get("HH_UID") or os.getuid())
NCPU = int(os.environ.get("HH_NCPU") or os.cpu_count() or 1)
STATE = Path(os.environ.get("HOSTQ_DIR") or Path.home() / ".local/state/hostq")
HOSTQ = os.environ.get("HH_HOSTQ", str(Path(__file__).resolve().parent.parent / "hostq.sh"))
NVIDIA_SMI = os.environ.get("HH_NVIDIA_SMI", shutil.which("nvidia-smi") or "")
JOURNALCTL = os.environ.get("HH_JOURNALCTL", "journalctl")
SYSTEMCTL = os.environ.get("HH_SYSTEMCTL", "systemctl")
STAGE_CHAIN = os.environ.get("HH_STAGE_CHAIN", str(Path(__file__).resolve().parent.parent / "stage-chain.sh"))
DISKS = (os.environ.get("HH_DISKS") or "/:/tmp").split(":")
HOSTQ_TIMEOUT = int(os.environ.get("HH_HOSTQ_TIMEOUT", "5"))
DU = os.environ.get("HH_DU", "du")
DU_TIMEOUT = int(os.environ.get("HH_DU_TIMEOUT", "5"))
TMP_ROOTS = (os.environ.get("HH_TMP_ROOTS") or "/tmp").split(":")

MIB = 1024 * 1024
LEVELS = {"ok": 0, "warn": 1, "crit": 2}
SWAP_JUMP_MB = 512  # watch: swap grew this much between two samples
AVAIL_DROP_MB = 2048  # watch: MemAvailable fell this much between two samples
USER = f"user.slice/user-{UID}.slice/user@{UID}.service"
ZONES = (  # name, cgroup path under the root (a missing one is skipped)
    ("docker-work", "docker.slice/docker-work.slice"),
    ("app", f"{USER}/app.slice"),
    ("claude", f"{USER}/claude.slice"),
    ("vm", f"{USER}/vm.slice"),
    ("llama", f"{USER}/llama.slice"),
)


def run(cmd: list[str], timeout: int = 10, empty_rc1: bool = False) -> str | None:
    if not cmd[0]:
        return None
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode == 0 or (empty_rc1 and out.returncode == 1 and not out.stdout.strip() and not out.stderr.strip()):
        return out.stdout
    return None


def read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def meminfo() -> dict[str, int]:
    out = {}
    for line in (read(PROC / "meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        if rest.split():
            out[key] = int(rest.split()[0]) // 1024  # MiB
    return out


def psi(path: Path) -> dict[str, float]:
    out = {}
    for line in (read(path) or "").splitlines():
        kind, *fields = line.split()
        for f in fields:
            k, _, v = f.partition("=")
            if k in ("avg10", "avg60"):
                out[f"{kind}_{k}"] = float(v)
    return out


def num(path: Path) -> int | None:
    text = (read(path) or "").strip()
    return int(text) if text.isdigit() else None


def memory() -> dict:
    m = meminfo()
    load = (read(PROC / "loadavg") or "0").split()[0]
    total = m.get("MemTotal", 0)
    return {
        "total_mb": total, "avail_mb": m.get("MemAvailable", 0), "reserve_mb": max(2048, total // 10),
        "swap_total_mb": m.get("SwapTotal", 0), "swap_used_mb": m.get("SwapTotal", 0) - m.get("SwapFree", 0),
        "shmem_mb": m.get("Shmem", 0), "load1": float(load), "ncpu": NCPU,
        "psi": {k: psi(PROC / "pressure" / k) for k in ("cpu", "memory", "io")},
    }


def zones() -> list[dict]:
    out = []
    for name, rel in ZONES:
        d = CGROUP / rel
        cur = num(d / "memory.current")
        if cur is None:
            continue
        events = dict(line.split() for line in (read(d / "memory.events") or "").splitlines() if len(line.split()) == 2)
        out.append({"name": name, "current_mb": cur // MIB, "swap_mb": (num(d / "memory.swap.current") or 0) // MIB,
                    "high_mb": (num(d / "memory.high") or 0) // MIB or None,
                    "max_mb": (num(d / "memory.max") or 0) // MIB or None,
                    "oom_kills": int(events.get("oom_kill", 0)), "psi": psi(d / "memory.pressure")})
    return out


def top_cgroups(n: int = 6) -> list[dict]:
    """The biggest leaf cgroups by memory + swap: where the RAM actually is."""
    found = []
    for d, dirs, _ in os.walk(CGROUP):
        rel = Path(d).relative_to(CGROUP)
        if len(rel.parts) > 7:
            dirs.clear()
            continue
        if any((Path(d) / x / "memory.current").exists() for x in dirs):
            continue  # not a leaf: its children are counted instead
        cur = num(Path(d) / "memory.current")
        if cur is None or not rel.parts:
            continue
        swap = num(Path(d) / "memory.swap.current") or 0
        pids = (read(Path(d) / "cgroup.procs") or "").split()
        comm = (read(PROC / pids[0] / "comm") or "").strip() if pids else ""
        found.append({"cgroup": str(rel), "mem_mb": cur // MIB, "swap_mb": swap // MIB, "comm": comm,
                      "procs": len(pids)})
    return sorted(found, key=lambda r: r["mem_mb"] + r["swap_mb"], reverse=True)[:n]


def gpu() -> dict | None:
    out = run([NVIDIA_SMI, "--query-gpu=name,memory.used,memory.total,utilization.gpu",
               "--format=csv,noheader,nounits"])
    if out is None:
        return None if not NVIDIA_SMI else {"unavailable": True}
    name, used, total, util = [x.strip() for x in out.splitlines()[0].split(",")]
    return {"name": name, "used_mb": int(used), "total_mb": int(total), "util_pct": int(util)}


def queue() -> dict | None:
    out = run([HOSTQ, "status", "--json"], timeout=HOSTQ_TIMEOUT)
    if out is None:
        return None if not HOSTQ else {"unavailable": True}
    try:
        jobs = json.loads(out).get("jobs", [])
    except ValueError:
        return {"unavailable": True}
    jobs = [j for j in jobs if not j.get("worker_gone")]  # a dead-worker ghost the governor has not reaped yet
    now = time.time()
    waiting = [j for j in jobs if j.get("state") == "waiting"]
    return {"running": [j.get("label") for j in jobs if j.get("state") == "running"],
            "waiting": len(waiting),
            "longest_wait_s": max((int(now - j.get("enq", now)) for j in waiting), default=0),
            "exclusive_running": any(j.get("exclusive") and j.get("state") == "running" for j in jobs)}


def chain() -> dict | None:
    """The stage-chain watcher's status (`stage-chain.sh status --json`: watcher age, mode, OFF, parked and shadow
    chains, undelivered alerts). It exits 1 when it has a warning, so the output is read whatever the exit code."""
    if not STAGE_CHAIN:
        return None
    try:
        out = subprocess.run([STAGE_CHAIN, "status", "--json"], capture_output=True, text=True, timeout=15)
        data = json.loads(out.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"unavailable": True}
    return data if isinstance(data, dict) and isinstance(data.get("flags"), list) else {"unavailable": True}


def disks() -> list[dict]:
    out = []
    for mount in DISKS:
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        used = total - st.f_bavail * st.f_frsize
        out.append({"mount": mount, "used_pct": round(100 * used / total) if total else 0,
                    "free_gb": round(st.f_bavail * st.f_frsize / 1024 ** 3, 1)})
    return out


def tmp_top(n: int = 5) -> list[dict] | None:
    """The n biggest holders under the HH_TMP_ROOTS: each root's children (minus claude-* dirs) plus the children of
    each <root>/claude-* dir. One direct `du -0` fed the paths on stdin (not run(): it must keep partial rc-1 output and survive odd bytes).
    None when du is skipped, missing, too slow or fails: never a flag, never a crash."""
    if not DU:
        return None
    paths: list[str] = []
    try:
        for root in TMP_ROOTS:
            for child in sorted(Path(root).iterdir()):
                if child.name.startswith("claude-") and child.is_dir() and not child.is_symlink():
                    paths += [str(c) for c in sorted(child.iterdir())]
                else:
                    paths.append(str(child))
    except OSError:
        pass
    if not paths:
        return None
    try:
        # Paths go over stdin (--files0-from=-): the live /tmp holds 60k+ entries, which overflow the argv limit.
        out = subprocess.run([DU, "-0", "-x", "-s", "-k", "--files0-from=-"], capture_output=True, timeout=DU_TIMEOUT,
                             input=b"\0".join(os.fsencode(p) for p in paths))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode > 1 or not out.stdout or (out.returncode == 1 and not out.stdout.strip(b"\0")):
        return None
    rows = []
    for rec in out.stdout.decode("utf-8", errors="replace").split("\0"):
        size, _, path = rec.lstrip("\n").partition("\t")
        if size.isdigit() and path:
            rows.append({"path": path, "mb": int(size) // 1024})
    return sorted(rows, key=lambda r: r["mb"], reverse=True)[:n] or None


def failed_units() -> dict | None:
    out = run([SYSTEMCTL, "--user", "--failed", "--plain", "--no-legend"])
    if out is None:
        return None
    units = [line.split()[0] for line in out.splitlines() if line.split()]
    # A failed run-*.scope is a capped/systemd-run command that exited non-zero or was killed: noise, counted only.
    return {"services": [u for u in units if not u.endswith(".scope")],
            "scopes": len([u for u in units if u.endswith(".scope")])}


def journal(args: list[str], since: float) -> list[str] | None:
    # --grep exits 1 with no output when nothing matched: an empty result. rc 1 with any message is a failure.
    out = run([JOURNALCTL, "--no-pager", "-q", "-o", "short-iso", "--since", f"@{int(since)}", *args], timeout=20,
              empty_rc1=True)
    return None if out is None else out.splitlines()


KILL = re.compile(r"^(\S+) .*?(Memory cgroup out of memory|Out of memory): Killed process (\d+) \((.+?)\).*?"
                  r"anon-rss:(\d+)kB.*?oom_score_adj:(-?\d+)")
INVOKER = re.compile(r"^(\S+) .*? kernel: (.+?) invoked oom-killer:.*oom_score_adj=(-?\d+)")


def oom_events(since: float) -> dict:
    lines = journal(["-k", "--grep", "invoked oom-killer|Killed process"], since)
    if lines is None:
        return {"unavailable": True}
    incidents, memcg = [], []
    invoker = None
    for line in lines:
        if m := INVOKER.match(line):
            invoker = {"ts": m[1], "comm": m[2], "adj": int(m[3])}
            continue
        if not (m := KILL.match(line)):
            continue
        victim = {"ts": m[1], "pid": int(m[3]), "comm": m[4], "rss_mb": int(m[5]) // 1024, "adj": int(m[6])}
        if m[2].startswith("Memory cgroup"):
            memcg.append(victim)
            continue
        # Kills less than 15 s apart are one incident (the killer walks the victims in a burst).
        if incidents and _secs(victim["ts"]) - _secs(incidents[-1]["last"]) <= 15:
            incidents[-1]["victims"].append(victim)
            incidents[-1]["last"] = victim["ts"]
        else:
            incidents.append({"first": victim["ts"], "last": victim["ts"], "invoker": invoker, "victims": [victim]})
    eo = journal(["-u", "earlyoom", "--grep", "sending SIG(TERM|KILL) to process"], since)
    return {"global": incidents, "memcg": memcg, "earlyoom": [] if eo is None else eo,
            "earlyoom_unavailable": eo is None}


def _secs(iso: str) -> float:
    try:
        return time.mktime(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def state_rows(name: str, since: float) -> list[dict]:
    out = []
    for path in (STATE / f"{name}.1", STATE / name):
        for line in (read(path) or "").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("epoch", 0) >= since:
                out.append(row)
    return out


def hostq_events(since: float) -> dict:
    ev = state_rows("events.jsonl", since)
    return {"preempts": [e.get("label") for e in ev if e.get("event") == "preempt"],
            "lost": [e.get("label") for e in ev if e.get("event") == "lost"],
            "too_big_alone": [e.get("label") for e in ev if e.get("event") == "too-big-alone"],
            "leaks": [{"rss_mb": r.get("rss_mb"), "biggest": (r.get("biggest") or "")[:60]}
                      for r in state_rows("leaks.jsonl", since) if r.get("kind") != "exempt"]}


def snapshot(window_min: float) -> dict:
    since = time.time() - window_min * 60
    return {"host": os.uname().nodename, "epoch": int(time.time()), "window_min": window_min,
            "memory": memory(), "zones": zones(), "gpu": gpu(), "queue": queue(), "disks": disks(),
            "tmp": tmp_top(), "top": top_cgroups(), "failed": failed_units(), "oom": oom_events(since), "hostq": hostq_events(since),
            "chain": chain()}


def victim_list(vs: list[dict], n: int = 8) -> str:
    return ", ".join(f"{v['comm']}({v['adj']})" for v in vs[:n]) + (f", +{len(vs) - n} more" if len(vs) > n else "")


def flags(s: dict) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    m = s["memory"]
    top = s["top"][0] if s["top"] else None
    culprit = f"; biggest cgroup {top['cgroup']} ({top['comm'] or '?'}, {top['mem_mb']}M + {top['swap_mb']}M swap)" if top else ""
    for inc in s["oom"].get("global", []):
        vs = inc["victims"]
        big = max(vs, key=lambda v: v["rss_mb"])
        inv = inc["invoker"]
        out.append(("crit", f"KERNEL OOM {inc['first']}: killed {len(vs)} [{victim_list(vs)}]; largest {big['comm']} "
                            f"{big['rss_mb']}M" + (f"; invoked by {inv['comm']}" if inv else "")
                            + " -- check what started just before (hostq.sh events; a GPU load?)"))
    if s["oom"].get("earlyoom"):
        out.append(("crit", f"EARLYOOM killed {len(s['oom']['earlyoom'])} process(es): {s['oom']['earlyoom'][-1][-120:]}"))
    if m["avail_mb"] < m["reserve_mb"]:
        out.append(("crit", f"MemAvailable {m['avail_mb']}M below the {m['reserve_mb']}M reserve{culprit}"))
    elif m["avail_mb"] < 2 * m["reserve_mb"]:
        out.append(("warn", f"MemAvailable {m['avail_mb']}M under 2x the reserve{culprit}"))
    mp = m["psi"]["memory"]
    if mp.get("full_avg10", 0) > 10:
        out.append(("crit", f"memory stall: PSI full avg10 {mp['full_avg10']}% (tasks thrashing){culprit}"))
    elif mp.get("some_avg10", 0) > 5:
        out.append(("warn", f"memory pressure: PSI some avg10 {mp['some_avg10']}%{culprit}"))
    if m["swap_total_mb"] and m["swap_used_mb"] >= 0.9 * m["swap_total_mb"]:
        out.append(("warn", f"swap {m['swap_used_mb']}/{m['swap_total_mb']}M used: a RAM burst has nowhere to go "
                            "but the OOM killer"))
    if m["psi"]["cpu"].get("some_avg10", 0) > 50 or m["load1"] >= 2 * m["ncpu"]:
        out.append(("warn", f"CPU oversubscribed: PSI some avg10 {m['psi']['cpu'].get('some_avg10', 0)}%, "
                            f"load1 {m['load1']} on {m['ncpu']} CPUs"))
    if m["psi"]["io"].get("full_avg10", 0) > 10:
        out.append(("warn", f"I/O stall: PSI full avg10 {m['psi']['io']['full_avg10']}%"))
    for z in s["zones"]:
        limit = z["max_mb"] or z["high_mb"]
        if limit and z["current_mb"] >= 0.9 * limit:
            out.append(("warn", f"{z['name']}.slice at {z['current_mb']}M of its {limit}M limit (kills/throttles inside it)"))
        if z["psi"].get("full_avg10", 0) > 10:
            out.append(("warn", f"{z['name']}.slice stalled: PSI full avg10 {z['psi']['full_avg10']}%"))
    if memcg := s["oom"].get("memcg"):
        last = memcg[-1]
        out.append(("ok", f"{len(memcg)} contained cgroup OOM kill(s) inside their cap "
                          f"(last {last['ts']}: {last['comm']} {last['rss_mb']}M)"))
    g = s["gpu"]
    if g and not g.get("unavailable") and g["total_mb"] and g["used_mb"] >= 0.95 * g["total_mb"]:
        out.append(("warn", f"VRAM {g['used_mb']}/{g['total_mb']} MiB: a new model load will fail or spill"))
    if m["shmem_mb"] > 1024:
        t = s.get("tmp")
        holders = ", ".join(f"{r['path']} {r['mb']}M" for r in t[:3]) if t else "biggest /tmp entries unavailable"
        out.append(("warn", f"shmem {m['shmem_mb']}M over 1G (tmpfs): {holders}"))
    for d in s["disks"]:
        level = "crit" if d["used_pct"] >= 95 else "warn" if d["used_pct"] >= (80 if d["mount"] == "/tmp" else 90) else None
        if level:
            out.append((level, f"{d['mount']} {d['used_pct']}% used ({d['free_gb']} GB free)"
                               + (" -- tmpfs is RAM and has a quota" if d["mount"] == "/tmp" else "; make disk-report")))
    h = s["hostq"]
    if h["preempts"]:
        out.append(("warn", f"governor preempted {len(h['preempts'])} job(s): {', '.join(map(str, h['preempts'][:4]))}"))
    if h.get("too_big_alone"):
        out.append(("warn", f"too big alone: {len(h['too_big_alone'])} job(s): {', '.join(map(str, h['too_big_alone'][:4]))}"
                            " (preempted again while running alone; check the host before rerunning)"))
    if h["lost"]:
        out.append(("warn", f"{len(h['lost'])} hostq job(s) lost (worker died): {', '.join(map(str, h['lost'][:4]))} -- rerun them"))
    if h["leaks"]:
        out.append(("warn", f"{len(h['leaks'])} queue leak(s): heavy work outside hostq; make queue-leaks"))
    q = s["queue"]
    if q and not q.get("unavailable") and q["longest_wait_s"] >= 900:
        out.append(("warn", f"hostq: {q['waiting']} waiting, longest {q['longest_wait_s'] // 60} min; hostq.sh status"))
    if s["failed"] and s["failed"]["services"]:
        out.append(("warn", f"failed user services: {', '.join(s['failed']['services'])}"))
    c = s.get("chain")
    if c and not c.get("unavailable"):
        out += [("warn", str(f.get("text", ""))[:200]) for f in c["flags"] if isinstance(f, dict) and f.get("level") == "warn"]
    for what, missing in (("hostq", q and q.get("unavailable")), ("GPU", g and g.get("unavailable")),
                          ("stage-chain status", c and c.get("unavailable")),
                          ("journal", s["oom"].get("unavailable")), ("systemctl", s["failed"] is None and SYSTEMCTL)):
        if missing:
            out.append(("warn", f"{what} unavailable: its checks did not run"))
    return sorted(out, key=lambda f: -LEVELS[f[0]])


def verdict(fl: list[tuple[str, str]]) -> str:
    return max((f[0] for f in fl), key=lambda lv: LEVELS[lv], default="ok")


def stamp(epoch: float) -> str:
    return (time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(epoch))
            + time.strftime(" (%H:%M:%SZ)", time.gmtime(epoch)))


def pct(x: float | None) -> str:
    return "-" if x is None else f"{x:g}%"


def render(s: dict, fl: list[tuple[str, str]]) -> str:
    m = s["memory"]
    p = m["psi"]
    lines = [f"host-health {s['host']}  {stamp(s['epoch'])}  verdict: {verdict(fl).upper()}", "",
             f"memory  avail {m['avail_mb']}M of {m['total_mb']}M (reserve {m['reserve_mb']}M)  "
             f"swap {m['swap_used_mb']}/{m['swap_total_mb']}M  shmem {m['shmem_mb']}M",
             f"psi     mem some {pct(p['memory'].get('some_avg10'))} full {pct(p['memory'].get('full_avg10'))}  "
             f"cpu some {pct(p['cpu'].get('some_avg10'))}  io full {pct(p['io'].get('full_avg10'))}  "
             f"load1 {m['load1']} / {m['ncpu']} CPUs"]
    for z in s["zones"]:
        lim = "/".join(f"{x}M" if x else "-" for x in (z["high_mb"], z["max_mb"]))
        lines.append(f"zone    {z['name']:<12} {z['current_mb']:>6}M (+{z['swap_mb']}M swap)  high/max {lim:<13} "
                     f"psi full {pct(z['psi'].get('full_avg10'))}  oom_kills since boot {z['oom_kills']}")
    g = s["gpu"]
    if g:
        lines.append("gpu     unavailable" if g.get("unavailable") else
                     f"gpu     {g['name']}  VRAM {g['used_mb']}/{g['total_mb']} MiB  util {g['util_pct']}%")
    q = s["queue"]
    if q:
        lines.append("hostq   unavailable" if q.get("unavailable") else
                     f"hostq   running {len(q['running'])}{' (exclusive)' if q['exclusive_running'] else ''}"
                     f"{': ' + ', '.join(map(str, q['running'][:3])) if q['running'] else ''}  waiting {q['waiting']}"
                     + (f" (longest {q['longest_wait_s']}s)" if q["waiting"] else ""))
    c = s.get("chain")
    if c:
        lines.append("chain   unavailable" if c.get("unavailable") else "chain   " + "; ".join(
            str(f.get("text", "")) for f in c["flags"] if isinstance(f, dict) and f.get("level") == "info"))
    lines.append("disk    " + "  ".join(f"{d['mount']} {d['used_pct']}% ({d['free_gb']} GB free)" for d in s["disks"]))
    if s.get("tmp"):
        lines.append("tmp     " + "  ".join(f"{r['path']} {r['mb']}M" for r in s["tmp"]))
    if s["failed"]:
        lines.append(f"units   failed services {len(s['failed']['services'])}, failed run-* scopes {s['failed']['scopes']}")
    lines += ["", "biggest cgroups (memory + swap):"]
    lines += [f"  {t['mem_mb']:>6}M +{t['swap_mb']:>5}M  {t['comm'] or '-':<16} {t['cgroup']}" for t in s["top"]]
    lines += ["", f"flags (events from the last {s['window_min']:g} min):"]
    lines += [f"  [{lv.upper()}] {text}" for lv, text in fl] or ["  none"]
    return "\n".join(lines)


def step_flags(prev: dict, cur: dict, interval: float) -> list[tuple[str, str]]:
    """What changed between two memory() samples that a single snapshot cannot show."""
    out = []
    if cur["swap_used_mb"] - prev["swap_used_mb"] >= SWAP_JUMP_MB:
        out.append(("crit", f"swap jumped +{cur['swap_used_mb'] - prev['swap_used_mb']}M in {interval:g}s "
                            "(a burst MemAvailable may not show)"))
    if prev["avail_mb"] - cur["avail_mb"] >= AVAIL_DROP_MB:
        out.append(("warn", f"MemAvailable fell {prev['avail_mb'] - cur['avail_mb']}M in {interval:g}s"))
    return out


def watch(interval: float, duration: float | None) -> int:
    worst, prev, seen = 0, None, set()
    end = None if duration is None else time.time() + duration
    since = time.time()
    while end is None or time.time() < end:
        m = memory()
        g = gpu()
        line = (time.strftime("%H:%M:%S") + f" avail={m['avail_mb']}M swap={m['swap_used_mb']}M "
                f"psi_full={pct(m['psi']['memory'].get('full_avg10'))}"
                + (f" vram={g['used_mb']}M" if g and not g.get("unavailable") else ""))
        new = step_flags(prev, m, interval) if prev else []
        for inc in oom_events(since).get("global", []):
            new.append(("crit", f"KERNEL OOM {inc['first']}: killed {victim_list(inc['victims'])}"))
        print(line, flush=True)
        for lv, text in new:
            if text not in seen:
                seen.add(text)
                worst = max(worst, LEVELS[lv])
                print(f"  [{lv.upper()}] {text}", flush=True)
        prev = m
        time.sleep(interval)
    return worst


def main(argv: list[str]) -> int:
    window, as_json, interval, duration = 60.0, False, None, None
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--json":
            as_json = True
        elif a == "--window" and args:
            window = float(args.pop(0))
        elif a == "--watch":
            interval = float(args.pop(0)) if args and not args[0].startswith("-") else 2.0
        elif a == "--for" and args:
            duration = float(args.pop(0))
        elif a in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            print(f"host_health: unknown argument {a!r} (see --help)", file=sys.stderr)
            return 70
    if interval is not None:
        try:
            return watch(interval, duration)
        except KeyboardInterrupt:
            return 0
    s = snapshot(window)
    fl = flags(s)
    if as_json:
        print(json.dumps({**s, "verdict": verdict(fl), "flags": [{"level": lv, "text": t} for lv, t in fl]}, indent=1))
    else:
        print(render(s, fl))
    return LEVELS[verdict(fl)]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
