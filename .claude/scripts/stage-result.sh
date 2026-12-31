#!/usr/bin/env bash
#
# stage-result.sh — write and validate the machine-checkable result record a workflow stage ends with.
#
# Usage:
#   stage-result.sh write --stage S --result R --plan <repo>/<plan> [--reason T] [--open-items N]
#       [--outcome clean|capped] [--passes N] [--user-accepted] [--pr N] [--part P] [--handoff F]
#       [--round N] [--rerun-of RUN_ID] [--signature T] [--since EPOCH] [--wait ui-push]
#       [--ui-change yes|no|unsure] [--ui-reason T] [--screenshots captured|not-ui|missing:R|reused:W]
#       [--question T] [--done-items N] [--left-items N] [--checked-at SHA40]      (after-merge only)
#       [--retry outside-check|low-memory|lock-busy]      (blocked only: a cause that can clear by itself)
#   after-merge shapes:
#     write --stage after-merge --result ready --plan <repo>/<plan> --pr N --checked-at SHA40
#     write --stage after-merge --result needs-user --plan <repo>/<plan> --pr N --checked-at SHA40 --reason "<one line>"
#         --question "<text>" --done-items D --left-items L --open-items L
#     write --stage after-merge --result blocked --plan <repo>/<plan> --reason "<failed check, one line>" [--pr N] [--checked-at SHA40]
#   stage-result.sh check <repo>/<plan> --stage S [--session ID] [--after EPOCH] [--json]
#   stage-result.sh rerun-basis <repo>/<plan> --pr N
#
# `rerun-basis` tells a fixer whether its rerun-only record may skip the UI fields: prints `exempt` (exit 0) or
# `needs-ui` (exit 1, judge the PR's diff and pass them); exit 6 = the PR or plan cannot be read (treat as needs-ui).

# `write` verifies every claim against real evidence and prints the record path. A failed check downgrades
# the record to `blocked` (path on stdout, reason on stderr). `check` picks the newest record of that stage
# and says whether it is valid, current and a continuing result. Records live under
# ~/.local/state/stage-chain/results/<repo>/<plan>/<epoch>-<stage>-<record-id>.json (0600, never edited).
# Full contract: plans/stronghold/open/skill-stage-chaining/skill-stage-chaining.md, "Result record".
#
# A stronghold run-plan `ready` needs <plan-dir>/reviews/<plan>-final-review.md (one `Verdict: CLEAN` line, and
# the changed files as "- `path`" bullets under "## Files changed"), those files on origin/main, and the UI fields.
#
# Env: STRONGHOLD_DIR / PLANS_DIR  override the stronghold root / plans dir (test seams)
#      STAGE_CHAIN_STATE_DIR, STAGE_CHAIN_NOW, STAGE_RESULT_GH  honored only with STAGE_CHAIN_TEST=1 and a scratch STAGE_CHAIN_STATE_DIR
# Exit write: 0 written | 2 usage | 4 plan not found | 6 write failure | 7 written but downgraded to blocked
# Exit check: 0 valid and current | 1 valid, not a continuing result | 3 stale | 4 missing | 5 malformed
# Exit rerun-basis: 0 exempt | 1 needs-ui | 2 usage | 6 unreadable
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${1:-}" in
  -h|--help)
    sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

exec python3 "$SCRIPT_DIR/lib/stage_result.py" "$@"
