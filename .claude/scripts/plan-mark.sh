#!/usr/bin/env bash
#
# plan-mark.sh — stamp a plan step's start or finish with the real clock time (`**Started:**` / `**Done:**`).
#
# Usage:
#   plan-mark.sh <repo>/<plan> start|done <N>
#   plan-mark.sh <bucket>/<master> deployed|live-checked <N|6b>   (records a merged step's later state)
#   plan-mark.sh <repo>/<plan> box-check   (read-only: ticked gaps, bad markers, an invalid one_pr key; exit 8)
#   plan-mark.sh <repo>/<plan> one-pr   (read-only: JSON {state,reason,error}; exit 8 when invalid)
#   plan-mark.sh <repo>/<plan> after-merge-list   (read-only: `<box_id><TAB><text>` per unticked after-merge box)
#   plan-mark.sh <repo>/<plan> after-merge-done <box_id> --expect "<text prefix>" --result "<one line>"
#   plan-mark.sh <repo>/<plan> after-merge-leave [--reason "<one line>"]   (after-merge boxes: exit 4 unknown id/mismatch)
#
# Idempotent (first write wins); writes are locked (PLAN_MARK_LOCK) and atomic. Env: PLANS_DIR (test seam).
# Exit: 0 ok | 2 usage | 3 malformed existing stamp | 4 plan or step not found | 5 ambiguous plan name |
# 6 lock timeout or write error | 7 not merged yet (deployed/live-checked only) | 8 ticked gap or bad marker (box-check, done); invalid one_pr (box-check, one-pr). Full semantics: lib/plan_mark.py.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

exec python3 "$SCRIPT_DIR/lib/plan_mark.py" "$@"
