#!/usr/bin/env python3
"""queue_report.py — how the hostq protection system is performing, in one read: `make queue-report`.

  queue_report.py [--hours H] [--json]     (default: the last 24 h; times UTC)

Four blocks, then a verdict list (each line is one thing to look at; `ok` when there is none):
  health      every guard from host_guard.checks() (crons, earlyoom, MGLRU, sshd), plus liveness: the governor and
              leak watcher logged within 3 min, the reaper within 2 h, no job `running` with a dead worker.
  friction    is it blocking too much? queue waits (p50/p95/max, jobs held >= 60 s), wait seconds per hold reason,
              the labels that waited longest, queue timeouts (exit 75), hook denials per target, preempts and how
              each ended (rerun ok, gave up, failed).
  protection  is it blocking too little? leaks (heavy work outside the queue), governor stalls with no job to
              preempt (pressure from unqueued work), earlyoom and kernel OOM kills, peak memory PSI.
  correctness lost/signalled/cancelled jobs, preempt kills logged without a matching `preempted` line.

Sources (all under $HOSTQ_DIR, ~/.local/state/hostq): events.jsonl(.1), govern.log, leaks.jsonl(.1),
denials.jsonl(.1), leak-watch.log, reap.log, jobs/. The journal (earlyoom, kernel OOM) unless QR_NO_JOURNAL=1.
Why: the system had logs but no rollup, so "is it in my way, or not doing enough?" took an ad-hoc analysis each
time (plans/stronghold/open/example-host-memory-livelock, Step 6).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import host_guard

STATE = Path(os.environ.get("HOSTQ_DIR") or Path.home() / ".local/state/hostq")
NO_JOURNAL = os.environ.get("QR_NO_JOURNAL") == "1"
TIGHT_P95 = 600  # a p95 queue wait above this is friction worth a look
REPEAT_DENY = 5  # a target denied this often: check whether it is light

HOLDS = (  # hostq REASON text -> category
    # run-alone rows come first: HOLDS is first-match-wins and the running-hold text embeds the job label, so a label
    # such as "memory pressure x" must not hit a later substring row. "run-alone" is deliberately absent from
    # KEY_CATEGORY so category() falls through to the text and the drain and running holds stay separate categories.
    ("to drain", "run-alone drain"), ("running alone", "run-alone running"),
    ("queued ahead", "fifo (jobs ahead)"), ("slots full", "slots full"), ("cpu pressure", "cpu pressure"),
    ("memory pressure", "memory pressure"), ("MemAvailable", "memory admission"),
    ("governor preempted", "governor cooldown"), ("OOM kill", "oom cooldown"),
)


KEY_CATEGORY = {  # hostq REASON_KEY -> category (stable across drifting REASON text)
    "fifo": "fifo (jobs ahead)", "slots": "slots full", "psi-cpu": "cpu pressure", "psi-mem": "memory pressure",
    "declared": "memory admission", "mem-unreadable": "memory admission", "cooldown": "governor cooldown",
    "oom": "oom cooldown", "exclusive": "exclusive",
}


def category(e: dict) -> str:
    """Hold category of a queued/reason-changed event: its reason_key when known, else the REASON text."""
    return KEY_CATEGORY.get(e.get("reason_key", ""), "") or hold(e.get("reason", ""))


def rows(name: str, cutoff: float) -> list[dict]:
    out = []
    for path in (STATE / f"{name}.1", STATE / name):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("epoch", 0) >= cutoff:
                out.append(row)
    return sorted(out, key=lambda r: r.get("epoch", 0))


def log_lines(name: str) -> list[tuple[int, str]]:
    """govern.log style: '<iso> epoch=<n> <text>'."""
    out = []
    for path in (STATE / f"{name}.1", STATE / name):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = re.match(r"\S+ epoch=(\d+) (.*)", line)
            if m:
                out.append((int(m.group(1)), m.group(2)))
    return out


def pct(values: list[int], q: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


def hold(reason: str) -> str:
    return next((cat for key, cat in HOLDS if key in reason), "other")


def journal(args: list[str], since: float) -> list[str]:
    if NO_JOURNAL:
        return []
    try:
        out = subprocess.run(["journalctl", "--no-pager", "-q", "-o", "short-iso", "--since", f"@{int(since)}", *args],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return out.stdout.splitlines()


def age(epoch: float | None, now: float) -> int | None:
    return None if epoch is None else int(now - epoch)


def health(now: float) -> list[dict]:
    items = [{"name": r["name"], "ok": r["state"] in ("ok", "skipped"), "detail": r["state"], "fix": r["fix"]}
             for r in host_guard.checks()]
    gov = log_lines("govern.log")
    gov_age = age(gov[-1][0] if gov else None, now)
    items.append({"name": "governor ran", "ok": gov_age is not None and gov_age < 180,
                  "detail": f"last log {gov_age}s ago" if gov_age is not None else "never", "fix": ""})
    scans = rows("leak-watch.log", 0)
    scan_age = age(scans[-1]["epoch"] if scans else None, now)
    items.append({"name": "leak watcher ran", "ok": scan_age is not None and scan_age < 180 and scans[-1].get("rc") == 0,
                  "detail": (f"last scan {scan_age}s ago rc={scans[-1].get('rc')}" if scans else "never"), "fix": ""})
    try:
        reap_age = int(now - (STATE / "reap.log").stat().st_mtime)
    except OSError:
        reap_age = None
    items.append({"name": "stack reaper ran", "ok": reap_age is not None and reap_age < 7200,
                  "detail": f"last log {reap_age}s ago" if reap_age is not None else "never", "fix": ""})
    dead = []
    for job in sorted((STATE / "jobs").glob("*/")):
        try:
            if (job / "state").read_text().strip() != "running":
                continue
            pid = (job / "pid").read_text().strip()
        except OSError:
            continue
        if pid.isdigit() and not Path(f"/proc/{pid}").exists():
            dead.append(job.name)
    items.append({"name": "running jobs have live workers", "ok": not dead,
                  "detail": f"dead: {', '.join(dead)}" if dead else "ok", "fix": "hostq.sh gc" if dead else ""})
    return items


def friction(ev: list[dict], cutoff: float, now: float) -> dict:
    starts = [e for e in ev if e["event"] == "start"]
    waits = [int(e.get("waited", 0)) for e in starts]
    by_hold: dict[str, int] = {}
    by_label: dict[str, int] = {}
    pending: dict[str, tuple[int, str]] = {}
    for e in ev:
        jid = e.get("id", "")
        if jid in pending and e["event"] in ("queued", "reason-changed", "start", "timeout", "cancel", "lost"):
            t0, cat = pending.pop(jid)
            by_hold[cat] = by_hold.get(cat, 0) + max(0, e["epoch"] - t0)
        if e["event"] in ("queued", "reason-changed"):
            pending[jid] = (e["epoch"], category(e))
    for jid, (t0, cat) in pending.items():  # still waiting
        by_hold[cat] = by_hold.get(cat, 0) + max(0, int(now) - t0)
    for e in starts:
        by_label[e.get("label", "?")] = by_label.get(e.get("label", "?"), 0) + int(e.get("waited", 0))
    denials = rows("denials.jsonl", cutoff)
    per_target: dict[str, int] = {}
    for d in denials:
        key = f"{d.get('kind')} {d.get('what')}"
        per_target[key] = per_target.get(key, 0) + 1
    preempted = {e["id"] for e in ev if e["event"] == "preempt"}
    outcome: dict[str, int] = {}
    tba = too_big_alone_ids(ev)
    for jid in preempted:
        end = next((e for e in reversed(ev) if e.get("id") == jid and e["event"] in ("end", "cancel", "lost")), None)
        if jid in tba:
            key = "too big alone"
        elif end is None:
            key = "still running or queued"
        elif end["event"] != "end":
            key = end["event"]
        else:
            key = {"0": "rerun ok", "75": "gave up (75)"}.get(str(end.get("rc")), f"failed rc={end.get('rc')}")
        outcome[key] = outcome.get(key, 0) + 1
    return {
        "jobs": len(starts), "light_jobs": sum(str(e.get("weight")) == "0" for e in starts),
        "wait_p50": pct(waits, 0.5), "wait_p95": pct(waits, 0.95), "wait_max": max(waits, default=0),
        "held_60s": sum(w >= 60 for w in waits),
        "wait_by_hold": dict(sorted(by_hold.items(), key=lambda kv: -kv[1])),
        "wait_by_label": dict(sorted(by_label.items(), key=lambda kv: -kv[1])[:5]),
        "timeouts": sum(e["event"] == "timeout" for e in ev),
        "denials": len(denials), "denial_sessions": len({d.get("session") for d in denials}),
        "denials_by_target": dict(sorted(per_target.items(), key=lambda kv: -kv[1])[:10]),
        "preempts": len([e for e in ev if e["event"] == "preempt"]), "preempt_outcomes": outcome,
    }


def protection(ev: list[dict], cutoff: float) -> dict:
    leaks = rows("leaks.jsonl", cutoff)
    real = [r for r in leaks if r.get("kind") != "exempt"]
    by_kind: dict[str, int] = {}
    for r in real:
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
    gov = [(t, s) for t, s in log_lines("govern.log") if t >= cutoff]
    earlyoom = [ln for ln in journal(["-u", "earlyoom"], cutoff) if re.search(r"sending SIG\w+ to process", ln)]
    kernel = journal(["-k", "--grep", "out of memory: Killed", "--case-sensitive=false"], cutoff)
    cgroup = [ln for ln in kernel if "Memory cgroup" in ln]  # a cap doing its job, not a host OOM
    psi = [float(e.get("mem_psi", 0) or 0) for e in ev]
    return {
        "leaks": len(real), "leaks_by_kind": by_kind,
        "leak_samples": [f"{r['ts']} {r['kind']} {(r.get('command') or r.get('container') or '')[:80]}" for r in real[-5:]],
        "hot_episodes": sum(s.startswith("hot:") for _, s in gov),
        "stalls_without_a_job": sum("no running hostq job" in s for _, s in gov),
        "earlyoom_kills": len(earlyoom), "earlyoom_samples": [ln[:160] for ln in earlyoom[-3:]],
        "kernel_oom_kills": len(kernel) - len(cgroup), "cgroup_oom_kills": len(cgroup), "mem_psi_peak": max(psi, default=0.0),
        "events_mem_psi_over_10": sum(p > 10 for p in psi),
    }


def too_big_alone_ids(ev: list[dict]) -> set:
    """Ids of jobs hostq ended with the too-big-alone event (rc 90); rc 90 without the event stays a plain failure."""
    return {e.get("id") for e in ev if e.get("event") == "too-big-alone"}


def too_big_alone_labels(ev: list[dict]) -> list[str]:
    return [str(e.get("label", "?")) for e in ev if e.get("event") == "too-big-alone"]


def correctness(ev: list[dict], cutoff: float) -> dict:
    gov = [(t, s) for t, s in log_lines("govern.log") if t >= cutoff]
    marked = sum(s.startswith("hot:") and "-> preempt" in s for _, s in gov)
    killed = sum(s.startswith("preempted ") for _, s in gov)
    tba = too_big_alone_ids(ev)
    return {
        "lost": sum(e["event"] == "lost" for e in ev), "signalled": sum(e["event"] == "signalled" for e in ev),
        "cancelled": sum(e["event"] == "cancel" for e in ev),
        "failed_rc": sum(e["event"] == "end" and str(e.get("rc")) not in ("0", "75")
                         and e.get("id") not in tba for e in ev),
        "too_big_alone": too_big_alone_labels(ev),
        "preempt_marked": marked, "preempt_killed": killed,
    }


def verdicts(h: list[dict], f: dict, p: dict, c: dict) -> list[str]:
    out = [f"DOWN: {i['name']} ({i['detail']})" + (f" -> {i['fix']}" if i["fix"] else "") for i in h if not i["ok"]]
    if f["wait_p95"] > TIGHT_P95:
        top = next(iter(f["wait_by_hold"]), "?")
        out.append(f"TOO TIGHT: p95 queue wait {f['wait_p95']}s > {TIGHT_P95}s, mostly '{top}'")
    out += [f"CHECK: '{t}' denied {n}x; if it is light, add it to Light targets"
            for t, n in f["denials_by_target"].items() if n >= REPEAT_DENY]
    if f["timeouts"]:
        out.append(f"TOO TIGHT: {f['timeouts']} job(s) gave up queueing (exit 75)")
    if f["preempts"]:
        out.append(f"PREEMPTS: {f['preempts']} ({', '.join(f'{k} {v}' for k, v in f['preempt_outcomes'].items())})")
    if p["leaks"]:
        out.append(f"TOO LOOSE: {p['leaks']} leak(s) skipped the queue ({p['leaks_by_kind']}); make queue-leaks")
    if p["stalls_without_a_job"]:
        out.append(f"TOO LOOSE: {p['stalls_without_a_job']} stall(s) with no hostq job to preempt (unqueued pressure)")
    if p["earlyoom_kills"] or p["kernel_oom_kills"]:
        out.append(f"BACKSTOP FIRED: earlyoom {p['earlyoom_kills']}, kernel OOM {p['kernel_oom_kills']}")
    if c["preempt_marked"] != c["preempt_killed"]:
        out.append(f"BROKEN: {c['preempt_marked']} preempt(s) marked, {c['preempt_killed']} kill(s) logged")
    if c["too_big_alone"]:
        out.append(f"TOO BIG ALONE: {len(c['too_big_alone'])} job(s) did not fit even alone ({', '.join(c['too_big_alone'])})")
    if c["lost"]:
        out.append(f"CHECK: {c['lost']} job(s) lost their worker")
    return out or ["ok"]


def secs(n: int) -> str:
    return f"{n // 3600}h{n % 3600 // 60:02d}m" if n >= 3600 else (f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s")


def render(r: dict) -> str:
    f, p, c = r["friction"], r["protection"], r["correctness"]
    lines = [f"queue report, last {r['hours']:g} h (UTC, generated {r['generated']})", "", "verdict:"]
    lines += [f"  {v}" for v in r["verdict"]]
    lines += ["", "health:"]
    lines += [f"  {'ok ' if i['ok'] else 'BAD'}  {i['name']}: {i['detail']}" for i in r["health"]]
    lines += ["", "friction (blocking too much?):",
              f"  jobs started {f['jobs']} ({f['light_jobs']} light); wait p50 {secs(f['wait_p50'])} "
              f"p95 {secs(f['wait_p95'])} max {secs(f['wait_max'])}; held >= 60 s: {f['held_60s']}",
              "  wait by hold reason: " + (", ".join(f"{k} {secs(v)}" for k, v in f["wait_by_hold"].items()) or "none"),
              "  longest waits by label: " + (", ".join(f"{k} {secs(v)}" for k, v in f["wait_by_label"].items() if v) or "none"),
              f"  queue timeouts (75): {f['timeouts']}",
              f"  hook denials: {f['denials']} from {f['denial_sessions']} session(s)"]
    lines += [f"    {n:>3}  {t}" for t, n in f["denials_by_target"].items()]
    lines += [f"  preempts: {f['preempts']}" + (f" -> {f['preempt_outcomes']}" if f["preempts"] else ""),
              "", "protection (blocking too little?):",
              f"  leaks: {p['leaks']} {p['leaks_by_kind'] or ''}".rstrip()]
    lines += [f"    {s}" for s in p["leak_samples"]]
    lines += [f"  governor hot episodes: {p['hot_episodes']}; stalls with no job to preempt: {p['stalls_without_a_job']}",
              f"  earlyoom kills: {p['earlyoom_kills']}; host OOM kills: {p['kernel_oom_kills']}; "
              f"memory-cgroup kills inside a cap: {p['cgroup_oom_kills']}"]
    lines += [f"    {s}" for s in p["earlyoom_samples"]]
    lines += [f"  mem PSI peak at a queue event: {p['mem_psi_peak']}% ({p['events_mem_psi_over_10']} events > 10%)",
              "", "correctness:",
              f"  lost {c['lost']}, signalled {c['signalled']}, cancelled {c['cancelled']}, ended rc!=0/75 {c['failed_rc']}; "
              f"preempts marked {c['preempt_marked']} / killed {c['preempt_killed']}"]
    return "\n".join(lines)


def report(hours: float) -> dict:
    now = time.time()
    cutoff = now - hours * 3600
    ev = rows("events.jsonl", cutoff)
    r = {"hours": hours, "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
         "health": health(now), "friction": friction(ev, cutoff, now), "protection": protection(ev, cutoff),
         "correctness": correctness(ev, cutoff)}
    r["verdict"] = verdicts(r["health"], r["friction"], r["protection"], r["correctness"])
    return r


def main(argv: list[str]) -> int:
    try:
        hours = float(argv[argv.index("--hours") + 1]) if "--hours" in argv else 24.0
    except (IndexError, ValueError):
        print(__doc__, file=sys.stderr)
        return 2
    r = report(hours)
    print(json.dumps(r) if "--json" in argv else render(r))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
