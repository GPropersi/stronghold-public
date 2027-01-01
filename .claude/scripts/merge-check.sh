#!/usr/bin/env bash
#
# merge-check.sh — does a branch's unbuilt change still merge cleanly into the latest default branch? (read-only)
#
# Usage:
#   merge-check.sh <repo-dir> <branch> [<repo>/<plan>]
#   make merge-check REPO=<repo-dir> BRANCH=<branch> [PLAN=<repo>/<plan>]
#
# Stdout: `merge-check: clean <main_sha>` (exit 0) | `merge-check: conflict <main_sha>` plus one `conflict: <path>`
# line per file (exit 1). Other failures exit 2 with `merge-check: error: ...` on stderr. Decide from the stdout
# line, never from the exit code (make reports 2 for any failed recipe). With PLAN, parts the split manifest lists
# as merged are added to the comparison base, so lines a squash-merged part changed are not reported as a conflict.
# Never changes the working tree, HEAD, the index or a branch. Full semantics: lib/merge_check.py --help.
#
# Env: STRONGHOLD_DIR  override the stronghold root (test seam; default: this script's checkout)
#      PLANS_DIR       override the plans store (test seam)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

exec python3 "$SCRIPT_DIR/lib/merge_check.py" "$@"
