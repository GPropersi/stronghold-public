#!/usr/bin/env bash
#
# hostq.sh — host-wide FIFO job queue. Heavy jobs (test suites, builds) from ANY repo or Claude
# session wait their turn instead of piling onto a loaded host, and each job runs as a detached
# `systemd-run --user` unit so it survives the launching shell being killed (e.g. Claude Code's
# background-shell memory reaper). Self-contained on purpose: no stronghold or repo files are read,
# so the file can be vendored anywhere; nothing in a sub-repo needs to know it exists.
#
# Usage:
#   hostq.sh run [--label L] [--weight N] [--mem-need SIZE] [--max-wait SEC] [--exclusive] [--detach|--inline] -- <cmd> [args...]
#   hostq.sh status [--all] [--json] [--cmd] [--id <job>]
#                                         queue, running jobs, host pressure (--all adds the newest HOSTQ_STATUS_RECENT
#                                         finished). --json carries `session` and `mode` per job, and `cmd` (control
#                                         characters turned to spaces; arguments may carry secrets) only with --cmd or
#                                         --id. Read-only: never deletes or marks lost; a waiting/running job whose
#                                         worker is gone is flagged worker_gone (JSON) / [worker gone] (text) until the
#                                         governor marks it lost (next tick, about a minute)
#   hostq.sh wait <id> [--max SEC]        follow a job's output until it ends; exits with its rc
#   hostq.sh result <id>                  print state + rc; exits with the job's rc (75 queue timeout)
#   hostq.sh log <id>                     print the job's output so far
#   hostq.sh cancel <id>                  stop a waiting or running job (rc 130)
#   hostq.sh events [-n N]                last N lines of the JSONL event log (default 20)
#   hostq.sh peaks [--group G] [--last N] [--json]   per-group summary of peaks.jsonl (read-only; totals cover rc 0 rows)
#   hostq.sh gc                           drop finished jobs older than HOSTQ_KEEP_DAYS and mark lost ones (the governor
#                                         also runs it once per `govern` invocation, i.e. each minute under cron)
#   hostq.sh govern [--for SEC|--once]    the memory governor (cron runs `govern --for 55` every minute)
#   hostq.sh cleanup [--dry-run]          run the numbered steps in hostq-cleanup.d/ (stale /tmp caches, idle stacks, old
#                                         /tmp/claude files) under a non-blocking lock and per-step and total time budgets
#
# Semantics:
#   * Strict FIFO. A job starts when it is the oldest waiting job, the running weights plus its own
#     fit in HOSTQ_SLOTS (a job heavier than all slots runs alone), and host pressure is calm
#     (cpu `some avg10` <= HOSTQ_CPU_PSI_MAX, memory `some avg10` <= HOSTQ_MEM_PSI_MAX).
#   * Light jobs (--weight 0, e.g. capped.sh with a small --mem) take no slot and queue FIFO only among
#     themselves, so a lint or a probe never waits behind a 25-minute suite. They still pass every
#     pressure and memory check below, and their --mem-need stays reserved for as long as they run.
#   * Exclusive jobs (--exclusive; capped.sh sets it for GPU model loaders such as llama-cli) start only when NO job
#     is running, light ones included, and while one runs nothing else starts; an older waiting exclusive job also
#     holds back light jobs. Why: on 2026-12-25 (15:00 and 15:10 PST) a Vulkan llama-cli load briefly pinned several
#     GB of RAM in the NVIDIA driver, which no cgroup cap, MemAvailable reading or earlyoom sees; the global OOM
#     killer then took a queued test suite as well as desktop services (all oom_score_adj 200).
#   * Memory admission (PSI alone admitted the suite that livelocked the host on 2026-12-24 at mem
#     avg10 0.66): MemAvailable minus HOSTQ_MEM_RESERVE minus the --mem-need of jobs started in the
#     last HOSTQ_MEM_RAMP seconds (not at their peak yet) must cover this job's --mem-need
#     (SIZE = <n>K|M|G, default 0, so the reserve alone still applies); memory `some avg60` <=
#     HOSTQ_MEM_PSI60_MAX; and no OOM kill (kernel or earlyoom, read from the journal) in the last
#     HOSTQ_OOM_COOLDOWN seconds. An unreadable MemAvailable holds the job (fail closed); an
#     unreadable journal skips only the OOM check.
#   * Lone head: a weighted head held only by its declared --mem-need, with no weighted job running, is
#     admitted once it has waited HOSTQ_LONE_AFTER seconds (300; 0 = off) if MemAvailable still covers the
#     reserve plus ramping/light needs; it logs a `lone-admit` event. Otherwise a need the idle host can
#     never meet (6G gate, 2026-12-28) held every weighted job behind it until max-wait. The governor's
#     preempt and run-alone recovery still correct a lone job that does not fit.
#   * Governor (admission is a forecast; this corrects it): the host is hot when the sessions' cgroup
#     (HOSTQ_GOV_PROTECT_PSI, claude.slice) has memory `full avg10` > HOSTQ_GOV_FULL_MAX or `some avg10` >
#     HOSTQ_GOV_SOME_MAX; when host-wide PSI crosses those limits while MemAvailable < HOSTQ_GOV_GLOBAL_GATE; or
#     when MemAvailable < HOSTQ_GOV_MIN_AVAIL. Host-wide PSI alone is not enough: it also counts a job stalling
#     inside its own cap (five false preempts on 2026-12-25 at 6.1-6.8G free). After HOSTQ_GOV_SUSTAIN hot samples it
#     preempts the newest running job (weighted before light): process group TERM then KILL, worktree stack
#     stopped, admission held HOSTQ_GOV_COOLDOWN s. A detached weighted, non-exclusive job is requeued at its old
#     position with a persisted `run-alone` flag and reruns from the start (stack started again first), starting only
#     once no other weighted or exclusive job runs, and no other weighted job starts beside it. If that flagged run
#     (or an exclusive detached job) is preempted, it ends with exit 90 (`too-big-alone` event): STOP, check the host
#     before rerunning. A light detached job keeps the bounded path (requeued at most HOSTQ_GOV_MAX_PREEMPT times,
#     then exit 75); that bound also governs every class when recovery is off. An inline job exits 75 (it cannot be
#     requeued or run alone). The `$STATE_DIR/preempt-recovery` file (`on`/`off`; unrecognised = off; read at every
#     preempt, wins over the env HOSTQ_PREEMPT_RECOVERY, default on) switches recovery off for every class. A
#     preempted job never times out on --max-wait (never-preempted jobs keep it; not gated on the switch). A job that
#     already exited 0 keeps its result. Logged as `preempt`/`requeue`/`too-big-alone` events and in govern.log.
#   * Waiting is not failure: a queued job prints `hostq: QUEUED pos N ...` when its hold KEY changes (REASON_KEY:
#     fifo, exclusive, run-alone, slots, psi-cpu, psi-mem, mem-unreadable, declared, cooldown, oom; never on a text-only
#     change) and every HOSTQ_ANNOUNCE seconds, naming what it waits on. A wait longer than --max-wait (default
#     HOSTQ_MAX_WAIT) ends with exit 75 (EX_TEMPFAIL: still queued, NOT a failed test): rerun or `hostq.sh wait` later.
#   * `run --inline` queues the same way but then runs the command in the CALLER's process (stdin,
#     stdout, stderr and cgroup pass through; no detached unit, so it dies with its caller). Queue
#     lines go to stderr. capped.sh uses it.
#   * `run` follows the job in the foreground and exits with its rc. SIGTERM/SIGHUP to the follower
#     DETACH it (the job keeps running; `hostq.sh wait|result <id>` later); SIGINT (Ctrl-C) cancels it.
#   * A command started inside a hostq job is passed through unqueued (HOSTQ_JOB_ID is set), so a
#     queued wrapper may call other wrapped scripts without deadlocking.
#   * Every state change is one JSONL line in $HOSTQ_DIR/events.jsonl: UTC `ts` + integer `epoch`
#     (same instant, always both) plus load1 and cpu/mem PSI at that moment. Waiting jobs emit `queued` (first
#     announce) and `reason-changed` (hold key changed: from_key, reason_key, reason); `queued`, `timeout` and
#     `start` carry `reason_key` (always "" on `start`). Readers ignore event names and fields they do not know.
#   * Active index: $HOSTQ_DIR/active/<id> (empty files) lists the jobs that may be waiting or running, kept by every
#     state change (set_state), so a reader can scan it instead of every job dir. active/.ready holds the format
#     version (1); active/.watermark is the highest job id that already had a state when membership was decided.
#     The index is trusted only with .ready and no stateful non-member above the watermark (a worker of an older
#     hostq.sh never indexes); otherwise a reader does the full scan and repairs it with a reconcile. Reconcile lines
#     go to index.log (govern.log is the governor's heartbeat only).
#   * Limits: the unit cgroup covers host-side processes. Work a job hands to Docker (`docker exec`
#     workers) lives in Docker's cgroup, so stopping a job does not stop those. Therefore a job that is
#     cancelled, lost, or killed by a signal (rc >= 128) for a cwd inside a `.claude/worktrees/<slug>`
#     also gets that worktree's compose stack `docker stop`ped (lib/host_stacks.py stop; logged to
#     reap.log; HOSTQ_NO_STACK_STOP=1 disables, and on a `cancel` it is recorded on the job (`nostack`) so the worker's
#     own end-of-job stop honours it too). Containers are stopped, never removed.
#   * Cancel: TERM only, never KILL. A process is the job's when it is in the job's unit cgroup or has HOSTQ_JOB_ID=<id>
#     in its environ (plus the worker while its pid and start time match), so a reused pid or process group is never
#     signalled. `cancel` waits up to HOSTQ_CANCEL_WAIT s (default 10) for them to go and exits non-zero naming the
#     survivors; the state is recorded `cancelled` first, and a `cancel` on a cancelled job that still has processes
#     retries the stop. Jobs record the submitting Claude session (`session`, from CLAUDE_CODE_SESSION_ID); `status
#     --json` lists `session` and `mode` per job, and `cmd` (whole command, control characters as spaces; arguments may
#     carry secrets) only with `status --json --cmd` or `--id`; `status --id <job>` (repeatable) lists exactly those jobs
#     in any state (how a caller finds a finished job's leftovers).
#   * Cleanup: manual only for now. `cleanup` ignores the cooldown (HOSTQ_CLEANUP_COOLDOWN is read only by the later
#     automatic trigger); a real run writes $HOSTQ_DIR/cleanup-stamp (its start epoch) at start, a dry run never does.
#     One `cleanup` event per step and one `cleanup-end` per run; step output goes to cleanup.log prefixed `step=<name>`.
#   * Job memory peaks: a detached job whose worker sits in its own hostq-<id>.service cgroup records `peak_kib` (the
#     unit's memory.peak, which includes page cache and tmpfs charged to the unit and is capped by HOSTQ_MEM_MAX (5G),
#     so it is an upper bound on need) in the job dir, on its `end` event (with mem_need_kib, total_kib, group =
#     `<first label word>/<repo>`) and as one row in $HOSTQ_DIR/peaks.jsonl (rotated at 1 MB to peaks.jsonl.1). A value
#     that is unknown is absent, never 0. Inline jobs record no peak. A failed history write prints a
#     `hostq: note: peaks.jsonl: ...` line and never changes the job's rc.
#     Every detached attempt also runs a sampler: the worker samples at the start and end of each attempt and a
#     background loop every HOSTQ_SAMPLE_SEC in between. `ctr_kib` = the largest growth of docker-work.slice
#     (HOSTQ_DOCKER_SLICE) over the attempt's baseline (so other jobs' containers count, and a spike shorter than
#     the interval is missed); `min_avail_kib` = the lowest MemAvailable seen. Both are the max/min over preempt
#     reruns; a rerun's baseline is taken after start_stacks, so that attempt can under-report and the first
#     attempt's value is kept. `total_kib` = peak_kib + ctr_kib. An unreadable source prints one
#     `hostq: note: sampler: <what> unreadable` line per attempt.
#   * Attribution: a `cancel` event records the caller's process ancestry; a `signalled` event records
#     the signal, the unit cgroup's oom_kill count and the load/PSI at that moment (a handler cannot read
#     the sender pid, so "who sent it" is answered by cancel-vs-oom-vs-neither plus the ancestry).
#
# Env: HOSTQ_DIR (state, default ~/.local/state/hostq) · HOSTQ_SLOTS (MemTotal/5G, 2..nproc/2) · HOSTQ_CPU_PSI_MAX (50)
#      HOSTQ_MEM_PSI_MAX (5) · HOSTQ_MEM_PSI60_MAX (2) · HOSTQ_MEM_RESERVE (MemTotal/10, >= 2G) · HOSTQ_MEM_RAMP (120)
#      HOSTQ_LONE_AFTER (300)
#      HOSTQ_OOM_COOLDOWN (600) · HOSTQ_MAX_WAIT (3600) · HOSTQ_ANNOUNCE (30) · HOSTQ_POLL (2)
#      governor: HOSTQ_GOV_FULL_MAX (10) · HOSTQ_GOV_SOME_MAX (40) · HOSTQ_GOV_MIN_AVAIL (3/4 of the reserve)
#      HOSTQ_GOV_GLOBAL_GATE (2x the reserve) · HOSTQ_GOV_PROTECT_PSI (claude.slice's memory.pressure; empty: none)
#      HOSTQ_GOV_SUSTAIN (2) · HOSTQ_GOV_INTERVAL (5) · HOSTQ_GOV_GRACE (10) · HOSTQ_GOV_SETTLE (30)
#      HOSTQ_GOV_COOLDOWN (180) · HOSTQ_GOV_MAX_PREEMPT (2)
#      HOSTQ_PREEMPT_RECOVERY (on; `off` = legacy bounded preempt path)
#      HOSTQ_SAMPLE_SEC (5: seconds between sampler ticks; a non-positive or non-numeric value falls back to 5)
#      HOSTQ_DOCKER_SLICE (/sys/fs/cgroup/docker.slice/docker-work.slice/memory.current: a file holding bytes)
#      HOSTQ_OVER_NEED_PCT (80: an integer 1-1000, else 80; a job whose total_kib is strictly above this percent of a
#      non-zero --mem-need prints `hostq: WARN '<label>' used X of its Y memory reservation (N%)` and emits an
#      `over-need` event right after `end`; need 0, an unknown peak and inline jobs never warn)
#      HOSTQ_KEEP_DAYS (3) · HOSTQ_UNIT_PROPS (extra `-p` args for systemd-run, e.g. "-p CPUWeight=50")
#      HOSTQ_MEM_MAX (5G: each job unit gets MemoryMax and MemorySwapMax=0, so a runaway job dies alone and never
#      takes the host or the Claude sessions down; HOSTQ_UNIT_PROPS may override it)
#      HOSTQ_INDEX_LOCK_WAIT (2: seconds a reconcile waits for the queue lock) · HOSTQ_GC_LOCK_WAIT (10: the same for
#      the governor's reconcile and for each member's lock in gc) · HOSTQ_STATUS_RECENT (20: finished jobs `status --all` adds)
#      HOSTQ_CACHE_ROOT (~/.cache/hostq-tmp: where a worker defaults NODE_COMPILE_CACHE, GOTMPDIR and PWTEST_CACHE_DIR
#      so those caches stay off the RAM-backed /tmp; a caller's own value wins; the root must be an absolute path
#      named hostq-tmp or the defaults are skipped; spawn_worker forwards it to the unit with the other HOSTQ_*)
#      cleanup: HOSTQ_CLEANUP_STEP_TIMEOUT (300 s per step) · HOSTQ_CLEANUP_TOTAL_TIMEOUT (900 s per run)
#      HOSTQ_CLEANUP_COOLDOWN (900 s, read only by the automatic trigger) · HOSTQ_CLEANUP_TMP_ROOT (/tmp)
#      HOSTQ_CLEANUP_CLAUDE_DIR (/tmp/claude) · HOSTQ_CLEANUP_REAPER (stack-reap.sh next to this file)
#      (HOSTQ_STATUS_TIMEOUT and HOSTQ_BIN are read by lib/host_stacks.py, not here)
#      test seams: HOSTQ_NO_UNIT=1 (detach with setsid instead of systemd-run) · HOSTQ_PSI_DIR
#      HOSTQ_CLEANUP_STEPS_DIR · HOSTQ_CLEANUP_PROC · HOSTQ_CLEANUP_ALLOWED_PREFIX (all three honoured only with HOSTQ_NO_UNIT=1)
#      HOSTQ_STACKS_HELPER=<python script> (honoured only with HOSTQ_NO_UNIT=1: replaces lib/host_stacks.py in stop_stacks)
#      HOSTQ_MEMINFO (meminfo file) · HOSTQ_JOURNALCTL (journalctl binary; empty disables the OOM check)
#      HOSTQ_TRACE_OPENS=<file> (honoured only with HOSTQ_NO_UNIT=1: append "<id> <key>" for every job file read)
#      HOSTQ_PEAK_FILE=<file of bytes> (honoured only with HOSTQ_NO_UNIT=1: stands in for the unit's memory.peak)
# Hidden `_index` subcommands (test seams / operator repair): check (prints trusted|untrusted, rc 0|1) · reconcile ·
#      list (member ids) · reconcile-locked-probe (test seam) · lose-if-dead <id> (test seam) ·
#      pick-victim (test seam: takes the lock, prints pick_victim's result, never reconciles)
# Exit: job rc | 75 queue wait exceeded | 90 too big alone (preempted while running alone; STOP) | 2 usage |
#       70 cannot use the state dir
#       cleanup only: 0 all steps ok | 1 a step failed or timed out | 73 another cleanup holds the lock | 124 total budget
#       exhausted | 143/130 the runner was killed by TERM/INT
set -uo pipefail

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
STATE_DIR="${HOSTQ_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/hostq}"
LC_COLLATE=C # byte order for every glob listing (job ids are fixed-width, so string order is FIFO order)
JOBS="$STATE_DIR/jobs"
ACTIVE="$STATE_DIR/active"
LOCK="$STATE_DIR/lock"
EVENTS="$STATE_DIR/events.jsonl"
PEAKS="$STATE_DIR/peaks.jsonl"
CPU_PSI_MAX="${HOSTQ_CPU_PSI_MAX:-50}"
MEM_PSI_MAX="${HOSTQ_MEM_PSI_MAX:-5}"
MAX_WAIT="${HOSTQ_MAX_WAIT:-3600}"
ANNOUNCE="${HOSTQ_ANNOUNCE:-30}"
POLL="${HOSTQ_POLL:-2}"
KEEP_DAYS="${HOSTQ_KEEP_DAYS:-3}"
PSI_DIR="${HOSTQ_PSI_DIR:-/proc/pressure}"
MEM_PSI60_MAX="${HOSTQ_MEM_PSI60_MAX:-2}"
MEM_RAMP="${HOSTQ_MEM_RAMP:-120}"
LONE_AFTER="${HOSTQ_LONE_AFTER:-300}"
OOM_COOLDOWN="${HOSTQ_OOM_COOLDOWN:-600}"
MEMINFO="${HOSTQ_MEMINFO:-/proc/meminfo}"
# Slots and reserve scale with installed RAM unless set: one slot per 5 GiB (2 .. nproc/2) and a reserve of
# MemTotal/10 (at least 2G). 16 GB -> 3 slots, 2G; 64 GB -> 6 slots (12 CPUs), ~6G. Memory admission, the governor,
# earlyoom and MGLRU are what stop a thrash; slots only pace the work, so they may grow with the box.
_mem_total_kib="$(awk '$1 == "MemTotal:" {print $2; exit}' "$MEMINFO" 2>/dev/null)"
[[ "$_mem_total_kib" =~ ^[0-9]+$ ]] || _mem_total_kib=0
_slots_max=$(($(nproc 2>/dev/null || echo 4) / 2))
[ "$_slots_max" -ge 2 ] || _slots_max=2
_slots_auto=$(((_mem_total_kib + 2621440) / 5242880))  # rounded: a "16 GB" box reports ~14.8 GiB
[ "$_slots_auto" -ge 2 ] || _slots_auto=2
[ "$_slots_auto" -le "$_slots_max" ] || _slots_auto=$_slots_max
_reserve_auto=$((_mem_total_kib / 10 / 1024))
[ "$_reserve_auto" -ge 2048 ] || _reserve_auto=2048
SLOTS="${HOSTQ_SLOTS:-$_slots_auto}"
MEM_RESERVE="${HOSTQ_MEM_RESERVE:-${_reserve_auto}M}"
unset _mem_total_kib _slots_max _slots_auto _reserve_auto
JOURNALCTL="${HOSTQ_JOURNALCTL-journalctl}"
GOV_FULL_MAX="${HOSTQ_GOV_FULL_MAX:-10}"
GOV_SOME_MAX="${HOSTQ_GOV_SOME_MAX:-40}"
GOV_MIN_AVAIL="${HOSTQ_GOV_MIN_AVAIL:-}" # default: 3/4 of the reserve (1.5G at 16 GB), above earlyoom's 1G
GOV_GLOBAL_GATE="${HOSTQ_GOV_GLOBAL_GATE:-}" # default: 2x the reserve (4G at 16 GB); 12-24's livelock began at 2.66G
GOV_PROTECT_PSI="${HOSTQ_GOV_PROTECT_PSI-/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/claude.slice/memory.pressure}"
GOV_SUSTAIN="${HOSTQ_GOV_SUSTAIN:-2}"
GOV_INTERVAL="${HOSTQ_GOV_INTERVAL:-5}"
GOV_GRACE="${HOSTQ_GOV_GRACE:-10}"
GOV_SETTLE="${HOSTQ_GOV_SETTLE:-30}"
GOV_COOLDOWN="${HOSTQ_GOV_COOLDOWN:-180}"
GOV_MAX_PREEMPT="${HOSTQ_GOV_MAX_PREEMPT:-2}"
readonly TOO_BIG_ALONE_RC=90 # preempted again while running alone (or exclusive): callers STOP, never rerun
PREEMPTED="$STATE_DIR/preempted"
GOV_LOG="$STATE_DIR/govern.log"
INDEX_LOG="$STATE_DIR/index.log"
CLEANUP_LOCK="$STATE_DIR/cleanup.lock"
CLEANUP_STAMP="$STATE_DIR/cleanup-stamp"
CLEANUP_LOG="$STATE_DIR/cleanup.log"
CLEANUP_STEP_TIMEOUT="${HOSTQ_CLEANUP_STEP_TIMEOUT:-300}"
CLEANUP_TOTAL_TIMEOUT="${HOSTQ_CLEANUP_TOTAL_TIMEOUT:-900}"
CLEANUP_STEPS_DIR="$(dirname "$SELF")/hostq-cleanup.d"
[ "${HOSTQ_NO_UNIT:-}" != 1 ] || CLEANUP_STEPS_DIR="${HOSTQ_CLEANUP_STEPS_DIR:-$CLEANUP_STEPS_DIR}"
LAUNCH_GRACE=30
EVENTS_MAX_BYTES=5242880
PEAKS_MAX_BYTES=1048576
# Sampler knobs: a bad HOSTQ_SAMPLE_SEC (not a positive number) falls back to 5
SAMPLE_SEC="${HOSTQ_SAMPLE_SEC:-5}"
if [[ ! "$SAMPLE_SEC" =~ ^[0-9]+(\.[0-9]+)?$ ]] || [[ "$SAMPLE_SEC" =~ ^0+(\.0+)?$ ]]; then SAMPLE_SEC=5; fi
DOCKER_SLICE="${HOSTQ_DOCKER_SLICE:-/sys/fs/cgroup/docker.slice/docker-work.slice/memory.current}"
# Over-need threshold in percent: an integer 1-1000, anything else falls back to 80
OVER_NEED_PCT="${HOSTQ_OVER_NEED_PCT:-80}"
if [[ ! "$OVER_NEED_PCT" =~ ^[0-9]+$ ]] || [ $((10#$OVER_NEED_PCT)) -lt 1 ] || [ $((10#$OVER_NEED_PCT)) -gt 1000 ]; then OVER_NEED_PCT=80; fi
OVER_NEED_PCT=$((10#$OVER_NEED_PCT))
SAMPLE_BASE_KIB="" # set only by sample_begin, read only by sample_once
SAMPLE_NOTED=""    # sources already noted as unreadable in this attempt
SAMPLER_PID=""     # the worker's own handle on the current attempt's sampler
SLEEP_PID=""       # the sampler's current interruptible sleep
SLICE_KIB=""
MEMAVAIL_KIB=""

die() {
  echo "hostq.sh: $1" >&2
  exit "${2:-2}"
}

is_uint() { [[ "${1:-}" =~ ^[0-9]+$ ]]; }

size_kib() { # <n>K|M|G|T (case-insensitive) or 0 -> KiB; non-zero exit on anything else
  [[ "${1:-}" =~ ^([0-9]+)([KkMmGgTt]?)$ ]] || return 1
  case "${BASH_REMATCH[2]}" in
    K | k) echo "${BASH_REMATCH[1]}" ;;
    M | m) echo $((10#${BASH_REMATCH[1]} * 1024)) ;;
    G | g) echo $((10#${BASH_REMATCH[1]} * 1048576)) ;;
    T | t) echo $((10#${BASH_REMATCH[1]} * 1073741824)) ;;
    *) [ "$((10#${BASH_REMATCH[1]}))" = 0 ] || return 1; echo 0 ;;
  esac
}

usage() {
  sed -n '2,/^set /{/^set /!p}' "$SELF" | sed 's/^# \{0,1\}//'
}

now() { printf '%(%s)T' -1; }

iso_utc() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }

# Local wall time WITH its numeric offset, so a printed time is never ambiguous.
local_time() { date -d "@$1" '+%Y-%m-%d %H:%M:%S %z'; }

human_dur() {
  local s=$1
  if [ "$s" -ge 3600 ]; then
    printf '%dh%02dm' $((s / 3600)) $((s % 3600 / 60))
  elif [ "$s" -ge 60 ]; then
    printf '%dm%02ds' $((s / 60)) $((s % 60))
  else
    printf '%ds' "$s"
  fi
}

init_state() {
  umask 077
  mkdir -p "$JOBS" "$ACTIVE" 2>/dev/null || die "cannot create state dir $STATE_DIR" 70
  [ -w "$STATE_DIR" ] || die "state dir $STATE_DIR is not writable" 70
  : >>"$LOCK" 2>/dev/null || die "cannot create lock file $LOCK" 70
}

# ---- job files: one small file per key under $JOBS/<id>/ -------------------------------------
jset() { # id key value  (atomic replace)
  printf '%s\n' "$3" >"$JOBS/$1/.$2.tmp" && mv -f "$JOBS/$1/.$2.tmp" "$JOBS/$1/$2"
}

jtrace() { # id key: test-only record of every job file read (HOSTQ_TRACE_OPENS, honoured only with HOSTQ_NO_UNIT=1)
  [ "${HOSTQ_NO_UNIT:-0}" = 1 ] && printf '%s %s\n' "$1" "$2" >>"$HOSTQ_TRACE_OPENS"
  return 0
}

jget() { # id key -> value or empty
  local f="$JOBS/$1/$2"
  [ -z "${HOSTQ_TRACE_OPENS:-}" ] || jtrace "$1" "$2"
  [ -r "$f" ] && printf '%s' "$(<"$f")"
  return 0
}

jread() { # var id key: first line of a single-line job file into var, no fork (empty when missing)
  local -n _jr_out=$1
  local _jr_f="$JOBS/$2/$3"
  _jr_out=""
  [ -z "${HOSTQ_TRACE_OPENS:-}" ] || jtrace "$2" "$3"
  if [ -r "$_jr_f" ]; then IFS= read -r _jr_out <"$_jr_f" || true; fi
  return 0
}

jreadall() { # var id key: the WHOLE job file into var (a multi-line value too), no fork (empty when missing)
  local -n _ja_out=$1
  local _ja_f="$JOBS/$2/$3"
  _ja_out=""
  [ -z "${HOSTQ_TRACE_OPENS:-}" ] || jtrace "$2" "$3"
  if [ -r "$_ja_f" ]; then IFS= read -r -d '' _ja_out <"$_ja_f" || true; fi
  _ja_out=${_ja_out%$'\n'}
  return 0
}

jexists() { # id key: does the job file exist
  [ -z "${HOSTQ_TRACE_OPENS:-}" ] || jtrace "$1" "$2"
  [ -e "$JOBS/$1/$2" ]
}

jnum() { # id key -> the integer value, or the JSON literal null
  local v
  jread v "$1" "$2"
  if [[ "$v" =~ ^-?[0-9]+$ ]]; then printf '%s' "$v"; else printf 'null'; fi
}

list_jobs() { # every job id in id order (glob order under LC_COLLATE=C), no forks
  local d
  for d in "$JOBS"/*/; do
    [ -d "$d" ] || continue
    d=${d%/}
    printf '%s\n' "${d##*/}"
  done
}

# The ids a reader should examine: the index members when the index is trusted, else every job dir (the caller then
# repairs the index). -> _SCAN (id order), _SCAN_FULL=0|1. Fails closed: anything untrusted or missing is a full scan.
_SCAN=()
_SCAN_FULL=1
scan_ids() {
  local f
  _SCAN=()
  if index_trusted; then
    _SCAN_FULL=0
    for f in "$ACTIVE"/*; do
      [ -e "$f" ] || continue
      _SCAN+=("${f##*/}")
    done
  else
    _SCAN_FULL=1
    mapfile -t _SCAN < <(list_jobs)
  fi
}

# ---- active index: $ACTIVE/<id> = "may be waiting or running"; the state is always re-read from jobs/<id>/state ----
index_member() { [ -e "$ACTIVE/$1" ]; }
index_add() { : >"$ACTIVE/$1"; }
index_drop() { rm -f -- "${ACTIVE:?}/$1"; }

index_members() { # member ids in id order, one per line
  local f
  for f in "$ACTIVE"/*; do
    [ -e "$f" ] || continue
    printf '%s\n' "${f##*/}"
  done
}

index_write_file() { # name value (atomic replace of $ACTIVE/<name>)
  printf '%s\n' "$2" >"$ACTIVE/.$1.tmp" && mv -f "$ACTIVE/.$1.tmp" "$ACTIVE/$1" && return 0
  index_log "write failed: $1"
  return 1
}

index_watermark_raise() { # id (lock held): watermark = max(current, id), never lowered
  local cur=""
  [ -r "$ACTIVE/.watermark" ] && IFS= read -r cur <"$ACTIVE/.watermark"
  if [[ "$1" > "$cur" ]]; then index_write_file .watermark "$1"; fi
}

# Trusted iff .ready is 1 and no job dir above the watermark has a state without being a member (a dir with no state
# yet is still being created). Only the tail above the watermark is examined.
index_trusted() {
  local ready="" wm="" i id
  local -a dirs
  [ -r "$ACTIVE/.ready" ] && IFS= read -r ready <"$ACTIVE/.ready"
  [ "$ready" = 1 ] || return 1
  [ -r "$ACTIVE/.watermark" ] && IFS= read -r wm <"$ACTIVE/.watermark"
  dirs=("$JOBS"/*/)
  for ((i = ${#dirs[@]} - 1; i >= 0; i--)); do
    [ -d "${dirs[i]}" ] || continue
    id=${dirs[i]%/}
    id=${id##*/}
    [[ "$id" > "$wm" ]] || break
    index_member "$id" && continue
    ! jexists "$id" state || return 1
  done
  return 0
}

# One pass over every job dir: membership = state waiting/running. dry only counts the changes (early-exit snapshot);
# apply writes them, raises the watermark to the highest id that had a state and writes .ready.
index_pass() { # dry|apply -> _IDX_ADDED _IDX_DROPPED _IDX_MEMBERS _IDX_CHANGES
  local mode=$1 d f id st maxid="" wm="" ready="" had=0
  local -A seen=()
  _IDX_ADDED=0 _IDX_DROPPED=0 _IDX_MEMBERS=0 _IDX_CHANGES=0
  [ -r "$ACTIVE/.watermark" ] && IFS= read -r wm <"$ACTIVE/.watermark"
  [ -r "$ACTIVE/.ready" ] && IFS= read -r ready <"$ACTIVE/.ready"
  for f in "$ACTIVE"/*; do [ -e "$f" ] && had=$((had + 1)); done
  for d in "$JOBS"/*/; do
    [ -d "$d" ] || continue
    id=${d%/}
    id=${id##*/}
    seen[$id]=1
    jread st "$id" state
    case "$st" in
      waiting | running)
        maxid=$id
        if ! index_member "$id"; then
          _IDX_ADDED=$((_IDX_ADDED + 1))
          [ "$mode" = apply ] && index_add "$id"
        fi ;;
      *)
        [ -z "$st" ] || maxid=$id
        if index_member "$id"; then
          _IDX_DROPPED=$((_IDX_DROPPED + 1))
          [ "$mode" = apply ] && index_drop "$id"
        fi ;;
    esac
  done
  for f in "$ACTIVE"/*; do # members whose dir is gone
    [ -e "$f" ] || continue
    id=${f##*/}
    [ -z "${seen[$id]:-}" ] || continue
    _IDX_DROPPED=$((_IDX_DROPPED + 1))
    [ "$mode" = apply ] && index_drop "$id"
  done
  _IDX_MEMBERS=$((had + _IDX_ADDED - _IDX_DROPPED))
  _IDX_CHANGES=$((_IDX_ADDED + _IDX_DROPPED))
  if [[ "$maxid" > "$wm" ]]; then
    _IDX_CHANGES=$((_IDX_CHANGES + 1))
    [ "$mode" != apply ] || index_write_file .watermark "$maxid"
  fi
  if [ "$ready" != 1 ]; then
    _IDX_CHANGES=$((_IDX_CHANGES + 1))
    [ "$mode" != apply ] || index_write_file .ready 1
  fi
  return 0
}

index_log() { # message -> one timestamped line in index.log (rotated at 1 MB); govern.log stays the governor's heartbeat
  local t
  t="$(now)"
  if [ -f "$INDEX_LOG" ] && [ "$(stat -c %s "$INDEX_LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv -f "$INDEX_LOG" "$INDEX_LOG.1"
  fi
  printf '%s epoch=%s %s\n' "$(iso_utc "$t")" "$t" "$1" >>"$INDEX_LOG"
}

index_log_to() { # caller-tag message: the governor writes govern.log, every other caller index.log
  if [ "$1" = govern ]; then gov_log "$2"; else index_log "$2"; fi
}

index_ms() { printf '%s' $((${EPOCHREALTIME/[.,]/} / 1000)); }

# Caller holds the queue lock on fd 9: this takes and releases no lock (a `flock -u 9` here would drop the caller's).
index_reconcile_locked() { # caller-tag
  local tag=${1:-index} t0 trusted=0
  t0="$(index_ms)"
  ! index_trusted || trusted=1
  index_pass apply
  index_log_to "$tag" "reconcile: added=$_IDX_ADDED dropped=$_IDX_DROPPED members=$_IDX_MEMBERS trusted_before=$trusted duration_ms=$(($(index_ms) - t0))"
}

# For callers that hold no lock. An unlocked snapshot exits early when nothing would change; otherwise the pass
# runs under a bounded flock (the locked pass re-reads every state, so a stale snapshot cannot cause a wrong write).
# 1 on a lock timeout (callers ignore it; the index just stays untrusted until the next call).
# Must be called with the queue lock NOT held (it opens its own fd on $LOCK, so a caller that holds fd 9 locked would
# wait out the timeout); a lock holder calls index_reconcile_locked instead.
index_reconcile() { # caller-tag
  local tag=${1:-index} wait rc
  if [ "$tag" = govern ]; then wait="${HOSTQ_GC_LOCK_WAIT:-10}"; else wait="${HOSTQ_INDEX_LOCK_WAIT:-2}"; fi
  if ! is_uint "$wait"; then
    if [ "$tag" = govern ]; then wait=10; else wait=2; fi
  fi
  index_pass dry
  if [ "$_IDX_CHANGES" = 0 ]; then # nothing to change: no lock; only the governor logs it (once a minute, its heartbeat order)
    [ "$tag" != govern ] || index_log_to "$tag" "reconcile: added=0 dropped=0 members=$_IDX_MEMBERS trusted_before=1 duration_ms=0"
    return 0
  fi
  ( flock -w "$wait" 9 || exit 3; index_reconcile_locked "$tag" ) 9>>"$LOCK"
  rc=$?
  if [ "$rc" = 3 ]; then
    index_log_to "$tag" "reconcile: lock timeout waited=${wait}s"
    return 1
  fi
  if [ "$rc" != 0 ]; then
    index_log_to "$tag" "reconcile: failed rc=$rc"
    return 1
  fi
  return 0
}

# state transition + membership: waiting/running join before the state is written (an unlocked reader never sees a
# stateful non-member above the watermark); terminal states leave after it.
set_state() { # id state
  case "$2" in
    waiting | running) index_add "$1"; jset "$1" state "$2" ;;
    *) jset "$1" state "$2"; index_drop "$1" ;;
  esac
}

# Caller holds the queue lock. Re-reads the state under it so a job that finished or was cancelled meanwhile is never
# overwritten with lost; a terminal, empty or missing member is just dropped from the index.
lose_if_dead() { # id
  local id=$1 st
  jread st "$id" state
  case "$st" in
    waiting | running) job_alive "$id" || mark_lost "$id" ;;
    *) index_drop "$id" ;;
  esac
}

pid_start() { # field 22 of /proc/<pid>/stat: guards against pid reuse
  local stat
  local -a fields
  stat="$(cat "/proc/$1/stat" 2>/dev/null)" || return 1
  stat="${stat##*) }"
  read -ra fields <<<"$stat"
  printf '%s' "${fields[19]}"
}

job_alive() { # a waiting/running job is alive while its worker pid (and start time) matches
  local id=$1 pid start cur enq
  pid="$(jget "$id" pid)"
  if [ -z "$pid" ]; then
    enq="$(jget "$id" enq)"
    is_uint "$enq" || return 1
    [ $(($(now) - enq)) -le "$LAUNCH_GRACE" ]
    return
  fi
  start="$(jget "$id" pidstart)"
  cur="$(pid_start "$pid")" || return 1
  [ -z "$start" ] || [ "$cur" = "$start" ]
}

# ---- events ----------------------------------------------------------------------------------
json_str() {
  local s=${1//\\/\\\\}
  s=${s//\"/\\\"}
  s="$(printf '%s' "$s" | tr -d '\000-\037')"
  printf '"%s"' "$s"
}

json_field() { # key value [str] -> `"key":value`: a bare number when value looks numeric, else a string; `str` forces a string
  local key=$1 val=$2
  if [ "${3:-}" != str ] && [[ "$val" =~ ^-?[0-9]+(\.[0-9]+)?$ ]]; then
    printf '%s:%s' "$(json_str "$key")" "$val"
  else
    printf '%s:%s' "$(json_str "$key")" "$(json_str "$val")"
  fi
}

psi_avg10() { # resource -> the `some` avg10 value, 0 when PSI is unavailable
  local line
  line="$(sed -n 's/^some .*avg10=\([0-9.]*\).*/\1/p' "$PSI_DIR/$1" 2>/dev/null | head -n 1)"
  printf '%s' "${line:-0}"
}

psi_avg60() { # resource -> the `some` avg60 value, 0 when PSI is unavailable
  local line
  line="$(sed -n 's/^some .*avg60=\([0-9.]*\).*/\1/p' "$PSI_DIR/$1" 2>/dev/null | head -n 1)"
  printf '%s' "${line:-0}"
}

psi_full_avg10() { # resource -> the `full` avg10 value (every runnable task stalled), 0 when unavailable
  local line
  line="$(sed -n 's/^full .*avg10=\([0-9.]*\).*/\1/p' "$PSI_DIR/$1" 2>/dev/null | head -n 1)"
  printf '%s' "${line:-0}"
}

mem_avail_kib() { # MemAvailable in KiB, empty when unreadable
  awk '$1 == "MemAvailable:" {print $2; exit}' "$MEMINFO" 2>/dev/null
}

last_oom_kill() { # -> "<epoch.usec> <host> <message>" of the newest host-wide OOM kill in the cooldown, empty if none
  [ -n "$JOURNALCTL" ] || return 0
  # Host-wide kills only (kernel global OOM, earlyoom). A "Memory cgroup out of memory" kill is a cap doing its job
  # (capped.sh, a test's own MemoryMax) and says nothing about host headroom; it held a job for 577 s on 2026-12-24.
  # earlyoom's startup banner ("sending SIGTERM when mem avail <= ...") is not a kill: match "... to process" only.
  timeout 5 "$JOURNALCTL" -q --since="-${OOM_COOLDOWN}s" -n 20 -o short-unix \
    -g '^Out of memory: Killed process|^sending SIG(TERM|KILL) to process' \
    _TRANSPORT=kernel + _SYSTEMD_UNIT=earlyoom.service 2>/dev/null |
    grep -E ': (Out of memory: Killed process|sending SIG(TERM|KILL) to process)' | tail -n 1
}

load1() { awk '{print $1}' /proc/loadavg 2>/dev/null || echo 0; }

event() { # name id [key=value ...]  -> one JSONL line, flock-safe append
  local name=$1 id=$2 epoch kv key val fields
  shift 2
  epoch="$(now)"
  fields="\"ts\":\"$(iso_utc "$epoch")\",\"epoch\":$epoch,\"event\":$(json_str "$name"),\"id\":$(json_str "$id")"
  fields+=",\"load1\":$(load1),\"cpu_psi\":$(psi_avg10 cpu),\"mem_psi\":$(psi_avg10 memory)"
  for kv in "$@"; do
    key="${kv%%=*}"
    val="${kv#*=}"
    fields+=",$(json_field "$key" "$val")"
  done
  if [ -f "$EVENTS" ] && [ "$(stat -c %s "$EVENTS" 2>/dev/null || echo 0)" -gt "$EVENTS_MAX_BYTES" ]; then
    mv -f "$EVENTS" "$EVENTS.1"
  fi
  printf '{%s}\n' "$fields" >>"$EVENTS"
}

ancestry() { # pid -> "pid:comm <- pid:comm ..." up to 8 levels, for attribution in events
  local pid=$1 out="" n=0 comm stat
  while [ -n "$pid" ] && [ "$pid" -gt 1 ] && [ "$n" -lt 8 ]; do
    comm="$(tr -d '\n' <"/proc/$pid/comm" 2>/dev/null)" || break
    out+="${out:+ <- }$pid:$comm"
    stat="$(cat "/proc/$pid/stat" 2>/dev/null)" || break
    stat="${stat##*) }"
    pid="$(awk '{print $2}' <<<"$stat")"
    n=$((n + 1))
  done
  printf '%s' "$out"
}

# Docker work outlives a job's process tree: stop the compose stack of the worktree the job ran in.
# Detached and time-boxed because callers may hold the queue lock.
stop_stacks() { # id reason [ids-file: record the stopped containers so a rerun can start them again]
  local id=$1 reason=$2 cwd helper
  local -a record=()
  [ "${HOSTQ_NO_STACK_STOP:-0}" = 1 ] && return 0
  # A cancel that was asked to leave the stack up (HOSTQ_NO_STACK_STOP=1 on the cancel) recorded that on the job, so
  # the worker's own finish_job (its environment never saw the variable) honours it too.
  ! jexists "$id" nostack || return 0
  cwd="$(jget "$id" cwd)"
  helper="$(dirname "$SELF")/lib/host_stacks.py"
  # test seam, only in test mode: a stray export in a live shell must never skip the real container stop
  if [ "${HOSTQ_NO_UNIT:-0}" = 1 ] && [ -n "${HOSTQ_STACKS_HELPER:-}" ]; then helper=$HOSTQ_STACKS_HELPER; fi
  { [ -n "$cwd" ] && [ -r "$helper" ]; } || return 0
  [ -z "${3:-}" ] || record=(--ids-file "$3")
  setsid timeout 150 python3 "$helper" stop "$cwd" --reason "$reason:$id" "${record[@]}" >/dev/null 2>&1 </dev/null 8>&- 9>&- &
}

start_stacks() { # id: start the containers a preempt stopped, before the job reruns (synchronous)
  local id=$1 file="$JOBS/$1/stopped-ids"
  [ -s "$file" ] || return 0
  timeout 150 python3 "$(dirname "$SELF")/lib/host_stacks.py" start "$file" --reason "requeue:$id" >/dev/null 2>&1 </dev/null ||
    echo "hostq: note: restarting the stopped containers failed (see reap.log); the rerun may need its stack up" >&2
  rm -f "$file"
}

# ---- admission (call with the lock held) -----------------------------------------------------
mark_lost() {
  local id=$1
  set_state "$id" lost
  jset "$id" end "$(now)"
  jexists "$id" rc || jset "$id" rc 70
  event lost "$id" "label=$(jget "$id" label)" "was=worker-gone"
  stop_stacks "$id" lost
}

REASON=""
# Stable name of the hold: fifo, exclusive, run-alone, slots, psi-cpu, psi-mem, mem-unreadable, declared, cooldown,
# oom; "" = admitted.
REASON_KEY=""
BEHIND=""
POSITION=0

# Lone head: a weighted head with no weighted job running skips its declared --mem-need once it has waited
# LONE_AFTER seconds, as long as MemAvailable still covers the reserve plus the ramping/light needs. Sets
# LONE_ADMIT so try_admit logs the bypass only when the job is actually admitted.
LONE_ADMIT=""
lone_head_fits() { # id light running_heavy avail reserve ramping -> 0 = may skip the declared need
  local id=$1 light=$2 heavy=$3 avail=$4 reserve=$5 ramping=$6 enq
  is_uint "$LONE_AFTER" && [ "$LONE_AFTER" -gt 0 ] || return 1
  [ "$light" = 0 ] && [ "$heavy" = 0 ] || return 1
  [ $((avail - reserve - ramping)) -ge 0 ] || return 1
  jread enq "$id" enq
  is_uint "$enq" && [ $(($(now) - enq)) -ge "$LONE_AFTER" ] || return 1
  LONE_ADMIT=1
  return 0
}

try_admit() { # id -> 0 admitted (state set to running), 1 not admitted (REASON/REASON_KEY/BEHIND/POSITION set)
  local id=$1 jid st running_w=0 running_n=0 running_heavy=0 waiting_ahead=0 label weight light=0 excl=0 excl_running=""
  local flagged=0 alone_running=""
  LONE_ADMIT=""
  REASON=""
  REASON_KEY=""
  BEHIND=""
  POSITION=1
  weight="$(jget "$id" weight)"
  [ "$weight" != 0 ] || light=1
  [ "$(jget "$id" exclusive)" != 1 ] || excl=1
  ! jexists "$id" run-alone || flagged=1
  local jweight jexcl jstart
  scan_ids # index members; an untrusted index is the full listing and is repaired right after the walk
  for jid in "${_SCAN[@]}"; do
    jread st "$jid" state
    case "$st" in
      waiting | running) ;;
      *) continue ;;
    esac
    if [ "$jid" != "$id" ] && ! job_alive "$jid"; then
      mark_lost "$jid"
      continue
    fi
    jread label "$jid" label
    jread jweight "$jid" weight
    jread jexcl "$jid" exclusive
    if [ "$st" = running ]; then
      jread jstart "$jid" start
      running_w=$((running_w + jweight))
      running_n=$((running_n + 1))
      [ "$jexcl" != 1 ] || excl_running="$label"
      [ "$jweight" = 0 ] || running_heavy=$((running_heavy + 1))
      ! jexists "$jid" run-alone || alone_running="$label"
      BEHIND+="${BEHIND:+, }$label (running $(human_dur $(($(now) - jstart))))"
    elif [ "$jid" != "$id" ] && [[ "$jid" < "$id" ]]; then
      # FIFO within a class: light (weight 0) and weighted jobs never wait behind each other's queue, except that an
      # older exclusive job holds back light jobs too (otherwise a stream of light jobs could starve it).
      if [ "$light" = 1 ]; then
        [ "$jweight" = 0 ] || [ "$jexcl" = 1 ] || continue
      else
        [ "$jweight" != 0 ] || continue
      fi
      waiting_ahead=$((waiting_ahead + 1))
      BEHIND+="${BEHIND:+, }$label (waiting)"
    fi
  done
  # The caller holds the queue lock on fd 9: the inline variant never takes or drops it.
  [ "$_SCAN_FULL" = 0 ] || index_reconcile_locked index
  POSITION=$((waiting_ahead + 1))
  if [ "$waiting_ahead" -gt 0 ]; then
    REASON_KEY=fifo
    REASON="$waiting_ahead job(s) queued ahead"
    return 1
  fi
  if [ -n "$excl_running" ]; then
    REASON_KEY=exclusive
    REASON="held: exclusive job running ($excl_running)"
    return 1
  fi
  if [ "$excl" = 1 ] && [ "$running_n" -gt 0 ]; then
    REASON_KEY=exclusive
    REASON="exclusive: waits for $running_n running job(s), light ones included, to finish"
    return 1
  fi
  if [ "$flagged" = 1 ] && [ "$running_w" -gt 0 ]; then
    REASON_KEY=run-alone
    REASON="run-alone: waiting for $running_heavy running job(s) to drain (preempted once, now runs alone)"
    return 1
  fi
  if [ "$light" = 0 ] && [ "$flagged" = 0 ] && [ -n "$alone_running" ]; then
    REASON_KEY=run-alone
    REASON="held: run-alone job '$alone_running' is running alone"
    return 1
  fi
  if [ "$light" = 0 ] && [ "$running_w" -gt 0 ] && [ $((running_w + weight)) -gt "$SLOTS" ]; then
    REASON_KEY=slots
    REASON="slots full (running weight $running_w of $SLOTS, this job needs $weight)"
    return 1
  fi
  local cpu mem
  cpu="$(psi_avg10 cpu)"
  mem="$(psi_avg10 memory)"
  if awk -v a="$cpu" -v m="$CPU_PSI_MAX" 'BEGIN{exit !(a>m)}'; then
    REASON_KEY=psi-cpu
    REASON="held: host cpu pressure avg10 ${cpu}% > ${CPU_PSI_MAX}%"
    return 1
  fi
  if awk -v a="$mem" -v m="$MEM_PSI_MAX" 'BEGIN{exit !(a>m)}'; then
    REASON_KEY=psi-mem
    REASON="held: host memory pressure avg10 ${mem}% > ${MEM_PSI_MAX}%"
    return 1
  fi
  local mem60 avail reserve need ramping=0 jst jneed kill
  mem60="$(psi_avg60 memory)"
  if awk -v a="$mem60" -v m="$MEM_PSI60_MAX" 'BEGIN{exit !(a>m)}'; then
    REASON_KEY=psi-mem
    REASON="held: host memory pressure avg60 ${mem60}% > ${MEM_PSI60_MAX}%"
    return 1
  fi
  avail="$(mem_avail_kib)"
  if ! is_uint "$avail"; then
    REASON_KEY="mem-unreadable"
    REASON="held: cannot read MemAvailable from $MEMINFO"
    return 1
  fi
  reserve="$(size_kib "$MEM_RESERVE")" || reserve=2097152
  need="$(jget "$id" memneed)"
  is_uint "$need" || need=0
  scan_ids
  for jid in "${_SCAN[@]}"; do
    [ "$flagged" = 0 ] || break # a run-alone job skips the declared-need check
    jread st "$jid" state
    [ "$st" = running ] || continue
    jread jst "$jid" start
    jread jneed "$jid" memneed
    is_uint "$jst" && is_uint "$jneed" || continue
    # A light job holds no slot, so its need stays reserved for its whole run (no slot cap bounds how many run);
    # a weighted job's need counts only while it ramps up.
    jread jweight "$jid" weight
    [ "$jweight" = 0 ] || [ $(($(now) - jst)) -lt "$MEM_RAMP" ] || continue
    ramping=$((ramping + jneed))
  done
  if [ "$flagged" = 0 ] && [ $((avail - reserve - ramping)) -lt "$need" ] &&
    ! lone_head_fits "$id" "$light" "$running_heavy" "$avail" "$reserve" "$ramping"; then
    REASON_KEY=declared
    REASON="held: MemAvailable $((avail / 1024))M - reserve $((reserve / 1024))M"
    [ "$ramping" -eq 0 ] || REASON+=" - just-started/light jobs $((ramping / 1024))M"
    REASON+=" < need $((need / 1024))M"
    return 1
  fi
  local pre
  pre="$(cat "$PREEMPTED" 2>/dev/null)"
  if is_uint "$pre" && [ $(($(now) - pre)) -lt "$GOV_COOLDOWN" ]; then
    REASON_KEY=cooldown
    REASON="held: the governor preempted a job at $(local_time "$pre") (cooldown ${GOV_COOLDOWN}s)"
    return 1
  fi
  kill="$(last_oom_kill)"
  if [ -n "$kill" ]; then
    REASON_KEY=oom
    REASON="held: OOM kill at $(local_time "${kill%%.*}") (cooldown ${OOM_COOLDOWN}s): $(printf '%s' "${kill#* }" | cut -c1-120)"
    return 1
  fi
  [ -z "$LONE_ADMIT" ] || event lone-admit "$id" "mem_need_kib=$need" "mem_avail_kib=$avail" "reserve_kib=$reserve" \
    "ramping_kib=$ramping" "lone_after=$LONE_AFTER"
  return 0
}

# ---- sampler: container growth and the host's low point while a job attempt runs --------------
slice_read() { # -> SLICE_KIB (empty unless readable); 0 ok, 1 file missing (silent), 2 unreadable or not a number
  local raw=""
  SLICE_KIB=""
  [ -e "$DOCKER_SLICE" ] || return 1
  { IFS= read -r raw <"$DOCKER_SLICE"; } 2>/dev/null || true
  [[ "$raw" =~ ^[0-9]+$ ]] || return 2
  SLICE_KIB=$((10#$raw / 1024))
}

meminfo_read() { # -> MEMAVAIL_KIB (empty unless the MemAvailable line is complete); no fork
  local line
  MEMAVAIL_KIB=""
  {
    while IFS= read -r line || [ -n "$line" ]; do
      if [[ "$line" == MemAvailable:* ]]; then
        [[ "$line" =~ ^MemAvailable:[[:space:]]+([0-9]+)[[:space:]]+kB$ ]] && MEMAVAIL_KIB=$((10#${BASH_REMATCH[1]}))
        break
      fi
    done <"$MEMINFO"
  } 2>/dev/null
  [ -n "$MEMAVAIL_KIB" ]
}

sample_note() { # what: one line the first time a source is unreadable in this attempt
  [[ "$SAMPLE_NOTED" != *"[$1]"* ]] || return 0
  SAMPLE_NOTED+="[$1]"
  echo "hostq: note: sampler: $1 unreadable"
}

# One sample, merged through the job files (the only place that holds the merge rule): ctr_kib = max growth of the
# docker slice over this attempt's baseline, min_avail_kib = lowest valid MemAvailable. Called by the worker (first and
# final sample of an attempt) and by the sampler (the ticks between); never concurrently, the worker reaps the
# sampler before its final sample.
sample_once() { # id
  local id=$1 cur stored rc
  slice_read
  rc=$?
  if [ "$rc" -eq 0 ]; then
    if [ -n "$SAMPLE_BASE_KIB" ]; then
      cur=$((SLICE_KIB - SAMPLE_BASE_KIB))
      [ "$cur" -ge 0 ] || cur=0
      jread stored "$id" ctr_kib
      if ! is_uint "$stored" || [ "$cur" -gt "$stored" ]; then jset "$id" ctr_kib "$cur"; fi
    fi
  elif [ "$rc" -eq 2 ]; then
    sample_note "docker slice"
  fi
  if meminfo_read; then
    jread stored "$id" min_avail_kib
    if ! is_uint "$stored" || [ "$MEMAVAIL_KIB" -lt "$stored" ]; then jset "$id" min_avail_kib "$MEMAVAIL_KIB"; fi
  else
    sample_note meminfo
  fi
  return 0
}

# Start of one attempt, synchronous, right before the command is forked. Estimate caveat: on a preempt rerun this runs
# after start_stacks, so the restarted stack is already in that attempt's baseline and its ctr_kib can under-report;
# the max over attempts keeps the first attempt's value.
sample_begin() { # id
  SAMPLE_NOTED=""
  SAMPLE_BASE_KIB=""
  if slice_read; then SAMPLE_BASE_KIB=$SLICE_KIB; fi
  sample_once "$1"
}

pid_alive() { # pid: kill -0 succeeds and the state letter (field 3 of /proc/<pid>/stat, after the last ")") is not Z
  local pid=${1:-} stat rest
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  { IFS= read -r stat <"/proc/$pid/stat"; } 2>/dev/null || return 1
  [ -n "$stat" ] || return 1
  rest=${stat##*) }
  [ "${rest%% *}" != Z ]
}

sample_on_term() { # the sampler's TERM handler: end the sleep and exit; deliberately takes no sample
  if [ -n "$SLEEP_PID" ] && pid_alive "$SLEEP_PID"; then kill "$SLEEP_PID" 2>/dev/null; fi
  [ -z "$SLEEP_PID" ] || wait "$SLEEP_PID" 2>/dev/null
  exit 0
}

sample_loop() { # id worker_pid: middle samples only, until the worker is gone or TERM arrives
  local id=$1 worker=$2
  SLEEP_PID=""
  trap sample_on_term TERM
  while pid_alive "$worker"; do
    sample_once "$id"
    sleep "$SAMPLE_SEC" &
    SLEEP_PID=$!
    wait "$SLEEP_PID"
    SLEEP_PID=""
  done
  exit 0
}

stop_sampler() { # id: stop and reap this attempt's sampler (pid only from SAMPLER_PID); the caller takes the final sample
  local i
  if [ -n "$SAMPLER_PID" ]; then
    if pid_alive "$SAMPLER_PID"; then
      kill -TERM "$SAMPLER_PID" 2>/dev/null
      for ((i = 0; i < 100; i++)); do
        pid_alive "$SAMPLER_PID" || break
        sleep 0.02
      done
      if pid_alive "$SAMPLER_PID"; then
        kill -KILL "$SAMPLER_PID" 2>/dev/null
        echo "hostq: note: sampler: no exit on TERM, killed"
      fi
    fi
    wait "$SAMPLER_PID" 2>/dev/null
    SAMPLER_PID=""
  fi
  return 0
}

# ---- worker: runs inside the detached unit ---------------------------------------------------
cmd_worker() {
  local id=${1:-}
  [ -n "$id" ] && [ -d "$JOBS/$id" ] || die "worker: unknown job '$id'" 70
  init_state
  jset "$id" pid "$$"
  jset "$id" pidstart "$(pid_start "$$")"
  local label enq cwd
  label="$(jget "$id" label)"
  enq="$(jget "$id" enq)"
  cwd="$(jget "$id" cwd)"

  local kv
  if [ -r "$JOBS/$id/env" ]; then
    while IFS= read -r -d '' kv; do
      [[ "${kv%%=*}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
      case "${kv%%=*}" in
        _ | SHLVL | PWD | OLDPWD | BASHOPTS | SHELLOPTS | BASH_* | HOSTQ_JOB_ID) continue ;;
      esac
      # shellcheck disable=SC2163  # kv is a whole NAME=value assignment read from the caller's env dump
      export "$kv" 2>/dev/null || true
    done <"$JOBS/$id/env"
    rm -f "$JOBS/$id/env"
  fi

  # Rebuildable caches go to disk, not tmpfs (RAM); after the replay, so a caller's own value wins.
  if [ -r "${SELF%/*}/lib/hostq-cache-dirs.sh" ]; then
    # shellcheck source=lib/hostq-cache-dirs.sh
    . "${SELF%/*}/lib/hostq-cache-dirs.sh"
    hostq_cache_defaults
  else
    echo "hostq: note: ${SELF%/*}/lib/hostq-cache-dirs.sh missing or unreadable; cache defaults skipped" >&2
  fi

  exec 9>"$LOCK"
  admit_wait "$id"

  local -a argv
  mapfile -d '' -t argv <"$JOBS/$id/argv"
  local rc cmdpid
  SAMPLER_PID=""
  while :; do
    echo "hostq: START '$label' (job $id) at $(local_time "$(now)"), waited $(human_dur $(($(now) - enq)))"
    sample_begin "$id"
    # The command runs as its own session (setsid) so the governor can signal its whole process group and spare
    # this worker, which then requeues the job. Background children start with SIGINT/SIGQUIT ignored: restore them.
    (
      cd "$cwd" 2>/dev/null || {
        echo "hostq: cannot cd to $cwd" >&2
        exit 127
      }
      trap - INT QUIT
      # shellcheck disable=SC2030  # deliberately scoped to this subshell, the job's own process
      export HOSTQ_JOB_ID="$id"
      exec setsid "${argv[@]}"
    ) &
    cmdpid=$!
    jset "$id" cmdpid "$cmdpid"
    sample_loop "$id" "$$" </dev/null 8>&- 9>&- &
    SAMPLER_PID=$!
    jset "$id" sampler "$SAMPLER_PID" # test aid only: stop_sampler never reads it
    wait "$cmdpid"
    rc=$?
    stop_sampler "$id"
    sample_once "$id" # the attempt's final sample, the worker's own
    jexists "$id" preempt || break
    if [ "$rc" = 0 ]; then # it finished on its own just as the governor picked it: keep the result
      rm -f "$JOBS/$id/preempt"
      break
    fi
    requeue_preempted "$id"
    case $? in
      0) ;;
      2) # too big alone: the preempt-stopped stack stays stopped, like the give-up
        rc=$TOO_BIG_ALONE_RC
        break
        ;;
      *)
        rc=75
        break
        ;;
    esac
    admit_wait "$id"
    start_stacks "$id"
  done
  finish_job "$id" "$rc"
  exit "$rc"
}

# Is run-alone recovery on? Called only by requeue_preempted, at every preempt, never cached. The state file
# $STATE_DIR/preempt-recovery (one line) wins when readable: `on` is on, anything else (off, garbage) is off, so an
# unrecognised value fails closed to the legacy bounded path. Without the file HOSTQ_PREEMPT_RECOVERY decides
# (unset or `on` = on, anything else = off).
preempt_recovery_on() {
  local v f="$STATE_DIR/preempt-recovery"
  if [ -r "$f" ]; then
    IFS= read -r v <"$f" || true
    [ "$v" = on ]
    return
  fi
  [ "${HOSTQ_PREEMPT_RECOVERY:-on}" = on ]
}

# A preempted job (fd 9 open on $LOCK). Returns 0 = requeued (at its old FIFO position; a weighted non-exclusive job
# gets the persisted run-alone flag on its first preempt), 1 = legacy give-up (the caller ends it with rc 75,
# "resubmit later"), 2 = too big alone (the caller ends it with rc 90: it was preempted again while running alone, or
# it is exclusive; STOP).
requeue_preempted() {
  local id=$1 label n reason weight alone=0 flagged=0
  label="$(jget "$id" label)"
  n="$(jget "$id" preempts)"
  is_uint "$n" || n=0
  jread reason "$id" preempt
  [ -n "$reason" ] || reason=unknown
  rm -f "$JOBS/$id/preempt"
  jread weight "$id" weight
  ! jexists "$id" run-alone || flagged=1
  local why=flagged
  ! jexists "$id" exclusive || why=exclusive
  if preempt_recovery_on; then
    if [ "$flagged" = 1 ] || [ "$why" = exclusive ]; then
      echo "hostq: PREEMPTED '$label' again while running alone under host memory pressure: too big alone," \
        "exit $TOO_BIG_ALONE_RC (STOP; check the host before rerunning; governor reason: $reason)"
      flock -x 9
      event too-big-alone "$id" "label=$label" "preempts=$n" "why=$why" "mem_avail_kib=$(mem_avail_kib)" \
        "reason=$reason" "cap=${HOSTQ_MEM_MAX:-5G}" "rc=$TOO_BIG_ALONE_RC"
      flock -u 9
      return 2
    fi
    [ "$weight" = 0 ] || alone=1
  fi
  if [ "$alone" = 0 ] && [ "$n" -gt "$GOV_MAX_PREEMPT" ]; then
    echo "hostq: PREEMPTED '$label' under memory pressure $n times; giving up with exit 75 (not a test failure): resubmit when the host is quieter"
    return 1
  fi
  flock -x 9
  [ "$alone" = 0 ] || jset "$id" run-alone 1
  ! jexists "$id" run-alone || flagged=1
  set_state "$id" waiting
  event requeue "$id" "label=$label" "preempts=$n" "run_alone=$flagged"
  flock -u 9
  if [ "$alone" = 1 ]; then
    echo "hostq: PREEMPTED '$label' under memory pressure (preempt $n): requeued at its old position; it reruns from the start and will run alone (nothing else weighted runs beside it)"
  else
    echo "hostq: PREEMPTED '$label' under memory pressure (preempt $n of max $GOV_MAX_PREEMPT): requeued at its old position; it reruns from the start"
  fi
}

# Admission loop, fd 9 open on $LOCK: returns once the job is running; exits 75 on a queue timeout and
# with the stored rc when the job was cancelled while queued. Progress lines go to stdout.
admit_wait() {
  local id=$1 label enq maxwait preempts last_key="" announced=0 announce=0 last_announce=0 t
  label="$(jget "$id" label)"
  enq="$(jget "$id" enq)"
  maxwait="$(jget "$id" maxwait)"
  # Max-wait split rule: a job that was preempted (preempts > 0) already ran, so it never times out waiting to rerun
  # (it is bounded by the preempt rules instead); a never-preempted job keeps its max-wait. Not gated on the
  # preempt-recovery switch. The counter cannot change while the job waits, so read it once.
  preempts="$(jget "$id" preempts)"
  if is_uint "$preempts" && [ "$preempts" -gt 0 ]; then maxwait=0; fi
  while :; do
    flock -x 9
    if [ "$(jget "$id" state)" != waiting ]; then # cancelled while queued
      flock -u 9
      exit "$(jget "$id" rc)"
    fi
    if try_admit "$id"; then
      set_state "$id" running
      jset "$id" start "$(now)"
      event start "$id" "label=$label" "weight=$(jget "$id" weight)" "waited=$(($(now) - enq))" "reason_key=$REASON_KEY"
      flock -u 9
      return 0
    fi
    flock -u 9
    t="$(now)"
    if [ "$maxwait" -gt 0 ] && [ $((t - enq)) -ge "$maxwait" ]; then
      echo "hostq: still queued after $(human_dur $((t - enq))) ($REASON; behind: ${BEHIND:-none}). Not a failure, the job never started: resubmit when the host is quieter." >&2
      flock -x 9
      set_state "$id" timeout
      jset "$id" end "$t"
      event timeout "$id" "label=$label" "waited=$((t - enq))" "reason_key=$REASON_KEY" "reason=$REASON"
      jset "$id" rc 75 # after the event: rc is the completion signal followers act on
      flock -u 9
      exit 75
    fi
    # Announce on a hold-KEY change (never a text-only change: MemAvailable and the queue count drift every poll) or every ANNOUNCE s.
    if [ "$announced" = 0 ]; then
      event queued "$id" "label=$label" "position=$POSITION" "reason_key=$REASON_KEY" "reason=$REASON"
      announced=1
      announce=1
    elif [ "$REASON_KEY" != "$last_key" ]; then
      event reason-changed "$id" "label=$label" "position=$POSITION" "from_key=$last_key" "reason_key=$REASON_KEY" "reason=$REASON"
      announce=1
    elif [ $((t - last_announce)) -ge "$ANNOUNCE" ]; then
      announce=1
    else
      announce=0
    fi
    if [ "$announce" = 1 ]; then
      echo "hostq: QUEUED pos $POSITION for '$label' since $(local_time "$enq") (epoch $enq): $REASON; behind: ${BEHIND:-none}"
      last_announce="$t"
    fi
    last_key="$REASON_KEY"
    sleep "$POLL"
  done
}

job_group() { # id -> "<first word of label>/<repo>" (pure parameter expansion, no fork); never empty parts
  local label cwd word base repo
  jread label "$1" label
  jread cwd "$1" cwd
  word=${label%% *}
  [ -n "$word" ] || word=-
  while [[ "$cwd" == */ ]]; do cwd=${cwd%/}; done
  base=$cwd
  [[ "$cwd" != */.claude/worktrees/* ]] || base=${cwd%%/.claude/worktrees/*}
  repo=${base##*/}
  [ -n "$repo" ] || repo=-
  printf '%s/%s' "$word" "$repo"
}

read_unit_peak() { # id -> the unit's memory.peak in KiB, nothing when unknown (inline, setsid, unreadable, non-digit, 0)
  local mode raw="" file cg
  jread mode "$1" mode
  [ "$mode" != inline ] || return 0
  if [ "${HOSTQ_NO_UNIT:-0}" = 1 ] && [ -n "${HOSTQ_PEAK_FILE:-}" ]; then
    file=$HOSTQ_PEAK_FILE
  else
    cg="$(cut -d: -f3- /proc/self/cgroup 2>/dev/null)"
    [[ "$cg" == */"$(unit_name "$1")".service ]] || return 0
    file="/sys/fs/cgroup$cg/memory.peak"
  fi
  { IFS= read -r raw <"$file"; } 2>/dev/null || true
  [[ "$raw" =~ ^[0-9]+$ ]] || return 0
  raw=$((10#$raw / 1024))
  [ "$raw" -gt 0 ] || return 0
  printf '%s' "$raw"
}

peaks_note() { # error text -> one note line in the job output (single line, never fatal)
  local err=${1//$'\n'/ }
  echo "hostq: note: peaks.jsonl: $err"
}

append_peak_row() { # id group label rc dur need end peak total ctr minavail: one history row, best-effort (never changes rc or the lock)
  local id=$1 group=$2 label=$3 rc=$4 dur=$5 need=$6 end=$7 peak=$8 total=$9 ctr=${10} minavail=${11} row err size
  row="{$(json_field epoch "$end"),$(json_field ts "$(iso_utc "$end")" str),$(json_field id "$id" str)"
  row+=",$(json_field group "$group" str),$(json_field label "$label" str),$(json_field rc "$rc"),$(json_field duration "$dur")"
  [ -z "$need" ] || row+=",$(json_field mem_need_kib "$need")"
  row+=",$(json_field peak_kib "$peak")"
  [ -z "$ctr" ] || row+=",$(json_field ctr_kib "$ctr")"
  row+=",$(json_field total_kib "$total")"
  [ -z "$minavail" ] || row+=",$(json_field min_avail_kib "$minavail")"
  row+="}"
  if [ -f "$PEAKS" ]; then
    size="$(stat -c %s "$PEAKS" 2>/dev/null)" || size=0
    if [ "${size:-0}" -gt "$PEAKS_MAX_BYTES" ]; then
      err="$(mv -f "$PEAKS" "$PEAKS.1" 2>&1)" || peaks_note "$err"
    fi
  fi
  err="$({ printf '%s\n' "$row" >>"$PEAKS"; } 2>&1)" || peaks_note "$err"
  return 0
}

kib_human() { # KiB -> "4.9G" (>= 1 GiB, one decimal, floor) or "812M" (whole MiB, floor)
  local kib=$1 tenths
  if [ "$kib" -ge 1048576 ]; then
    tenths=$((kib * 10 / 1048576))
    printf '%s.%sG' $((tenths / 10)) $((tenths % 10))
  else
    printf '%sM' $((kib / 1024))
  fi
}

over_need_check() { # id label group need total: WARN line + over-need event when total is strictly above the threshold of need
  local id=$1 label=$2 group=$3 need=$4 total=$5 pct
  [ -n "$need" ] && [ -n "$total" ] || return 0
  [ "$need" -gt 0 ] || return 0
  [ $((total * 100)) -gt $((need * OVER_NEED_PCT)) ] || return 0
  pct=$((total * 100 / need))
  event over-need "$id" "label=$label" "group=$group" "mem_need_kib=$need" "total_kib=$total" "pct=$pct" "threshold_pct=$OVER_NEED_PCT"
  echo "hostq: WARN '$label' used $(kib_human "$total") of its $(kib_human "$need") memory reservation ($pct%)"
}

# Record the end of a running job (fd 9 open on $LOCK) and print the END line.
finish_job() {
  local id=$1 rc=$2 label enq end dur start peak group need total="" ctr minavail kvs=()
  label="$(jget "$id" label)"
  enq="$(jget "$id" enq)"
  end="$(now)"
  start="$(jget "$id" start)"
  dur=$((end - start))
  peak="$(read_unit_peak "$id")"
  group="$(job_group "$id")"
  jread need "$id" memneed
  [[ "$need" =~ ^[0-9]+$ ]] || need=""
  jread ctr "$id" ctr_kib
  [[ "$ctr" =~ ^[0-9]+$ ]] || ctr=""
  jread minavail "$id" min_avail_kib
  [[ "$minavail" =~ ^[0-9]+$ ]] || minavail=""
  [ -z "$peak" ] || total=$((peak + ${ctr:-0}))
  [ -z "$need" ] || kvs+=("mem_need_kib=$need")
  [ -z "$peak" ] || kvs+=("peak_kib=$peak")
  [ -z "$ctr" ] || kvs+=("ctr_kib=$ctr")
  [ -z "$peak" ] || kvs+=("total_kib=$total")
  [ -z "$minavail" ] || kvs+=("min_avail_kib=$minavail")
  kvs+=("group=$group")
  flock -x 9
  jset "$id" end "$end"
  [ -z "$peak" ] || jset "$id" peak_kib "$peak"
  # The END line goes out BEFORE the rc file appears: followers stop at rc, so printing after it raced their
  # final drain (a loaded host lost the line).
  echo "hostq: END '$label' rc=$rc duration $(human_dur "$dur")"
  local fstate="done"
  [ "$(jget "$id" state)" = cancelled ] && fstate=cancelled
  event end "$id" "label=$label" "rc=$rc" "duration=$dur" "waited=$((start - enq))" "${kvs[@]}"
  [ -z "$peak" ] || append_peak_row "$id" "$group" "$label" "$rc" "$dur" "$need" "$end" "$peak" "$total" "$ctr" "$minavail"
  over_need_check "$id" "$label" "$group" "$need" "$total"
  if [ "$rc" -ge 128 ] && [ "$rc" -le 192 ]; then
    local cg oom=unknown
    cg="/sys/fs/cgroup$(cut -d: -f3- /proc/self/cgroup 2>/dev/null)/memory.events"
    [ -r "$cg" ] && oom="$(awk '$1=="oom_kill"{print $2}' "$cg")"
    event signalled "$id" "label=$label" "rc=$rc" "signal=$(kill -l $((rc - 128)) 2>/dev/null || echo '?')" \
      "unit_oom_kill=$oom" "state=$fstate"
    stop_stacks "$id" "signalled-rc$rc"
  fi
  # Last: rc is the completion signal followers and `result` wait on; state=done follows it (waiters on state
  # then read rc, so rc must exist first).
  jset "$id" rc "$rc"
  [ "$fstate" = cancelled ] || set_state "$id" "done"
  flock -u 9
}

# --inline: wait for admission in THIS process, then run the command as its child with the caller's
# stdin/stdout/stderr and cgroup (capped.sh uses it so its own scope cap and pass-through still hold).
# The job is alive while this process is; SIGTERM/SIGHUP/SIGINT are forwarded to the command.
run_inline() {
  local id=$1 child rc
  shift
  jset "$id" mode inline
  jset "$id" pid "$$"
  jset "$id" pidstart "$(pid_start "$$")"
  exec 9>"$LOCK"
  admit_wait "$id" >&2
  # Bash starts a background child with SIGINT/SIGQUIT ignored (no job control); restore them, or every capped
  # command loses its own INT trap and Ctrl-C.
  # shellcheck disable=SC2030  # scoped to the child
  (trap - INT QUIT; export HOSTQ_JOB_ID="$id"; exec "$@") <&0 &
  child=$!
  jset "$id" cmdpid "$child"
  trap 'kill -TERM "$child" 2>/dev/null' TERM HUP
  trap 'kill -INT "$child" 2>/dev/null' INT
  while :; do
    wait "$child"
    rc=$?
    kill -0 "$child" 2>/dev/null || break # wait returned for a trapped signal: keep waiting for the child
  done
  trap - TERM HUP INT
  if jexists "$id" preempt && [ "$rc" != 0 ]; then # inline output already went to the caller: never rerun
    rm -f "$JOBS/$id/preempt"
    rc=75
    echo "hostq: PREEMPTED '$(jget "$id" label)' under memory pressure: exit 75, not a test failure; an inline job cannot be requeued or run alone (only detached jobs can); rerun it when the host is quieter" >&2
  fi
  finish_job "$id" "$rc" >&2
  return "$rc"
}

# ---- launcher --------------------------------------------------------------------------------
unit_name() { printf 'hostq-%s' "$1"; }

systemd_usable() {
  [ "${HOSTQ_NO_UNIT:-0}" != 1 ] && command -v systemd-run >/dev/null 2>&1 || return 1
  # cron, sandboxes and `env -i` shells lack XDG_RUNTIME_DIR; the user manager's socket is still there.
  local runtime_dir
  runtime_dir="/run/user/$(id -u)"
  if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "$runtime_dir" ]; then
    export XDG_RUNTIME_DIR="$runtime_dir"
  fi
  systemctl --user show-environment >/dev/null 2>&1 || return 1
  # A user manager started before a group was added to this account (e.g. docker) never gives its units
  # that group, so the job would lose access the launching shell has. Fall back to setsid, which inherits
  # the shell's groups (restarting the user manager would kill every tmux window).
  local mine unit_groups g
  mine="$(id -G)"
  unit_groups=" $(systemd-run --user --quiet --collect --pipe --wait id -G 2>/dev/null) "
  for g in $mine; do
    case "$unit_groups" in
      *" $g "*) ;;
      *)
        SD_WHY="the systemd user manager predates group $g (restart it or re-login to fix; units would lack it)"
        return 1
        ;;
    esac
  done
}

spawn_worker() {
  local id=$1 out cwd
  out="$JOBS/$id/out"
  cwd="$(jget "$id" cwd)"
  if systemd_usable; then
    # The unit starts with a bare environment: hand it the resolved state dir and every HOSTQ_* setting
    # so the worker reads the same queue, limits and seams as the launcher.
    local -a setenv=(--setenv=PATH="$PATH" --setenv=HOME="$HOME" --setenv=HOSTQ_DIR="$STATE_DIR")
    local var
    for var in $(compgen -e | grep '^HOSTQ_' | grep -v -e '^HOSTQ_DIR$' -e '^HOSTQ_JOB_ID$' -e '^HOSTQ_UNIT_PROPS$'); do
      setenv+=("--setenv=$var=${!var}")
    done
    # shellcheck disable=SC2086  # HOSTQ_UNIT_PROPS is a deliberate word-split list of -p args
    systemd-run --user --quiet --collect --unit="$(unit_name "$id")" \
      --description="hostq $(jget "$id" label)" --working-directory="$cwd" \
      "${setenv[@]}" \
      -p "StandardOutput=append:$out" -p "StandardError=append:$out" \
      -p KillMode=control-group -p TimeoutStopSec=30 \
      -p "MemoryMax=${HOSTQ_MEM_MAX:-5G}" -p MemorySwapMax=0 ${HOSTQ_UNIT_PROPS:-} \
      "$SELF" _worker "$id" >/dev/null || return 1
    jset "$id" mode unit
  else
    if [ "${HOSTQ_NO_UNIT:-0}" != 1 ]; then
      echo "hostq: note: ${SD_WHY:-systemd user manager unavailable}; using setsid (the job outlives its shell but is not cgroup-contained)" >&2
    fi
    setsid nohup "$SELF" _worker "$id" >>"$out" 2>&1 </dev/null &
    jset "$id" mode setsid
  fi
}

new_job_id() { printf '%019d-%04d' "$(date +%s%N)" "$((RANDOM % 10000))"; }

# Stream a job's output file by byte offset (global _OFF) instead of a background `tail -F`: once the job has an
# rc, one last drain is guaranteed to see every byte written before it, so the END line can never be lost to a
# fixed-length sleep racing a slow `tail` under host load.
_OFF=0
drain_out() { # file
  local size
  size="$(stat -c %s "$1" 2>/dev/null || echo 0)"
  if [ "$size" -gt "$_OFF" ]; then
    tail -c "+$((_OFF + 1))" "$1" 2>/dev/null | head -c "$((size - _OFF))"
    _OFF=$size
  fi
}

follow_job() { # id: stream output until the job has an rc, then exit with it
  local id=$1 out rc st tick=0 every
  out="$JOBS/$id/out"
  _OFF=0
  every="$(awk -v p="$POLL" 'BEGIN{t=int(p/0.1+0.999); print (t<1?1:t)}')" # liveness check every ~POLL s of 0.1 s ticks
  trap 'echo "hostq: detached from job '"$id"' (it keeps running): hostq.sh wait|result|cancel '"$id"'" >&2; exit 143' TERM HUP
  trap 'cmd_cancel "$id" >/dev/null 2>&1; echo "hostq: cancelled job '"$id"'" >&2; exit 130' INT
  while ! jexists "$id" rc; do
    drain_out "$out"
    if [ $((++tick % every)) -eq 0 ]; then
      st="$(jget "$id" state)"
      if { [ "$st" = waiting ] || [ "$st" = running ]; } && ! job_alive "$id"; then
        sleep "$POLL"
        ! jexists "$id" rc || break
        ( flock -x 9; lose_if_dead "$id" ) 9>>"$LOCK"
      fi
    fi
    sleep 0.1
  done
  drain_out "$out"
  rc="$(jget "$id" rc)"
  exit "${rc:-70}"
}

cmd_run() {
  local label="" weight=1 maxwait="$MAX_WAIT" detach=0 inline=0 memneed=0 exclusive=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --label) [ $# -ge 2 ] || die "--label needs a value"; label="$2"; shift 2 ;;
      --exclusive) exclusive=1; shift ;;
      --weight) [ $# -ge 2 ] || die "--weight needs a value"; weight="$2"; shift 2 ;;
      --max-wait) [ $# -ge 2 ] || die "--max-wait needs a value"; maxwait="$2"; shift 2 ;;
      --mem-need) [ $# -ge 2 ] || die "--mem-need needs a value"; memneed="$2"; shift 2 ;;
      --detach) detach=1; shift ;;
      --inline) inline=1; shift ;;
      --) shift; break ;;
      -*) die "unknown flag '$1' (the command goes after --)" ;;
      *) break ;;
    esac
  done
  [ $# -gt 0 ] || die "no command given (usage: hostq.sh run [flags] -- <cmd> ...)"
  is_uint "$weight" || die "--weight must be a non-negative integer (0 = light: no slot, memory admission only)"
  is_uint "$maxwait" || die "--max-wait must be a non-negative integer (seconds; 0 = wait forever)"
  memneed="$(size_kib "$memneed")" || die "--mem-need must be <n>K, <n>M, <n>G or <n>T"
  [ "$detach$inline" != 11 ] || die "--detach and --inline are mutually exclusive"
  # An exclusive job is weighted (it queues FIFO with the suites) and holds every slot while it runs.
  [ "$exclusive" = 0 ] || [ "$weight" -ge "$SLOTS" ] || weight="$SLOTS"
  [ -n "$label" ] || label="$(basename -- "$1")"
  label="$(printf '%s' "$label" | tr -d '\000-\037')"

  # shellcheck disable=SC2031  # the subshell export in cmd_worker is a different process; this reads the inherited env
  if [ -n "${HOSTQ_JOB_ID:-}" ]; then # already inside a queued job: run inline, never queue twice
    exec "$@"
  fi

  init_state
  local id dir
  id="$(new_job_id)"
  dir="$JOBS/$id"
  mkdir -p "$dir" || die "cannot create job dir" 70
  : >"$dir/out"
  if [ "$inline" = 0 ]; then
    printf '%s\0' "$@" >"$dir/argv"
    env -0 >"$dir/env"
  fi
  jset "$id" label "$label"
  jset "$id" weight "$weight"
  [ "$exclusive" = 0 ] || jset "$id" exclusive 1
  jset "$id" memneed "$memneed"
  jset "$id" maxwait "$maxwait"
  jset "$id" cwd "$PWD"
  jset "$id" cmd "$*"
  jset "$id" session "${CLAUDE_CODE_SESSION_ID:-}" # the Claude session that submitted it (empty when unset)
  jset "$id" enq "$(now)"
  # Under the lock: the trust check comes first (this dir has no state yet, so it does not count), then the member
  # entry, then the watermark (raised only while the index is trusted, so it never passes an unindexed old-code dir
  # that already has a state), and only then the state.
  (
    flock -x 9
    trusted=0
    ! index_trusted || trusted=1
    index_add "$id"
    [ "$trusted" = 0 ] || index_watermark_raise "$id"
    set_state "$id" waiting
  ) 9>>"$LOCK"
  event enqueue "$id" "label=$label" "weight=$weight" "exclusive=$exclusive" "mem_need_kib=$memneed" "cmd=$*" "cwd=$PWD"
  if [ "$inline" = 1 ]; then
    run_inline "$id" "$@"
    exit $?
  fi
  spawn_worker "$id" || {
    ( flock -x 9; set_state "$id" lost ) 9>>"$LOCK"
    jset "$id" rc 70
    event spawn-failed "$id" "label=$label"
    die "could not start the job unit (systemd-run failed)" 70
  }
  echo "hostq: job $id '$label' submitted ($(jget "$id" mode)); log $dir/out" >&2
  if [ "$detach" = 1 ]; then
    echo "$id"
    return 0
  fi
  follow_job "$id"
}

# ---- governor: preempt the newest job when the host is already stalling ---------------------------
# Admission is a forecast; the governor corrects it. `govern` samples memory pressure every HOSTQ_GOV_INTERVAL s
# (cron starts `govern --for 55` each minute; a lock keeps it single). After HOSTQ_GOV_SUSTAIN hot samples it
# preempts ONE running job, the newest weighted one (else the newest light one): TERM to its command's process
# group, KILL after HOSTQ_GOV_GRACE s, a stop of its worktree stack, and an admission hold of HOSTQ_GOV_COOLDOWN s.
# A detached job is requeued at its old position and reruns from the start (its stack is started again first); an
# inline job (capped.sh) exits 75. It never touches a Claude session or anything outside hostq: earlyoom stays the
# backstop for that.

gov_log() { # message -> one timestamped line in govern.log (rotated at 1 MB)
  local t
  t="$(now)"
  if [ -f "$GOV_LOG" ] && [ "$(stat -c %s "$GOV_LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv -f "$GOV_LOG" "$GOV_LOG.1"
  fi
  printf '%s epoch=%s %s\n' "$(iso_utc "$t")" "$t" "$1" >>"$GOV_LOG"
}

gov_min_avail_kib() {
  local v
  if [ -n "$GOV_MIN_AVAIL" ] && v="$(size_kib "$GOV_MIN_AVAIL")"; then
    printf '%s' "$v"
    return
  fi
  v="$(size_kib "$MEM_RESERVE")" || v=2097152
  printf '%s' $((v * 3 / 4))
}

gov_global_gate_kib() {
  local v
  if [ -n "$GOV_GLOBAL_GATE" ] && v="$(size_kib "$GOV_GLOBAL_GATE")"; then
    printf '%s' "$v"
    return
  fi
  v="$(size_kib "$MEM_RESERVE")" || v=2097152
  printf '%s' $((v * 2))
}

psi_file_avg10() { # file some|full -> that line's avg10, empty when the file is unreadable
  [ -n "$1" ] || return 0
  sed -n "s/^$2 .*avg10=\([0-9.]*\).*/\1/p" "$1" 2>/dev/null | head -n 1
}

over() { awk -v a="$1" -v m="$2" 'BEGIN{exit !(a>m)}'; }

HOT_WHY=""
pressure_hot() { # 0 when memory is stalling now (HOT_WHY says how)
  local full some avail min gate pfull psome gated=yes
  full="$(psi_full_avg10 memory)"
  some="$(psi_avg10 memory)"
  avail="$(mem_avail_kib)"
  min="$(gov_min_avail_kib)"
  gate="$(gov_global_gate_kib)"
  pfull="$(psi_file_avg10 "$GOV_PROTECT_PSI" full)"
  psome="$(psi_file_avg10 "$GOV_PROTECT_PSI" some)"
  # Host-wide PSI counts only while memory is short. An unreadable MemAvailable leaves the gate open (fail closed).
  if is_uint "$avail" && [ "$avail" -ge "$gate" ]; then gated=no; fi
  HOT_WHY="sessions full ${pfull:-n/a}% some ${psome:-n/a}%; host full ${full}% some ${some}% (counted: $gated, below $((gate / 1024))M); max full $GOV_FULL_MAX some $GOV_SOME_MAX; MemAvailable $((${avail:-0} / 1024))M (min $((min / 1024))M)"
  if [ -n "$pfull" ]; then
    over "$pfull" "$GOV_FULL_MAX" && return 0
    over "${psome:-0}" "$GOV_SOME_MAX" && return 0
  fi
  if [ "$gated" = yes ]; then
    over "$full" "$GOV_FULL_MAX" && return 0
    over "$some" "$GOV_SOME_MAX" && return 0
  fi
  is_uint "$avail" && [ "$avail" -lt "$min" ]
}

pick_victim() { # (lock held) -> the newest running weighted job, else the newest light one; empty when none
  local jid st start cmdpid weight heavy="" hs=-1 light="" ls=-1
  scan_ids # read-only: an untrusted index is the full listing, never repaired here
  for jid in "${_SCAN[@]}"; do
    jread st "$jid" state
    [ "$st" = running ] && ! jexists "$jid" preempt && job_alive "$jid" || continue
    jread start "$jid" start
    jread cmdpid "$jid" cmdpid
    is_uint "$start" && is_uint "$cmdpid" || continue
    jread weight "$jid" weight
    if [ "$weight" != 0 ]; then
      [ "$start" -lt "$hs" ] || { heavy=$jid; hs=$start; }
    else
      [ "$start" -lt "$ls" ] || { light=$jid; ls=$start; }
    fi
  done
  printf '%s' "${heavy:-$light}"
}

preempt_mark() { # id why (lock held): flag the job, hold admission, free its containers
  local id=$1 n
  n="$(jget "$id" preempts)"
  is_uint "$n" || n=0
  n=$((n + 1))
  jset "$id" preempts "$n"
  jset "$id" preempt "$2" # the marker's content is the governor's reason (requeue_preempted reads it)
  printf '%s\n' "$(now)" >"$PREEMPTED"
  event preempt "$id" "label=$(jget "$id" label)" "weight=$(jget "$id" weight)" "mode=$(jget "$id" mode)" \
    "preempts=$n" "reason=$2" "mem_avail_kib=$(mem_avail_kib)" "mem_full=$(psi_full_avg10 memory)"
  [ "$(jget "$id" mode)" = inline ] || stop_stacks "$id" preempt "$JOBS/$id/stopped-ids"
}

tree_pids() { # pid -> it and all its descendants
  local c
  printf '%s ' "$1"
  for c in $(pgrep -P "$1" 2>/dev/null); do tree_pids "$c"; done
}

preempt_kill() { # id (no lock held): TERM the command, KILL what is left after the grace period
  local id=$1 mode cmdpid pid cg own="" waited=0 p
  mode="$(jget "$id" mode)"
  cmdpid="$(jget "$id" cmdpid)"
  pid="$(jget "$id" pid)"
  is_uint "$cmdpid" || return 0
  cg="$(cut -d: -f3- "/proc/$cmdpid/cgroup" 2>/dev/null)"
  # Only a cgroup that belongs to this job alone may be swept: its own unit, or (inline) a capped.sh scope the
  # command moved into. Never the caller's cgroup, which may be a session or another hostq job (run-suite's unit
  # holding a whole test runner was swept once in testing).
  case "$mode" in
    unit) [[ "$cg" == */"$(unit_name "$id")".service ]] && own=1 ;;
    inline)
      [[ "$cg" =~ /run-[^/]+\.scope$ ]] && [ "$cg" != "$(cut -d: -f3- "/proc/$pid/cgroup" 2>/dev/null)" ] && own=1 ;;
  esac
  # shellcheck disable=SC2046  # word-split pid list on purpose
  if [ "$mode" = inline ]; then kill -TERM $(tree_pids "$cmdpid") 2>/dev/null; else kill -TERM -- "-$cmdpid" 2>/dev/null; fi
  while [ "$waited" -lt "$GOV_GRACE" ] && kill -0 "$cmdpid" 2>/dev/null; do
    sleep 1
    waited=$((waited + 1))
  done
  # shellcheck disable=SC2046
  if [ "$mode" = inline ]; then kill -KILL $(tree_pids "$cmdpid") 2>/dev/null; else kill -KILL -- "-$cmdpid" 2>/dev/null; fi
  # Whatever left the process group is still in the job's own cgroup: kill all of it except the worker, which
  # requeues the job.
  if [ "$own" = 1 ] && [ -r "/sys/fs/cgroup$cg/cgroup.procs" ]; then
    while read -r p; do
      [ "$p" = "$pid" ] || kill -KILL "$p" 2>/dev/null
    done <"/sys/fs/cgroup$cg/cgroup.procs"
  fi
  gov_log "preempted job=$id label=$(jget "$id" label) mode=$mode term_wait=${waited}s"
}

cmd_govern() {
  local dur=55 once=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --for) is_uint "${2:-}" || die "--for needs seconds"; dur="$2"; shift 2 ;;
      --once) once=1; shift ;;
      *) die "unknown govern flag '$1'" ;;
    esac
  done
  init_state
  exec 8>>"$STATE_DIR/govern.lock"
  flock -n 8 || return 0 # another governor is running
  local t0 hot=0 noted=0 victim
  t0="$(now)"
  gov_log "start for=${dur}s full_max=$GOV_FULL_MAX some_max=$GOV_SOME_MAX min_avail=$(($(gov_min_avail_kib) / 1024))M global_gate=$(($(gov_global_gate_kib) / 1024))M protect=${GOV_PROTECT_PSI:-none} sustain=$GOV_SUSTAIN"
  # Once per invocation, before the pressure loop and before fd 9 is opened (the reconcile and the walk take their own
  # bounded locks): bring the index up to date, then mark dead workers lost and drop old finished jobs.
  index_reconcile govern
  gc_walk govern
  exec 9>>"$LOCK"
  while :; do
    if pressure_hot; then hot=$((hot + 1)); else hot=0; noted=0; fi
    if [ "$hot" -ge "$GOV_SUSTAIN" ]; then
      hot=0
      flock -x 9
      victim="$(pick_victim)"
      [ -z "$victim" ] || preempt_mark "$victim" "$HOT_WHY"
      flock -u 9
      if [ -n "$victim" ]; then
        gov_log "hot: $HOT_WHY -> preempt job=$victim label=$(jget "$victim" label)"
        preempt_kill "$victim"
        [ "$once" = 1 ] || sleep "$GOV_SETTLE"
      elif [ "$noted" = 0 ]; then
        gov_log "hot: $HOT_WHY -> no running hostq job to preempt (earlyoom is the backstop)"
        noted=1
      fi
    fi
    [ "$once" = 0 ] && [ $(($(now) - t0)) -lt "$dur" ] || break
    sleep "$GOV_INTERVAL"
  done
  gov_log "end rc=0 duration=$(($(now) - t0))s"
}

# ---- cleanup: run the numbered steps in hostq-cleanup.d/ ------------------------------------------
# Manual for now (master Step 6 adds an automatic trigger that reuses the lock, stamp, log and budgets). See the header.

state_write() { # name value: atomic replace of $STATE_DIR/<name> (tmp + mv)
  local tmp="$STATE_DIR/.$1.tmp.$$"
  printf '%s\n' "$2" >"$tmp" && mv -f "$tmp" "$STATE_DIR/$1"
}

cleanup_log() { # message -> one timestamped line in cleanup.log (rotated at 1 MB)
  local t
  t="$(now)"
  if [ -f "$CLEANUP_LOG" ] && [ "$(stat -c %s "$CLEANUP_LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv -f "$CLEANUP_LOG" "$CLEANUP_LOG.1"
  fi
  printf '%s epoch=%s %s\n' "$(iso_utc "$t")" "$t" "$1" >>"$CLEANUP_LOG"
}

# TERM/INT while a step runs: stop the step (and its group), drop the capture files, record the end, exit 128+sig.
cleanup_on_signal() { # rc
  local rc=$1 dur
  trap '' TERM INT
  if [ -n "$CL_PID" ]; then
    kill -TERM "$CL_PID" 2>/dev/null
    wait "$CL_PID" 2>/dev/null
  fi
  rm -f -- "$CL_OUT" "$CL_ERR"
  dur=$(($(now) - CL_START))
  event cleanup-end "$CL_ID" rc="$rc" duration="$dur" dry_run="$CL_DRY" steps="$CL_RUN"
  cleanup_log "cleanup-end rc=$rc duration=${dur}s (killed by signal)"
  exit "$rc"
}

cmd_cleanup() {
  CL_DRY=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) CL_DRY=1; shift ;;
      *) die "unknown cleanup flag '$1'" ;;
    esac
  done
  init_state
  is_uint "$CLEANUP_STEP_TIMEOUT" && [ "$CLEANUP_STEP_TIMEOUT" -gt 0 ] ||
    die "HOSTQ_CLEANUP_STEP_TIMEOUT must be a positive integer (seconds), got '$CLEANUP_STEP_TIMEOUT'"
  is_uint "$CLEANUP_TOTAL_TIMEOUT" && [ "$CLEANUP_TOTAL_TIMEOUT" -gt 0 ] ||
    die "HOSTQ_CLEANUP_TOTAL_TIMEOUT must be a positive integer (seconds), got '$CLEANUP_TOTAL_TIMEOUT'"
  local step_cfg=$((10#$CLEANUP_STEP_TIMEOUT)) total_cfg=$((10#$CLEANUP_TOTAL_TIMEOUT))
  exec 7>>"$CLEANUP_LOCK"
  flock -n 7 || die "cleanup already running (lock held), not starting" 73

  CL_START="$(now)"
  CL_ID="cleanup-$CL_START-$$"
  CL_PID="" CL_RUN=0
  CL_OUT="$STATE_DIR/cleanup-out.$$"
  CL_ERR="$STATE_DIR/cleanup-err.$$"
  trap 'cleanup_on_signal 143' TERM
  trap 'cleanup_on_signal 130' INT
  [ "$CL_DRY" = 1 ] || state_write "${CLEANUP_STAMP##*/}" "$CL_START"
  cleanup_log "cleanup-start dry_run=$CL_DRY steps_dir=$CLEANUP_STEPS_DIR"

  # Discover the steps: executable regular files named NN-*, in C order; everything else is skipped and logged.
  local -a steps=()
  local f name
  shopt -s dotglob nullglob
  for f in "$CLEANUP_STEPS_DIR"/*; do
    name="${f##*/}"
    if [[ "$name" == *'~' || "$name" == *.bak ]]; then
      cleanup_log "skip step=$name reason=backup-file"
    elif ! [[ "$name" =~ ^[0-9][0-9]- ]]; then
      cleanup_log "skip step=$name reason=name-not-NN-prefixed"
    elif [ ! -f "$f" ]; then
      cleanup_log "skip step=$name reason=not-a-regular-file"
    elif [ ! -x "$f" ]; then
      cleanup_log "skip step=$name reason=not-executable"
    else
      steps+=("$f")
    fi
  done
  shopt -u dotglob nullglob

  local i step_to capped remaining elapsed t1 rc dur mb ma ev_extra
  local fail=0 budget=0 line n last
  local -a args lines names
  for ((i = 0; i < ${#steps[@]}; i++)); do
    f="${steps[i]}"
    name="${f##*/}"
    elapsed=$(($(now) - CL_START))
    remaining=$((total_cfg - elapsed))
    if [ "$remaining" -le 0 ]; then
      names=()
      for ((n = i; n < ${#steps[@]}; n++)); do names+=("${steps[n]##*/}"); done
      cleanup_log "total-timeout skipped=$(IFS=,; echo "${names[*]}")"
      budget=1
      break
    fi
    step_to=$step_cfg
    capped=0
    if [ "$remaining" -lt "$step_cfg" ]; then step_to=$remaining; capped=1; fi
    args=("$f")
    [ "$CL_DRY" != 1 ] || args+=(--dry-run)
    mb="$(mem_avail_kib)"; mb="${mb:--1}"
    t1="$(now)"
    HOSTQ_CLEANUP_LOG="$CLEANUP_LOG" timeout --kill-after=5 "$step_to" "${args[@]}" 8>&- 9>&- >"$CL_OUT" 2>"$CL_ERR" </dev/null &
    CL_PID=$!
    wait "$CL_PID"
    rc=$?
    CL_PID=""
    CL_RUN=$((CL_RUN + 1))
    dur=$(($(now) - t1))
    ma="$(mem_avail_kib)"; ma="${ma:--1}"

    # stdout: a final `summary deleted=<n> freed_kib=<n>` line feeds the event, the rest goes to the log
    mapfile -t lines <"$CL_OUT"
    ev_extra=()
    n=${#lines[@]}
    if [ "$n" -gt 0 ]; then
      last="${lines[n - 1]}"
      if [[ "$last" =~ ^summary\ deleted=([0-9]+)\ freed_kib=([0-9]+)$ ]]; then
        ev_extra+=("deleted=${BASH_REMATCH[1]}" "freed_kib=${BASH_REMATCH[2]}")
        unset 'lines[n-1]'
      fi
    fi
    for line in "${lines[@]}"; do cleanup_log "step=$name $line"; done
    while IFS= read -r line || [ -n "$line" ]; do cleanup_log "step=$name $line"; done <"$CL_ERR"
    rm -f -- "$CL_OUT" "$CL_ERR"

    if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
      if [ "$dur" -ge $((step_to - 1)) ]; then
        ev_extra+=("timeout=1")
        [ "$capped" = 0 ] || budget=1
      fi
    fi
    [ "$rc" -eq 0 ] || fail=1
    event cleanup "$CL_ID" step="$name" rc="$rc" duration="$dur" dry_run="$CL_DRY" \
      mem_avail_before_kib="$mb" mem_avail_after_kib="$ma" "${ev_extra[@]}"
    cleanup_log "step=$name rc=$rc duration=${dur}s"
  done

  local run_rc=0
  [ "$fail" = 0 ] || run_rc=1
  [ "$budget" = 0 ] || run_rc=124
  dur=$(($(now) - CL_START))
  event cleanup-end "$CL_ID" rc="$run_rc" duration="$dur" dry_run="$CL_DRY" steps="$CL_RUN"
  cleanup_log "cleanup-end rc=$run_rc duration=${dur}s steps=$CL_RUN"
  return "$run_rc"
}

# ---- inspection and control ------------------------------------------------------------------
require_job() {
  [ -n "${1:-}" ] || die "job id required"
  [ -d "$JOBS/$1" ] || die "no such job: $1" 2
}

cmd_wait() {
  local id="${1:-}" max=0
  require_job "$id"
  shift
  if [ "${1:-}" = --max ]; then
    is_uint "${2:-}" || die "--max needs seconds"
    max="$2"
  fi
  local started
  started="$(now)"
  local out="$JOBS/$id/out"
  _OFF=0
  while ! jexists "$id" rc; do
    drain_out "$out"
    if [ "$max" -gt 0 ] && [ $(($(now) - started)) -ge "$max" ]; then
      echo "hostq: still $(jget "$id" state) after ${max}s of waiting" >&2
      return 75
    fi
    sleep 0.1
  done
  drain_out "$out"
  return "$(jget "$id" rc)"
}

cmd_result() {
  local id="${1:-}"
  require_job "$id"
  local st rc
  st="$(jget "$id" state)"
  rc="$(jget "$id" rc)"
  if { [ "$st" = waiting ] || [ "$st" = running ]; } && ! job_alive "$id"; then
    st="lost (worker gone before finishing)"
    rc=70
  fi
  echo "job $id label=$(jget "$id" label) state=$st rc=${rc:-none}"
  case "$st" in
    waiting | running) return 1 ;;
  esac
  return "${rc:-70}"
}

cmd_log() {
  require_job "${1:-}"
  cat "$JOBS/$1/out"
}

pid_parent() { # pid -> its parent pid (empty when unreadable)
  local s
  local -a f
  s="$(cat "/proc/$1/stat" 2>/dev/null)" || return 0
  s="${s##*) }"
  read -ra f <<<"$s"
  printf '%s' "${f[1]:-}"
}

# The processes that belong to a job: in its hostq-<id>.service cgroup, or with HOSTQ_JOB_ID=<id> in their environ
# (the command's whole tree inherits it), or its worker when the recorded pid AND start time still match. A pid or
# process group that merely shares a number with the job's recorded ones is never a member. Never the caller or its
# ancestors, never a zombie. One pid per line. A process that only inherited HOSTQ_JOB_ID (not in the job's unit cgroup,
# not the worker) is skipped when it is a Claude binary or a tmux (a long-lived child such as a tmux server or a Claude
# session launched from the job; wt_stop refuses the same two kinds and never signals them), so `cancel` never signals it. Limit: a job whose own command is
# claude (or tmux) run as a child of the worker only inherited the id, so `cancel` does not stop it (it fails safe).
job_members() { # id
  local id=$1 f pid p=$$ wpid wstart skip=" "
  local -A seen=() cg=()
  while is_uint "$p" && [ "$p" -gt 1 ]; do
    skip+="$p "
    p="$(pid_parent "$p")"
  done
  wpid="$(jget "$id" pid)"
  wstart="$(jget "$id" pidstart)"
  if is_uint "$wpid" && [ -n "$wstart" ] && [ "$(pid_start "$wpid")" = "$wstart" ]; then
    seen[$wpid]=1
    cg[$wpid]=1
  fi
  while IFS= read -r f; do
    pid=${f#/proc/}
    pid=${pid%%/*}
    is_uint "$pid" || continue
    seen[$pid]=1
    case "$f" in */cgroup) cg[$pid]=1 ;; esac
  done < <(
    grep -lzxF "HOSTQ_JOB_ID=$id" /proc/[0-9]*/environ 2>/dev/null
    grep -lE "hostq-${id}\.service" /proc/[0-9]*/cgroup 2>/dev/null
  )
  for pid in "${!seen[@]}"; do
    case "$skip" in *" $pid "*) continue ;; esac
    [ -n "${cg[$pid]:-}" ] || ! env_protected "$pid" || continue
    pid_alive "$pid" && echo "$pid" # same-user members only: kill -0 fails on another user's process, which cancel could not signal anyway
  done
  return 0
}

env_protected() { # pid: a Claude binary or a tmux
  local exe argv0
  exe="$(readlink "/proc/$1/exe" 2>/dev/null)" || return 1
  case "$exe" in */claude/versions/* | */tmux | */tmux" (deleted)") return 0 ;; esac
  argv0="$(tr '\0' '\n' <"/proc/$1/cmdline" 2>/dev/null | head -n 1)"
  case "${argv0##*/}" in claude | "claude "* | tmux | tmux:*) return 0 ;; esac
  return 1
}

# Ask the job's processes to stop (TERM, never KILL) and wait up to HOSTQ_CANCEL_WAIT s (default 10) until none is left.
# 0 = none left; 1 = some survive (named on stderr).
stop_job_procs() { # id
  local id=$1 pid left wait i
  local -a pids
  if [ "$(jget "$id" mode)" = unit ]; then
    # cron, sandboxes and `env -i` shells lack XDG_RUNTIME_DIR, and without it `systemctl --user` cannot reach the bus
    if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$UID" ]; then
      XDG_RUNTIME_DIR="/run/user/$UID"
      export XDG_RUNTIME_DIR
    fi
    # --no-block: the poll below owns the bounded wait (a blocking stop can take the unit's TimeoutStopSec, 30 s,
    # and systemd then SIGKILLs what is left: that is the unit's own timeout, not something cancel sends)
    systemctl --user stop --no-block "$(unit_name "$id").service" >/dev/null 2>&1 || true
  fi
  mapfile -t pids < <(job_members "$id")
  for pid in "${pids[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
  wait="${HOSTQ_CANCEL_WAIT:-10}"
  is_uint "$wait" || wait=10
  for ((i = 0; i <= wait * 5; i++)); do
    left="$(job_members "$id" | tr '\n' ' ')"
    [ -n "${left// /}" ] || return 0
    [ "$i" -lt $((wait * 5)) ] && sleep 0.2
  done
  echo "hostq: job $id still has processes after ${wait}s: ${left}(they ignore TERM, or the unit stop failed)" >&2
  return 1
}

cmd_cancel() {
  local id="${1:-}" st first=1
  require_job "$id"
  st="$(jget "$id" state)"
  case "$st" in
    waiting | running) ;;
    cancelled) # a retry: only when processes of the job are still alive
      first=0
      if [ -z "$(job_members "$id")" ]; then echo "job $id already cancelled"; return 0; fi
      ;;
    *) echo "job $id already $st"; return 0 ;;
  esac
  if [ "$first" = 1 ]; then
    # recorded BEFORE anything is signalled: the worker's finish_job reads it too (see stop_stacks)
    [ "${HOSTQ_NO_STACK_STOP:-0}" != 1 ] || jset "$id" nostack 1
    ( flock -x 9
      set_state "$id" cancelled
      jset "$id" end "$(now)"
      event cancel "$id" "label=$(jget "$id" label)" "was=$st" "caller=$(ancestry "$$")"
      jset "$id" rc 130 ) 9>>"$LOCK"
    stop_stacks "$id" cancel
  fi
  stop_job_procs "$id" || return 1
  echo "cancelled $id"
}

cmd_events() {
  local n=20
  [ "${1:-}" = -n ] && n="${2:-20}"
  is_uint "$n" || die "-n needs a number"
  [ -f "$EVENTS" ] && tail -n "$n" "$EVENTS"
  return 0
}

cmd_peaks() { # [--group G] [--last N] [--json]: read-only per-group summary of peaks.jsonl (no init_state, no job dirs)
  local helper
  helper="$(dirname "$SELF")/lib/hostq_peaks.py"
  [ -r "$helper" ] || die "peaks needs lib/hostq_peaks.py"
  exec timeout 30 python3 "$helper" --state "$STATE_DIR" "$@"
}

# Walk without the queue lock: old finished non-members are removed, then each index member whose worker looks dead is
# marked lost under its own bounded lock (lose_if_dead re-reads the state there). The caller has made the index trusted
# (reconcile first), so every active dir is a member. Logs one `gc:` line (govern.log for the governor, else index.log).
gc_walk() { # caller-tag
  local tag=${1:-index} t0 cutoff id st end wait rc removed=0 lost=0 scanned=0 stuck=0 d
  local -a members=()
  wait="${HOSTQ_GC_LOCK_WAIT:-10}"
  is_uint "$wait" || wait=10
  t0="$(index_ms)"
  cutoff=$(($(now) - KEEP_DAYS * 86400))
  for d in "$JOBS"/*/; do
    [ -d "$d" ] || continue
    d=${d%/}
    id=${d##*/}
    index_member "$id" && continue
    jread st "$id" state
    case "$st" in
      "" | waiting | running) continue ;; # still being created, or active: never removed
    esac
    jread end "$id" end
    if is_uint "$end" && [ "$end" -lt "$cutoff" ]; then
      rm -rf -- "${JOBS:?}/$id"
      index_drop "$id"
      removed=$((removed + 1))
    fi
  done
  for d in "$ACTIVE"/*; do
    [ -e "$d" ] || continue
    members+=("${d##*/}")
  done
  for id in "${members[@]}"; do
    scanned=$((scanned + 1))
    jread st "$id" state
    case "$st" in
      waiting | running) ;;
      "") continue ;; # dir gone or not stateful yet: the reconcile decides
      *) index_drop "$id"; continue ;; # terminal (a worker of an older hostq.sh finished it): never lost
    esac
    job_alive "$id" && continue
    # After one timeout the lock is stuck: skip locking for the rest of the walk, so N dead members never stall the
    # governor's pressure loop for N * wait seconds (the skipped ones are retried on the next tick).
    if [ "$stuck" = 1 ]; then
      index_log_to "$tag" "gc: lock timeout id=$id waited=0s (lock stuck earlier in this walk)"
      continue
    fi
    ( flock -w "$wait" 9 || exit 3; lose_if_dead "$id" ) 9>>"$LOCK"
    rc=$?
    if [ "$rc" = 3 ]; then
      stuck=1
      index_log_to "$tag" "gc: lock timeout id=$id waited=${wait}s"
      continue
    fi
    jread st "$id" state
    [ "$st" != lost ] || lost=$((lost + 1))
  done
  index_log_to "$tag" "gc: removed=$removed lost=$lost scanned=$scanned duration_ms=$(($(index_ms) - t0))"
}

cmd_gc() {
  init_state
  index_trusted || index_reconcile index # every active dir must be a member before the walk
  gc_walk index
}

cmd_index() { # hidden test seams / operator repair tools (see the header)
  local sub="${1:-}"
  init_state
  case "$sub" in
    check)
      if index_trusted; then echo trusted; else echo untrusted; return 1; fi ;;
    list) index_members ;;
    reconcile) index_reconcile index ;;
    reconcile-locked-probe)
      exec 9>>"$LOCK"
      flock -x 9
      index_reconcile_locked index
      # a fresh open of the lock file is a separate open file description: it only gets the lock when ours was dropped
      if flock -n "$LOCK" true; then echo dropped; else echo held; fi ;;
    pick-victim) # takes the lock as the governor loop does; no reconcile, so the untrusted fallback is reachable
      exec 9>>"$LOCK"
      flock -x 9
      pick_victim
      echo ;;
    lose-if-dead)
      [ -n "${2:-}" ] || die "_index lose-if-dead needs an id"
      exec 9>>"$LOCK"
      flock -x 9
      lose_if_dead "$2"
      jget "$2" state
      echo ;;
    *) die "unknown _index subcommand '$sub'" ;;
  esac
}

cmd_status() {
  local all=0 json=0 withcmd=0
  local -a only=() # --id <job>: list exactly these jobs (any state) instead of the active ones
  while [ $# -gt 0 ]; do
    case "$1" in
      --all) all=1 ;;
      --json) json=1 ;;
      --cmd) withcmd=1 ;;
      --id) [ $# -ge 2 ] || die "--id needs a job id"; only+=("$2"); shift ;;
      *) die "unknown status flag '$1'" ;;
    esac
    shift
  done
  [ "${#only[@]}" -eq 0 ] || withcmd=1 # asking for jobs by id includes their command
  init_state
  # Read-only: no gc, no lost marking. Rows come from the index members (trusted) or a full scan (untrusted, repaired
  # afterwards by a bounded reconcile). --all adds the newest HOSTQ_STATUS_RECENT finished non-members.
  local limit=${HOSTQ_STATUS_RECENT:-20}
  is_uint "$limit" || limit=20
  local t id st f i cnt=0 trusted=0 rows=0 running_w=0 pos=0 gone
  local -a ids=()
  local -A want=() sts=()
  index_trusted && trusted=1
  mapfile -t ids < <(list_jobs)
  if [ "$trusted" = 1 ]; then
    for f in "$ACTIVE"/*; do
      [ -e "$f" ] || continue
      id=${f##*/}
      jread st "$id" state
      case "$st" in
        waiting | running) want[$id]=1; sts[$id]=$st ;;
        "") ;; # dir gone or not stateful yet
        *) # stale terminal member (an older worker finished it): shown by --all without taking a recent slot
          if [ "$all" = 1 ]; then want[$id]=1; sts[$id]=$st; fi ;;
      esac
    done
    if [ "$all" = 1 ]; then
      for ((i = ${#ids[@]} - 1; i >= 0 && cnt < limit; i--)); do
        id=${ids[i]}
        [ -e "$ACTIVE/$id" ] && continue
        jexists "$id" state || continue # still being created
        jread st "$id" state
        want[$id]=1
        sts[$id]=$st
        case "$st" in waiting | running) continue ;; esac # an unindexed old-code active dir: a row, not a recent slot
        cnt=$((cnt + 1))
      done
    fi
  else
    for id in "${ids[@]}"; do
      jread st "$id" state
      [ -n "$st" ] || continue
      sts[$id]=$st
      case "$st" in waiting | running) want[$id]=1 ;; esac
    done
    if [ "$all" = 1 ]; then
      for ((i = ${#ids[@]} - 1; i >= 0 && cnt < limit; i--)); do
        id=${ids[i]}
        st=${sts[$id]:-}
        case "$st" in "") continue ;; esac
        want[$id]=1
        case "$st" in waiting | running) continue ;; esac # an active dir is a row, never a recent slot
        cnt=$((cnt + 1))
      done
    fi
    index_reconcile index # bounded by HOSTQ_INDEX_LOCK_WAIT; on a timeout the rows above are still printed
  fi
  if [ "${#only[@]}" -gt 0 ]; then
    want=()
    sts=()
    for id in "${only[@]}"; do
      [[ "$id" =~ ^[0-9]+-[0-9]+$ ]] || continue
      jread st "$id" state
      [ -z "$st" ] || { want[$id]=1; sts[$id]=$st; }
    done
  fi
  t="$(now)"
  local cpu mem
  cpu="$(psi_avg10 cpu)"
  mem="$(psi_avg10 memory)"
  local label weight excl enq start end rc jcwd jcmd jsession jmode
  if [ "$json" = 1 ]; then
    local first=1
    printf '{"now_epoch":%s,"now_utc":"%s","slots":%s,"cpu_psi":%s,"mem_psi":%s,"load1":%s,"jobs":[' \
      "$t" "$(iso_utc "$t")" "$SLOTS" "$cpu" "$mem" "$(load1)"
    for id in "${ids[@]}"; do
      [ -n "${want[$id]:-}" ] || continue
      st=${sts[$id]}
      gone=false
      case "$st" in waiting | running) job_alive "$id" || gone=true ;; esac
      [ "$first" = 1 ] || printf ','
      first=0
      jread label "$id" label
      jread excl "$id" exclusive
      jread jcwd "$id" cwd
      jcmd=""
      if [ "$withcmd" = 1 ]; then # opt-in: arguments may carry secrets
        jreadall jcmd "$id" cmd
        jcmd=${jcmd//[[:cntrl:]]/ } # the whole command, control characters as spaces (json_str would delete them)
        jcmd=",\"cmd\":$(json_str "$jcmd")"
      fi
      jread jsession "$id" session
      jread jmode "$id" mode
      printf '{"id":%s,"label":%s,"state":%s,"weight":%s,"exclusive":%s,"enq":%s,"start":%s,"end":%s,"rc":%s,"cwd":%s%s,"session":%s,"mode":%s,"worker_gone":%s}' \
        "$(json_str "$id")" "$(json_str "$label")" "$(json_str "$st")" \
        "$(jnum "$id" weight)" "$([ "$excl" = 1 ] && echo true || echo false)" \
        "$(jnum "$id" enq)" "$(jnum "$id" start)" "$(jnum "$id" end)" "$(jnum "$id" rc)" \
        "$(json_str "$jcwd")" "$jcmd" "$(json_str "$jsession")" "$(json_str "$jmode")" "$gone"
    done
    printf ']'
    [ "$all" = 0 ] || printf ',"recent_limit":%s' "$limit"
    printf '}\n'
    return 0
  fi
  echo "host: $(hostname)  now: $(iso_utc "$t") = $(local_time "$t") = epoch $t"
  echo "pressure (avg10): cpu ${cpu}% (hold > ${CPU_PSI_MAX}%)  memory ${mem}% (hold > ${MEM_PSI_MAX}%)  load1 $(load1)"
  local avail
  avail="$(mem_avail_kib)"
  echo "memory: MemAvailable $((${avail:-0} / 1024))M (reserve $MEM_RESERVE)  avg60 $(psi_avg60 memory)% (hold > ${MEM_PSI60_MAX}%)"
  printf '%-4s %-9s %-34s %-6s %-9s %-9s %s\n' pos state label weight waited running id
  for id in "${ids[@]}"; do
    [ -n "${want[$id]:-}" ] || continue
    st=${sts[$id]}
    jread label "$id" label
    jread weight "$id" weight
    jread enq "$id" enq
    jread start "$id" start
    gone=""
    case "$st" in waiting | running) job_alive "$id" || gone=" [worker gone]" ;; esac
    case "$st" in
      running)
        [ -n "$gone" ] || running_w=$((running_w + weight))
        printf '%-4s %-9s %-34s %-6s %-9s %-9s %s%s\n' '-' running "$label" "$weight" \
          "$(human_dur $((start - enq)))" "$(human_dur $((t - start)))" "$id" "$gone"
        rows=$((rows + 1)) ;;
      waiting)
        pos=$((pos + 1))
        printf '%-4s %-9s %-34s %-6s %-9s %-9s %s%s\n' "$pos" waiting "$label" "$weight" \
          "$(human_dur $((t - enq)))" '-' "$id" "$gone"
        rows=$((rows + 1)) ;;
      *)
        jread rc "$id" rc
        jread end "$id" end
        printf '%-4s %-9s %-34s %-6s %-9s %-9s %s (rc %s, ended %s)\n' '-' "$st" "$label" "$weight" \
          '-' '-' "$id" "$rc" "$(local_time "$end")"
        rows=$((rows + 1)) ;;
    esac
  done
  [ "$rows" -gt 0 ] || echo "(no queued or running jobs)"
  echo "slots: running weight $running_w of $SLOTS (weight 0 = light, no slot)"
}

main() {
  local sub="${1:-}"
  [ "$#" -gt 0 ] && shift
  case "$sub" in
    run) cmd_run "$@" ;;
    _worker) cmd_worker "$@" ;;
    status) cmd_status "$@" ;;
    wait) cmd_wait "$@" ;;
    result) cmd_result "$@" ;;
    log) cmd_log "$@" ;;
    cancel) cmd_cancel "$@" ;;
    events) cmd_events "$@" ;;
    peaks) cmd_peaks "$@" ;;
    gc) cmd_gc "$@" ;;
    govern) cmd_govern "$@" ;;
    cleanup) cmd_cleanup "$@" ;;
    _index) cmd_index "$@" ;;
    -h | --help | help | "") usage ;;
    *) die "unknown command '$sub' (try --help)" ;;
  esac
}

main "$@"
