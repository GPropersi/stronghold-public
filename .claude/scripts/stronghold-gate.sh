#!/usr/bin/env bash
#
# stronghold-gate.sh — the full check of a stronghold code branch, recorded for its exact tree.
# Run the LIVE copy (~/code/.claude/scripts/stronghold-gate.sh) with the cwd inside a stronghold
# worktree (never the primary clone): the cwd selects the checkout, the script's own location never does.
#
# Usage:
#   stronghold-gate.sh precheck <branch>   refusals only (fetch, preconditions, range secret scan): no suite, no
#                                          record, never changes the checkout, never stops for a moved main
#   stronghold-gate.sh run <branch>        precheck, then `make scripts-check` and the range secret scan
#                                          through hostq; writes <git-common-dir>/stronghold-gate/gate-<tree>.json.
#                                          A main that moved is merged inside the job before any suite when the
#                                          review still holds (`gate: merged main, HEAD now <sha>`)
#   stronghold-gate.sh check <sha>         read-only: pass|fail|interrupted|running|missing (exit 0 = pass)
#   stronghold-gate.sh --status <branch>   the record for the branch HEAD, or `none`
#   stronghold-gate.sh review-record <branch> --review <file>
#                                          record the CLEAN review of the branch HEAD (the last
#                                          `## Stronghold verdict` block of the push-review file)
#   stronghold-gate.sh review-check <branch>  read-only: exit 0 when a review record covers the branch's
#                                          change (same patch id), else 3
# The gate tree excludes plans/ and changelog/, so a plans sync never invalidates a pass.
#
# Env: SG_HOSTQ (queue wrapper, default hostq.sh next to this script; empty disables queuing)
#      SG_MEM_NEED (hostq --mem-need; default lib/gate_mem_need.py: twice the largest recent peak, 3G-6G, 6G
#      without data), SG_LOG_DIR, SG_HOOKS_PATH (see lib/stronghold_gate.py)
# Exit: 0 pass | 1 a suite failed | 2 usage | 3 precondition (a main conflict or a failed review check included)
#       | 4 could not run | 5 the range secret scan found something (findings on stdout) | 75 still queued (rerun)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="$SCRIPT_DIR/lib/stronghold_gate.py"
HOSTQ="${SG_HOSTQ-$SCRIPT_DIR/hostq.sh}"

usage_error() {
  echo "stronghold-gate.sh: $1" >&2
  exit 2
}

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
  --status) mode="status" ;;
  run|precheck|check|status|review-record|review-check) mode="$1" ;;
  *) usage_error "usage: stronghold-gate.sh run|precheck|check|review-check|--status <branch-or-sha> | review-record <branch> --review <file>" ;;
esac
arg="${2:-}"
extra=()
if [ "$#" -eq 4 ] && [ "$mode" = "run" ] && [ "$3" = "--sha" ]; then
  extra=(--sha "$4") # internal: the sha the queueing wrapper saw
elif [ "$#" -eq 4 ] && [ "$mode" = "review-record" ] && [ "$3" = "--review" ]; then
  extra=(--review "$4")
elif [ "$#" -ne 2 ] || [ "$mode" = "review-record" ]; then
  usage_error "usage: stronghold-gate.sh $1 <branch-or-sha>"
fi

if [ "$mode" = "run" ] && [ -n "$HOSTQ" ] && [ -x "$HOSTQ" ] && [ -z "${HOSTQ_JOB_ID:-}" ]; then
  # Cheap refusals first so they are immediate, never queued; then run the same command detached
  # behind the host queue with the sha seen now, so a HEAD that moved while queued is detected.
  pre_rc=0
  pre_out="$(python3 "$LIB" precheck "$arg")" || pre_rc=$?
  if [ "$pre_rc" -ne 0 ]; then
    printf '%s\n' "$pre_out"
    exit "$pre_rc"
  fi
  sha="$(git rev-parse HEAD)"
  slug="$(basename -- "$(git rev-parse --show-toplevel)")"
  mem_need="${SG_MEM_NEED:-}"
  if [ -z "$mem_need" ]; then
    mem_need="$(python3 "$SCRIPT_DIR/lib/gate_mem_need.py" 2>/dev/null)" || mem_need=""
  fi
  mem_need="${mem_need:-6G}"
  exec "$HOSTQ" run --label "stronghold-gate $slug $arg" --weight 2 --mem-need "$mem_need" \
    -- "$SCRIPT_DIR/stronghold-gate.sh" run "$arg" --sha "$sha"
fi
exec python3 "$LIB" "$mode" "$arg" ${extra[@]+"${extra[@]}"}
