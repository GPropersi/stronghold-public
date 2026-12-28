#!/usr/bin/env bash
# capped.sh: run a command inside a hard memory cap, so a runaway process dies alone instead of taking the host down.
#
#   capped.sh [--mem SIZE] [--slice NAME] [--exclusive] -- <command> [args...]
#                                     run under the cap (default 4G; CAPPED_MEM sets another default). --slice puts
#                                     the scope in that user slice instead of app.slice (e.g. vm.slice for a VM); it
#                                     refuses a slice with no MemoryMax of its own (fail closed: a typo is not a cap).
#                                     --exclusive queues it as a hostq exclusive job (runs alone, nothing else starts
#                                     meanwhile); a command whose basename matches CAPPED_EXCLUSIVE_RE (default
#                                     ^llama-) gets it automatically; it also runs at oom_score_adj
#                                     CAPPED_EXCLUSIVE_OOM_ADJ (default 300), so a global OOM kills it first
#   capped.sh --check                 exit 0 when a capped run is possible here, else 1
#
# How: a transient `systemd-run --user --scope` with MemoryMax=SIZE and MemorySwapMax=0. The cgroup's own OOM kill hits
# only this command's processes; stdout, stderr, stdin and the exit code pass through unchanged (an OOM-killed command
# exits 137). Swap is excluded on purpose: a runaway that spills into swap thrashes the whole host long before it dies.
#
# Fail closed: when the systemd user manager is unusable it refuses (exit 70) rather than run uncapped. A host without
# systemd (CI, a container) sets CAPPED_ALLOW_UNCAPPED=1 to run the command bare, with a warning on stderr.
#
# Queued: outside a hostq job it first waits its turn in the host-wide queue (`hostq.sh run --inline --weight 1
# --mem-need SIZE`, so the job needs SIZE of MemAvailable above hostq's reserve) and then runs in this process as
# before. A --mem up to CAPPED_LIGHT_MAX (1G) queues with --weight 0 instead: light, no slot, memory admission only.
# Queue lines go to stderr; exit 75 = still queued when the wait ran out (not a failure); a memory preempt of the
# inline job is also 75 and never runs it alone. Inside a hostq job (HOSTQ_JOB_ID set) it caps directly. CAPPED_NO_QUEUE=1 skips the queue (only for a caller with its own admission
# gate, e.g. emulator.sh); CAPPED_HOSTQ names the queue binary (test seam; empty also skips).
# Why: on 2026-12-24 a capped-but-unqueued 3G vitest started into a host already livelocked by queued suites.
# Exclusive: a GPU model load (llama.cpp on Vulkan, 2026-12-25 15:00 and 15:10 PST) briefly pins several GB of RAM in
# the NVIDIA driver, outside this cap and invisible to MemAvailable and earlyoom; the global OOM killer then took a
# queued suite. Running such a load alone means the only possible victims are desktop services, never queued work.
#
# Caches: the command it execs gets NODE_COMPILE_CACHE, GOTMPDIR and PWTEST_CACHE_DIR under ~/.cache/hostq-tmp
# (HOSTQ_CACHE_ROOT), off the RAM-backed /tmp, unless the caller already set them (lib/hostq-cache-dirs.sh). Silent
# when the dir is unusable (e.g. a sandboxed call): the command then keeps the old /tmp behaviour. Not applied by --check.
#
# Why it exists: on 2026-11-29 a failing `assert.deepEqual` on fake-DOM nodes made `node --test` print a ~10 GB diff and
# the kernel OOM killer took the Claude sessions with it. `--max-old-space-size` does not cap that. The
# block-uncapped-heavy.sh hook sends bare node/go test runs here.
set -u

die() { echo "capped: $*" >&2; exit 70; }

kib() { # <n>[K|M|G|T] -> KiB; anything else -> a huge value, so it never counts as small (fail closed)
  case "$1" in
    *K) echo "${1%K}" ;;
    *M) echo "$((${1%M} * 1024))" ;;
    *G) echo "$((${1%G} * 1048576))" ;;
    *T) echo "$((${1%T} * 1073741824))" ;;
    *) echo 999999999999 ;;
  esac
}

usable() { command -v systemd-run >/dev/null 2>&1 && systemd-run --user --scope --quiet true >/dev/null 2>&1; }

mem="${CAPPED_MEM:-4G}"
slice=""
exclusive=0
while [ $# -gt 0 ]; do
  case "$1" in
    --check) usable; exit $? ;;
    --mem) [ $# -ge 2 ] || die "--mem needs a size (e.g. 2G)"; mem="$2"; shift 2 ;;
    --slice) [ $# -ge 2 ] || die "--slice needs a slice name (e.g. vm.slice)"; slice="$2"; shift 2 ;;
    --exclusive) exclusive=1; shift ;;
    --) shift; break ;;
    *) die "unknown argument '$1' (usage: capped.sh [--mem SIZE] [--slice NAME] [--exclusive] -- <command> [args...])" ;;
  esac
done
[ $# -gt 0 ] || die "no command given (usage: capped.sh [--mem SIZE] [--slice NAME] [--exclusive] -- <command> [args...])"
printf '%s' "$mem" | grep -Eq '^[0-9]+[KMGT]?$' || die "bad --mem '$mem' (a number with an optional K, M, G or T suffix)"
if [ -n "$slice" ]; then
  printf '%s' "$slice" | grep -Eq '^[a-z0-9][a-z0-9-]*\.slice$' || die "bad --slice '$slice' (e.g. vm.slice)"
  slice_max="$(systemctl --user show -p MemoryMax --value "$slice" 2>/dev/null)"
  case "$slice_max" in
    '' | infinity) die "slice $slice has no MemoryMax (install misc/systemd/user/$slice, then systemctl --user daemon-reload)" ;;
  esac
fi

excl_re="${CAPPED_EXCLUSIVE_RE-^llama-}"
if [ -n "$excl_re" ] && basename -- "$1" | grep -Eq -- "$excl_re"; then exclusive=1; fi
excl_flag=""
oom_adj=()
if [ "$exclusive" = 1 ]; then
  excl_flag=--exclusive
  # The kernel's global OOM killer picks by oom_score_adj before size: every user unit is 200 and a command started
  # here 0, so a loader's own burst killed everything else first (2026-12-25). Raised above 200, the loader goes first.
  # A scope takes no OOMScoreAdjust property, so choom sets it on the command (raising needs no privilege).
  command -v choom >/dev/null 2>&1 || die "--exclusive needs choom (util-linux) to raise the command's oom_score_adj"
  oom_adj=(choom -n "${CAPPED_EXCLUSIVE_OOM_ADJ:-300}" --)
fi

hostq="${CAPPED_HOSTQ-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/hostq.sh}"
if [ -z "${HOSTQ_JOB_ID:-}" ] && [ "${CAPPED_NO_QUEUE:-0}" != 1 ] && [ -n "$hostq" ] && [ -x "$hostq" ]; then
  need="$mem"
  case "$need" in *[KMGT]) ;; *) need="$((need / 1048576))M" ;; esac # a bare --mem is bytes
  # A small cap (<= CAPPED_LIGHT_MAX, default 1G) queues light: weight 0 takes no slot and never waits behind suites,
  # but hostq still holds it until its whole --mem fits under MemAvailable minus the reserve.
  weight=1
  light_max="$(kib "${CAPPED_LIGHT_MAX:-1G}")"
  [ "$light_max" -lt 999999999999 ] || light_max=0 # a bad CAPPED_LIGHT_MAX makes nothing light
  [ "$(kib "$need")" -le "$light_max" ] && weight=0
  exec "$hostq" run --inline --label "capped $(basename -- "$1")" --weight "$weight" --mem-need "$need" \
    ${excl_flag:+"$excl_flag"} -- "${BASH_SOURCE[0]}" --mem "$mem" ${slice:+--slice "$slice"} ${excl_flag:+"$excl_flag"} -- "$@"
fi

hcd="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/hostq-cache-dirs.sh"
if [ -r "$hcd" ]; then
  # shellcheck source=lib/hostq-cache-dirs.sh
  . "$hcd"
  hostq_cache_defaults quiet
else
  echo "capped: note: $hcd missing or unreadable; cache defaults skipped" >&2
fi

if usable; then
  echo "capped: MemoryMax=$mem MemorySwapMax=0${slice:+ in $slice}${excl_flag:+ oom_score_adj ${CAPPED_EXCLUSIVE_OOM_ADJ:-300}}: $*" >&2
  exec systemd-run --user --scope --quiet ${slice:+--slice="$slice"} -p "MemoryMax=$mem" -p MemorySwapMax=0 -- \
    "${oom_adj[@]}" "$@"
fi
if [ "${CAPPED_ALLOW_UNCAPPED:-0}" = 1 ]; then
  echo "capped: WARNING systemd user manager unusable; running UNCAPPED: $*" >&2
  exec "${oom_adj[@]}" "$@"
fi
die "the systemd user manager is unusable, so no memory cap can be applied; refusing to run uncapped (CAPPED_ALLOW_UNCAPPED=1 overrides on a host without systemd)"
