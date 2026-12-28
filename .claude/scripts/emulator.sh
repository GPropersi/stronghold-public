#!/usr/bin/env bash
# emulator.sh: run the headless Android emulator (AVD app-pwa) with enough diagnostics to root-cause any failure.
#
#   emulator.sh start [--mem SIZE] [--min-avail-mb N] [--max-psi PCT] [--force]   gate, then launch detached; prints the run dir
#   emulator.sh stop                                                              graceful `adb emu kill`, waits for the supervisor
#   emulator.sh status                                                            run dir, liveness, last sample, boot state
#   emulator.sh adb <args>                                                        adb under a timeout (EMU_ADB_TIMEOUT, default 60 s)
#   emulator.sh report [run-dir]                                                  one-screen verdict for a run (default: current)
#
# Every run gets its own directory under $EMU_RUNS_DIR (default ~/.cache/emulator-runs/<UTC stamp>/), newest EMU_KEEP kept:
#   preflight.txt   host state before launch: RAM, swap, PSI, load, top consumers, other stacks and sessions, core_pattern
#   run.log         timestamped supervisor events: gate verdict, launch, exit rc + signal + duration, copy steps
#   emulator.log    the emulator's own output (-verbose -debug-init -show-kernel)
#   samples.tsv     every EMU_SAMPLE_SECS: avail MB, swap used MB, PSI, qemu RSS/CPU, the cgroup's memory.current/peak/oom_kill
#   top.txt         the top memory consumers every ~30 s, so a growing neighbour is visible
#   logcat.txt      guest logcat from the moment adb sees the device
#   kernel.txt      kernel-log lines (oom/kill/segfault/trap/qemu) for the run window
#   crashdb/        the emulator's own crash database, copied from /tmp on exit
# Times are UTC with an epoch column; convert before correlating with anything local (the user reads Pacific).
#
# Gate (fail closed): refuses to start when MemAvailable < --min-avail-mb (default 8192: the 6G cap plus margin), when the
# memory-stall PSI `full avg60` exceeds --max-psi (default 5), or when an emulator already runs. --force overrides the
# first two and says so in run.log.
#
# Why: on 2026-12-21 a first start segfaulted (exit 139) and a second hung adb while the host swapped, and neither left a
# signal, a timeline or a neighbour list, so neither could be root-caused. This script is the permanent answer.
set -u

SDK="${EMU_SDK:-$HOME/android-sdk}"
EMULATOR="$SDK/emulator/emulator"
ADB="$SDK/platform-tools/adb"
AVD="${EMU_AVD:-app-pwa}"
RUNS="${EMU_RUNS_DIR:-$HOME/.cache/emulator-runs}"
KEEP="${EMU_KEEP:-10}"
SAMPLE_SECS="${EMU_SAMPLE_SECS:-5}"
CAPPED="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/capped.sh"

die() { echo "emulator.sh: $*" >&2; exit 2; }
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log() { printf '%s %s\n' "$(now)" "$*" >> "$RUN/run.log"; }
adb_t() { timeout "${EMU_ADB_TIMEOUT:-60}" "$ADB" "$@"; }

meminfo_mb() { awk -v k="$1" '$1 == k":" { printf "%d", $2 / 1024 }' /proc/meminfo; }
swap_used_mb() { awk '/^SwapTotal:/ {t=$2} /^SwapFree:/ {f=$2} END { printf "%d", (t - f) / 1024 }' /proc/meminfo; }
psi() { awk -v kind="$1" -v key="$2" '$1 == kind { for (i = 2; i <= NF; i++) { split($i, a, "="); if (a[1] == key) print a[2] } }' /proc/pressure/memory; }
qemu_pid() { pgrep -f "qemu-system.*$AVD" | head -1; }
emulator_running() { [ -n "$(qemu_pid)" ] || pgrep -f "emulator/emulator.*-avd $AVD" >/dev/null 2>&1; }

current_run() { readlink -f "$RUNS/current" 2>/dev/null; }

preflight() {
  {
    echo "== preflight $(now) (epoch $(date +%s)) =="
    echo "kernel: $(uname -r)  load: $(cut -d' ' -f1-3 /proc/loadavg)"
    free -m
    echo "PSI memory:"; cat /proc/pressure/memory
    echo "core_pattern: $(cat /proc/sys/kernel/core_pattern)"
    echo "claude sessions: $(pgrep -c -x claude)"
    echo "docker containers running: $(docker ps -q 2>/dev/null | wc -l)"
    echo "top consumers:"; ps -eo pid,rss,pcpu,comm --sort=-rss | head -9
    echo "docker compose projects:"; docker ps --format '{{.Names}}' 2>/dev/null | sed -E 's/-[a-z0-9_]+-[0-9]+$//' | sort | uniq -c | sort -rn | head -8
  } > "$RUN/preflight.txt" 2>&1
}

gate() { # prints the refusal reason and returns 1 when the host cannot take the emulator
  local min_avail="$1" max_psi="$2" force="$3" avail full60 reasons=""
  avail="$(meminfo_mb MemAvailable)"; full60="$(psi full avg60)"
  emulator_running && { echo "an emulator for $AVD is already running"; return 1; }
  [ "$avail" -lt "$min_avail" ] && reasons="MemAvailable ${avail} MB < ${min_avail} MB; "
  awk -v v="$full60" -v m="$max_psi" 'BEGIN { exit !(v > m) }' && reasons="${reasons}memory PSI full avg60 ${full60} > ${max_psi}; "
  if [ -n "$reasons" ]; then
    if [ "$force" = 1 ]; then log "gate FORCED past: ${reasons}"; return 0; fi
    echo "${reasons%; }"; return 1
  fi
  log "gate ok: MemAvailable ${avail} MB, PSI full avg60 ${full60}"
}

sample() { # one TSV row; the cgroup columns are the definitive cap evidence (oom_kill > 0 means the cap killed it)
  local qpid rss cpu cg mcur mpeak oomk
  qpid="$(qemu_pid)"; rss=""; cpu=""; mcur=""; mpeak=""; oomk=""
  if [ -n "$qpid" ]; then
    read -r rss cpu < <(ps -o rss=,pcpu= -p "$qpid" 2>/dev/null)
    rss=$(( ${rss:-0} / 1024 ))
    cg="/sys/fs/cgroup$(sed -n 's/^0:://p' "/proc/$qpid/cgroup" 2>/dev/null)"
    mcur="$(awk '{ printf "%d", $1 / 1048576 }' "$cg/memory.current" 2>/dev/null)"
    mpeak="$(awk '{ printf "%d", $1 / 1048576 }' "$cg/memory.peak" 2>/dev/null)"
    oomk="$(awk '$1 == "oom_kill" { print $2 }' "$cg/memory.events" 2>/dev/null)"
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$(now)" "$(date +%s)" "$(meminfo_mb MemAvailable)" \
    "$(swap_used_mb)" "$(psi some avg10)" "$(psi full avg10)" "$(psi full avg60)" "${rss}" "${cpu}" "${mcur}" "${mpeak}" "${oomk}" >> "$RUN/samples.tsv"
}

signal_name() { # exit code -> "SIGSEGV (11)" for 129..192, else empty
  local rc="$1"
  [ "$rc" -gt 128 ] && [ "$rc" -le 192 ] && printf 'SIG%s (%s)' "$(kill -l $((rc - 128)))" "$((rc - 128))"
}

supervise() { # internal: runs detached; owns the emulator process for its whole life
  RUN="$1"; local mem="$2" t0 rc sig last ticks=0 emu_pid logcat_pid
  printf 'utc\tepoch\tavail_mb\tswap_used_mb\tpsi_some10\tpsi_full10\tpsi_full60\tqemu_rss_mb\tqemu_cpu\tcg_cur_mb\tcg_peak_mb\tcg_oom_kill\n' > "$RUN/samples.tsv"
  t0="$(date +%s)"
  log "launch: capped.sh --mem $mem -- emulator -avd $AVD (supervisor pid $$)"
  ulimit -c unlimited 2>/dev/null || log "could not raise core limit"
  # CAPPED_NO_QUEUE: emu-start has its own RAM/PSI gate, and a VM held for hours must not pin a hostq slot.
  CAPPED_NO_QUEUE=1 "$CAPPED" --mem "$mem" -- "$EMULATOR" -avd "$AVD" -no-window -no-audio -no-snapshot -no-boot-anim -no-metrics \
    -gpu swiftshader_indirect -memory 3072 -netdelay none -netspeed full -verbose -debug-init -show-kernel \
    >> "$RUN/emulator.log" 2>&1 &
  emu_pid=$!
  echo "$emu_pid" > "$RUN/emulator.pid"
  ( timeout 3h "$ADB" wait-for-device logcat -v threadtime >> "$RUN/logcat.txt" 2>&1 ) &
  logcat_pid=$!
  while kill -0 "$emu_pid" 2>/dev/null; do
    sample
    ticks=$((ticks + 1))
    if [ $((ticks % 6)) -eq 1 ]; then { echo "== $(now) =="; ps -eo pid,rss,pcpu,comm --sort=-rss | head -7; } >> "$RUN/top.txt"; fi
    sleep "$SAMPLE_SECS"
  done
  wait "$emu_pid"; rc=$?
  sample
  sig="$(signal_name "$rc")"
  last="$(tail -1 "$RUN/samples.tsv")"
  log "exit: rc=$rc ${sig:+signal=$sig }duration=$(( $(date +%s) - t0 ))s"
  log "last sample: $last"
  kill "$logcat_pid" 2>/dev/null
  journalctl -k --since "@$t0" --no-pager 2>&1 | grep -i -E 'oom|kill|segfault|trap|qemu|memory cgroup' > "$RUN/kernel.txt" || echo "(no matching kernel lines)" > "$RUN/kernel.txt"
  log "kernel.txt: $(wc -l < "$RUN/kernel.txt") lines"
  # core_pattern pipes to apport on this host, so a segfault's report lands in /var/crash, not the run dir
  log "/var/crash files from the run window: $(find /var/crash -type f -newermt "@$t0" 2>/dev/null | tr '\n' ' ')"
  mkdir -p "$RUN/crashdb"
  cp -r "/tmp/android-$USER"/emu-crash-*.db "$RUN/crashdb/" 2>/dev/null && log "copied the emulator's all-time crash db (entries may predate this run)"
  log "end"
}

cmd_start() {
  local mem=6G min_avail=8192 max_psi=5 force=0 reason stamp
  while [ $# -gt 0 ]; do
    case "$1" in
      --mem) mem="${2:-}"; shift 2 ;;
      --min-avail-mb) min_avail="${2:-}"; shift 2 ;;
      --max-psi) max_psi="${2:-}"; shift 2 ;;
      --force) force=1; shift ;;
      *) die "unknown start argument '$1'" ;;
    esac
  done
  [ -x "$EMULATOR" ] || die "no emulator at $EMULATOR (see misc/android-emulator.md)"
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  RUN="$RUNS/$stamp"; mkdir -p "$RUN"
  preflight
  if ! reason="$(gate "$min_avail" "$max_psi" "$force")"; then
    log "gate REFUSED: $reason"
    echo "emulator.sh: refusing to start: $reason" >&2
    echo "emulator.sh: preflight and reason are in $RUN (use --force to override a RAM/PSI refusal)" >&2
    exit 3
  fi
  ln -sfn "$RUN" "$RUNS/current"
  setsid nohup "$0" _supervise "$RUN" "$mem" >/dev/null 2>&1 < /dev/null &
  # rotate: keep the newest $KEEP run dirs
  # shellcheck disable=SC2012
  ls -1dt "$RUNS"/2*/ 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do rm -rf -- "$old"; done
  echo "$RUN"
}

cmd_stop() {
  RUN="$(current_run)"; [ -n "$RUN" ] || die "no current run"
  log "stop requested"
  adb_t emu kill || log "adb emu kill rc=$? (emulator may already be down)"
  local waited=0
  while emulator_running && [ "$waited" -lt 90 ]; do sleep 2; waited=$((waited + 2)); done
  if emulator_running; then log "still running after 90 s; NOT killing -9 (AVD data can corrupt)"; die "emulator still shutting down; see $RUN/run.log"; fi
  echo "stopped; $RUN"
}

cmd_status() {
  RUN="$(current_run)"; [ -n "$RUN" ] || { echo "no run yet"; return 0; }
  echo "run: $RUN"
  if emulator_running; then echo "emulator: running (qemu pid $(qemu_pid))"; else echo "emulator: not running"; fi
  echo "boot_completed: $(adb_t shell getprop sys.boot_completed 2>&1 | tr -d '\r' | head -1)"
  echo "last sample (see header in samples.tsv):"; tail -1 "$RUN/samples.tsv" 2>/dev/null
  echo "events:"; tail -5 "$RUN/run.log" 2>/dev/null
}

cmd_report() {
  RUN="${1:-$(current_run)}"; [ -d "$RUN" ] || die "no such run dir"
  echo "run: $RUN"; cat "$RUN/run.log"
  echo "-- worst sample values (cols: avail_mb min, swap_used max, psi_full10 max, qemu_rss max, cg_peak max, oom_kill max)"
  awk -F'\t' 'NR > 1 { if (min == "" || $3 < min) min = $3; if ($4 > sw) sw = $4; if ($6 > pf) pf = $6; if ($8 > rs) rs = $8; if ($11 > pk) pk = $11; if ($12 > ok) ok = $12 }
    END { printf "%s\t%s\t%s\t%s\t%s\t%s\n", min + 0, sw + 0, pf + 0, rs + 0, pk + 0, ok + 0 }' "$RUN/samples.tsv"
  echo "-- kernel.txt"; cat "$RUN/kernel.txt" 2>/dev/null
  echo "-- emulator.log last 15 lines"; tail -15 "$RUN/emulator.log" 2>/dev/null
}

case "${1:-}" in
  start) shift; cmd_start "$@" ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  adb) shift; adb_t "$@"; rc=$?; [ "$rc" -eq 124 ] && echo "emulator.sh: adb $* timed out after ${EMU_ADB_TIMEOUT:-60}s (guest or host starved; run 'emulator.sh status' and read the run's samples.tsv)" >&2; exit "$rc" ;;
  report) shift; cmd_report "${1:-}" ;;
  _supervise) shift; supervise "$@" ;;
  *) die "usage: emulator.sh start [--mem SIZE] [--min-avail-mb N] [--max-psi PCT] [--force] | stop | status | adb <args> | report [run-dir]" ;;
esac
