#!/usr/bin/env bash
#
# history-repair.sh — squash a stronghold branch's UNPUSHED commits onto their merge-base with the same
# final tree, so a secret-scan finding that only sits in intermediate history stops blocking a push.
#
# Usage:
#   history-repair.sh <worktree> --base <ref>            repair (e.g. --base origin/main)
#   history-repair.sh <worktree> --drop-backup <branch>  delete that branch's backup refs (after landing)
#
# Backup: refs/backup/history-repair/<branch>/<epoch> (local only, never pushed). Any failure after the
# reset restores the branch with `git reset --hard <backup>` and keeps the backup.
# Exit: 0 repaired (prints `HEAD <sha> backup <ref>`) | 2 usage | 3 refused (pushed commit, dirty tree,
# empty range) | 4 could not run or failed (branch restored) | 5 a secret-scan finding (value never shown)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac
exec python3 "$SCRIPT_DIR/lib/history_repair.py" "$@"
