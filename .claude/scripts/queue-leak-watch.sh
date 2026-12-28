#!/usr/bin/env bash
# queue-leak-watch.sh — find heavy work that skipped the hostq queue (see lib/queue_leak_watch.py for the rules).
#
#   queue-leak-watch.sh scan                     one pass; cron runs it every minute, records to leaks.jsonl
#   queue-leak-watch.sh report [--hours H] [--json]   leaks of the last H hours (default 24)
#
# Scheduled by user crontab (cron, not a systemd user timer: user units lack the docker group; same reason as
# stack-reap.sh, misc/infra-notes.md):
#   * * * * * ~/code/.claude/scripts/queue-leak-watch.sh scan
set -u
exec nice -n 10 python3 "$(dirname "${BASH_SOURCE[0]}")/lib/queue_leak_watch.py" "$@"
