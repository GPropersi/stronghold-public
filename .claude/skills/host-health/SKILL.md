---
name: host-health
description: Check whether the current host is healthy right now and name the culprit - memory, swap, PSI, slice budgets, GPU VRAM, the hostq queue, disk, failed services and recent kernel/earlyoom OOM kills - via `make host-health`, then dig into each flag. Use for "is the host ok", "/host-health", "why is everything slow", "what got OOM-killed", "watch the host while X runs", or before starting heavy work on a box that has been struggling.
---

# Host Health

One read of "is this box healthy, and if not, where is the problem?", for whatever host you are on (run
`hostname` first; never assume which machine this is). The checks are deterministic code (`host_health.py` in
the stronghold scripts' `lib/`, run only through `make host-health`); this skill runs it and investigates what it
flags. Never hand-roll the
checks with ad-hoc `free`/`journalctl`/`ps` sweeps first: the script already reads them, with timeouts, and
reports a tool it could not run as `unavailable` rather than healthy.

## 1. Snapshot

```
make host-health                         # verdict + flags, events from the last 60 min
make host-health ARGS="--window 240"     # look further back (e.g. "what happened this afternoon")
make host-health ARGS="--json"           # for scripting; same data
```

Exit 0 = ok, 1 = warn, 2 = crit (make prints `Error 1`/`Error 2` for those: that is the verdict, not a crash).
Relay the verdict line and the flags verbatim, worst first, with times in the user's zone (Pacific; the
kernel lines are already host-local).

## 2. Dig into each flag (only the ones shown)

| Flag | Next read |
|---|---|
| `KERNEL OOM` | `hostq.sh events -n 40` around that time: what started in the ~30 s before (a GPU model load, a suite, a VM)? The victims are whoever had the highest `oom_score_adj` (200 = user units), not the cause; `largest` and the job that started just before are the suspects. A burst invisible to MemAvailable (GPU driver pinning) only shows as a swap jump: use `--watch` on a rerun. |
| `EARLYOOM` | `journalctl -u earlyoom --since -2h` for the victim and the memory state it saw. |
| `MemAvailable ... reserve`, `memory stall`, `memory pressure` | The named biggest cgroup; then `hostq.sh status` (is the queue admitting into pressure?) and `make queue-leaks` (heavy work outside the queue). |
| `swap N/M used` | Not an emergency alone, but it means a sudden burst goes straight to the OOM killer; say so before heavy or GPU work starts. |
| `<zone>.slice at N of its limit` | Work inside that zone will be throttled or killed inside it (contained). Name the zone's biggest cgroup from the list. |
| `hostq job(s) lost` | The label names the suite that died with its worker; it needs a rerun by whoever owns it. Report it, do not rerun another session's work on your own. |
| `governor preempted` | `tail ~/.local/state/hostq/govern.log` for the stall that triggered it. |
| `too big alone` | A job was preempted again while running alone (hostq exit 90, a STOP, not a test failure). Read `~/.local/state/hostq/govern.log` and the `too-big-alone` event in `~/.local/state/hostq/events.jsonl` (`cap`, `mem_avail_kib`, `reason` fields) for the pressure that hit it, and check the host is quiet before anyone reruns it. |
| `queue leak(s)` | `make queue-leaks`. |
| `failed user services` | `systemctl --user status <unit>` for why; a desktop/agent unit killed by an OOM usually just needs `systemctl --user restart <unit>`. Ask before restarting anything that is not obviously collateral. |
| `VRAM` | `nvidia-smi` for who holds it before a model load. |
| `/ or /tmp N% used` | `make disk-report`; /tmp is a RAM tmpfs with a quota. |
| `<tool> unavailable` | That block did not run; say which checks are missing instead of calling the host healthy. |

Contained cgroup OOM kills (`[OK]`) are a cap doing its job; mention the count only.

## 3. Watch (live)

```
make host-health ARGS="--watch 2 --for 600"     # one line per 2 s sample, flags as they appear
```

Use it while a risky job runs (a first GPU model load, a big suite) or when the user asks for live updates. It
adds what a snapshot cannot see: a **swap jump** (>= 512 MB between samples) and a **MemAvailable drop**
(>= 2 GB), plus new kernel OOM kills as they happen. Run it in the background with output to
`/tmp/claude/<unique-prefix>-health-watch.txt` (the shared scratch dir) and read it after, instead of polling.
Never leave a watch running unattended past the job it covers.

## Rules

- Read-only: the script and this skill change nothing. Any fix (killing a job, restarting a unit, a sudo
  change) is a separate step that follows the usual confirmation rules.
- A healthy snapshot is not proof the last hour was fine when the window was short: widen `--window`.
- Record a new failure pattern in `misc/infra-notes.md` (and, if the script missed it, add a check plus a test
  in the scripts' `tests/test_host_health.py`).
