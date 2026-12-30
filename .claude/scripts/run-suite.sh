#!/usr/bin/env bash
#
# run-suite.sh — run one verification `make` target in a sub-repo checkout and print a COMPACT
# result, so an orchestrator needs no test-runner subagent and no tail/grep/rm follow-up calls.
#
# Usage:
#   run-suite.sh [--expect-branch <branch>] [--keep] [--tail <N>] <dir> <make-target> [VAR=value ...]
#
#   <dir>           a checkout under the stronghold root (e.g. ~/code/app-main or one of its
#                   .claude/worktrees/<slug>); must contain a Makefile
#   <make-target>   test, test-*, lint*, format-check, typecheck, vite-build*, audit*, scripts-test, scripts-check, or any
#                   target with a `-`-separated word test|tests|e2e|integration|check|lint (anything else is refused)
#   VAR=value       make variables only (m=unit, n=4, f=tests/x.py, args=...); flags are refused
#   --expect-branch exit 3 BEFORE running when `git -C <dir>` is not on that branch (worktree discipline)
#   --keep          keep the full output file even when the run passes (default: kept only on failure)
#   --tail <N>      lines of output tail to print (default 12)
#
# The full output goes to $RUN_SUITE_OUT_DIR (default /tmp/claude)/suite-<slug>-<target>-<epoch>-<pid>.txt.
# The script prints: the command, PASS/FAIL + exit code + duration, the pytest/vitest/unittest summary
# lines, up to 20 distinct FAILED/ERROR test ids, make's own error lines, the output path and the tail.
# Read the output file only for the failures named here. The exit code is make's.
#
# Runs unsandboxed (declared in sandbox.excludedCommands) so docker-backed targets work; the target
# allowlist, the VAR=value-only argument rule and the stronghold-root jail keep that narrow.
#
# Env (test seams): RUN_SUITE_OUT_DIR (output dir), RUN_SUITE_ROOT (jail root, default: the stronghold),
#   RUN_SUITE_MEM_NEED (hostq --mem-need for queued test targets, default 2G; a full scripts-test run with no
#   PATTERN=/K= argument defaults to FULL_SCRIPTS_TEST_MEM_NEED below; an explicit value always wins)
# Exit: make's exit code (75 = still queued; 90 = too big alone, a host-pressure STOP) | 2 usage/refused | 3 branch mismatch
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STRONGHOLD="$(cd "$SCRIPT_DIR/../.." && pwd)"
ROOT="${RUN_SUITE_ROOT:-$STRONGHOLD}"
OUT_DIR="${RUN_SUITE_OUT_DIR:-/tmp/claude}"
# Admission need of a full parallel scripts-test run (the runner auto-picks the worker count, up to 6 and capped at cpu_count//2). Measured hostq peak 2026-12-29: 508M
# (scripts-check path: 886M); peak + 512M rounds up to 1G, so the 2G default already covers it with margin and the
# need stays 2G (never below the global default). Re-measure and raise it if the suite's peak grows.
FULL_SCRIPTS_TEST_MEM_NEED="2G"

die() {
  echo "run-suite.sh: $1" >&2
  exit "${2:-2}"
}

expect_branch=""
keep=0
tail_n=12
while [ "$#" -gt 0 ]; do
  case "$1" in
    -h | --help)
      sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    --expect-branch)
      [ "$#" -ge 2 ] || die "--expect-branch needs a value"
      expect_branch="$2"
      shift 2
      ;;
    --keep)
      keep=1
      shift
      ;;
    --tail)
      [ "$#" -ge 2 ] || die "--tail needs a value"
      tail_n="$2"
      shift 2
      ;;
    --) shift; break ;;
    -*) die "unknown option '$1'" ;;
    *) break ;;
  esac
done

[ "$#" -ge 2 ] || die "usage: run-suite.sh [--expect-branch B] [--keep] [--tail N] <dir> <make-target> [VAR=value ...]"
case "$tail_n" in '' | *[!0-9]*) die "--tail must be a number" ;; esac

dir_in="$1"
target="$2"
shift 2

# Fail closed: only these verification targets may run through this unsandboxed wrapper.
# The second pattern is block-uncapped-heavy.sh's heavy class, so every target the hook denies bare has a route here.
if ! printf '%s' "$target" | grep -Eq '^(test|test-[A-Za-z0-9_-]+|lint[A-Za-z0-9_-]*|format-check|typecheck|vite-build[A-Za-z0-9_-]*|audit[A-Za-z0-9_-]*|scripts-test|scripts-check)$' \
  && ! printf '%s' "$target" | grep -Eq '^([A-Za-z0-9_]+-)*(test|tests|e2e|integration|check|lint)(-[A-Za-z0-9_]+)*$'; then
  die "refusing make target '$target' (allowed: test, test-*, lint*, format-check, typecheck, vite-build*, audit*, scripts-test, scripts-check, *-test|tests|e2e|integration|check|lint-*)"
fi
for arg in "$@"; do
  printf '%s' "$arg" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*=' || die "refusing argument '$arg' (only VAR=value make variables are allowed)"
done

dir="$(cd "$dir_in" 2>/dev/null && pwd -P)" || die "no such directory: $dir_in"
root_real="$(cd "$ROOT" && pwd -P)"
case "$dir/" in
  "$root_real"/*) ;;
  *) die "refusing $dir (must be inside $root_real)" ;;
esac
[ -f "$dir/Makefile" ] || die "no Makefile in $dir"

if [ -n "$expect_branch" ]; then
  actual="$(git -C "$dir" branch --show-current 2>/dev/null || true)"
  if [ "$actual" != "$expect_branch" ]; then
    echo "run-suite.sh: branch mismatch in $dir: expected '$expect_branch', found '${actual:-<detached or none>}'. Not running; do not check out or switch branches." >&2
    exit 3
  fi
fi

mkdir -p "$OUT_DIR"
slug="$(basename "$dir" | tr -c 'A-Za-z0-9\n._-' '-')"
out="$OUT_DIR/suite-$slug-$target-$(date +%s)-$$.txt"

start="$(date +%s)"
# Test-class targets (a `-`-separated word test, tests, e2e or integration) are the heavy ones: queue them
# host-wide (hostq.sh) so they wait for a slot and 2G of headroom instead of piling onto a loaded host.
# RUN_SUITE_HOSTQ="" disables. Exit 75 = still queued when the wait ran out.
queue=()
hostq_bin="${RUN_SUITE_HOSTQ-$(dirname "${BASH_SOURCE[0]}")/hostq.sh}"
if printf '%s' "$target" | grep -Eq '^([A-Za-z0-9_]+-)*(test|tests|e2e|integration)(-[A-Za-z0-9_]+)*$' \
  && [ -n "$hostq_bin" ] && [ -x "$hostq_bin" ]; then
  # Default need is 2G; a FULL scripts-test run (no PATTERN=/K= argument) runs the whole parallel suite and needs
  # the measured peak plus margin (stronghold-test-suite-speed step 4). An explicit RUN_SUITE_MEM_NEED always wins.
  default_need="2G"
  if [ "$target" = "scripts-test" ]; then
    default_need="$FULL_SCRIPTS_TEST_MEM_NEED"
    for arg in "$@"; do
      case "$arg" in PATTERN=* | K=*) default_need="2G" ;; esac
    done
  fi
  queue=("$hostq_bin" run --label "run-suite $slug $target" --weight 1 --mem-need "${RUN_SUITE_MEM_NEED:-$default_need}" --)
fi
# Non-test targets (lint, build, typecheck) run under a hard memory cap (capped.sh, which also queues them in
# hostq inline); test targets are capped by hostq.
# RUN_SUITE_CAPPED="" disables. capped.sh --check fails when no systemd user manager exists, then they run uncapped.
capped_bin="${RUN_SUITE_CAPPED-$(dirname "${BASH_SOURCE[0]}")/capped.sh}"
if [ "${#queue[@]}" -eq 0 ] && [ -n "$capped_bin" ] && [ -x "$capped_bin" ] && "$capped_bin" --check; then
  queue=("$capped_bin" --)
fi
${queue[@]+"${queue[@]}"} make -C "$dir" "$target" "$@" >"$out" 2>&1
rc=$?
secs=$(($(date +%s) - start))

lines="$(wc -l <"$out" | tr -d ' ')"
if [ "$rc" -eq 0 ]; then verdict="PASS"; elif [ "$rc" -eq 75 ]; then verdict="NOT RUN, still queued (not a failure)"
elif [ "$rc" -eq 90 ]; then verdict="STOPPED, too big alone (host memory pressure; not a test failure, do not rerun blindly)"; else verdict="FAIL"; fi

echo "run-suite: make -C $dir $target $*"
echo "result: $verdict (exit $rc) in ${secs}s"

summary=""
add_summary() { [ -n "$1" ] && summary="${summary}  $1"$'\n'; }
add_summary "$(grep -E '^=+ .*(passed|failed|error).* in [0-9.]+s' "$out" | tail -n 1)"
add_summary "$(grep -E '^ *Test Files +[0-9]' "$out" | tail -n 1 | sed 's/^ *//')"
add_summary "$(grep -E '^ *Tests +[0-9]' "$out" | tail -n 1 | sed 's/^ *//')"
add_summary "$(grep -E '^Ran [0-9]+ tests? in ' "$out" | tail -n 1)"
add_summary "$(grep -E '^(OK|FAILED) ?(\(.*\))?$' "$out" | tail -n 1)"
if [ -n "$summary" ]; then
  echo "summary:"
  printf '%s' "$summary"
fi

failed="$(grep -E '^(FAILED|ERROR) ' "$out" | sort -u)"
if [ -n "$failed" ]; then
  total="$(printf '%s\n' "$failed" | wc -l | tr -d ' ')"
  echo "failures ($total distinct, first 20):"
  printf '%s\n' "$failed" | head -n 20 | sed 's/^/  /'
fi
merr="$(grep -E '^make(\[[0-9]+\])?: \*\*\*' "$out" | tail -n 3)"
if [ -n "$merr" ]; then
  echo "make errors:"
  printf '%s\n' "$merr" | sed 's/^/  /'
fi

if [ "$rc" -eq 0 ] && [ "$keep" -eq 0 ]; then
  rm -f "$out"
  echo "output: removed ($lines lines, run passed; use --keep to retain)"
else
  echo "output: $out ($lines lines)"
  echo "--- last $tail_n lines ---"
  tail -n "$tail_n" "$out"
fi
exit "$rc"
