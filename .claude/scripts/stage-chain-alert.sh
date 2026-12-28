#!/usr/bin/env bash
#
# stage-chain-alert.sh: send ONE Discord message for the stage chain. The message body comes on stdin (never argv).
#
# Usage:  printf '%s' "<message>" | stage-chain-alert.sh
#
# The webhook URL is the first line of ~/.config/stage-chain/webhook (0600; the chain's own file, no other webhook is
# ever read). STAGE_CHAIN_WEBHOOK_FILE overrides the path (the Python caller passes the config dir's file). The URL
# travels on curl's stdin config only: never argv, never a log line. Characters outside A-Za-z0-9 .,:;_/=()[]+~- are
# removed from the message (so no `@` mention can survive) and the post asks Discord to parse no mentions at all.
#
# Exit: 0 delivered | 1 not delivered (curl failed or timed out, webhook file group/other accessible, URL not https;
#   the reason is on stderr) | 2 usage (arguments given, or an empty message) | 3 no webhook file or it is empty
#   (alerts are not set up)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$#" -gt 0 ]; then
  case "$1" in
    -h | --help)
      sed -n '2,/^set /{/^set /!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
  esac
  echo "stage-chain-alert: the message is read from stdin, not from arguments" >&2
  exit 2
fi

log() { printf '%s stage-chain-alert: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

# shellcheck source=lib/drift-alerts.sh
. "$SCRIPT_DIR/lib/drift-alerts.sh"

# The four settings lib/drift-alerts.sh reads (exported only so shellcheck sees them used; the file path is not a secret).
export WEBHOOK_FILE="${STAGE_CHAIN_WEBHOOK_FILE:-$HOME/.config/stage-chain/webhook}"
export TIMEOUT_S=15
export DRIFT_PREFIX="[stage-chain]"
export WEBHOOK_NO_MENTIONS=1

message=$(head -c 3000)
if [ -z "${message//[$' \t\r\n']/}" ]; then
  log "empty message, nothing sent"
  exit 2
fi
if ! webhook_enabled; then
  log "no webhook file at the configured path (or it is empty): alerts are not set up"
  exit 3
fi
if post_webhook "$message"; then
  exit 0
fi
exit 1
