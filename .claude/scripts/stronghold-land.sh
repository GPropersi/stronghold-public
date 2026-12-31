#!/usr/bin/env bash
#
# stronghold-land.sh — land a gated, reviewed stronghold branch on main and update the live tree in one
# locked step. Run the LIVE copy (~/code/.claude/scripts/stronghold-land.sh) with the cwd inside the
# branch's worktree: the cwd selects the checkout, the script's own location never does.
#
# Usage:
#   stronghold-land.sh land <branch> [--plan <repo>/<plan>]
#                                      checks the records, pushes to main, fast-forwards the live tree with the
#                                      chain watcher paused (tick and masters do nothing meanwhile); with --plan
#                                      it also re-checks the chain policy before the push and closes the plan's
#                                      issue after the landing
#   stronghold-land.sh revert          quick undo (run `make chain-off` first when the watcher is what broke):
#                                      one commit restoring every code path to its content before the newest
#                                      landing, landed through `land`; no new tests or review (the code was on main)
#   stronghold-land.sh recover         after a push whose live update (or landed record) failed: write the missing
#                                      landed record, update the live tree and resume chains
#
# State: ~/.local/state/stronghold/land.lock (shared with stronghold-sync.sh), ~/.local/state/stage-chain/landing,
# <git-common-dir>/stronghold-gate/landed-<gate_tree>-<sha7>.json (never overwritten), log /tmp/claude/stronghold-land-<sha7>.txt.
# Exit: 0 landed | 1 push refused | 2 usage | 3 precondition | 4 could not run (lock, fetch, hook, pass wait, push timeout)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

exec python3 "$SCRIPT_DIR/lib/stronghold_land.py" "$@"
