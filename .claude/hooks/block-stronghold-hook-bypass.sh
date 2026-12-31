#!/usr/bin/env bash
# PreToolUse(Bash) hook: inside a stronghold checkout, refuse the commands that would skip or move the git
# pre-push hook that enforces the stronghold push rule: `git push --no-verify`, `git -c core.hooksPath=...`,
# every `git config` write of core.hooksPath (or an edit / removal of the core section), and GIT_ env prefixes
# that change the hooks path. Reads of core.hooksPath stay allowed; `make githooks` is the sanctioned writer.
#
# All parsing lives in lib/stronghold_hook_bypass.py (reads the payload on stdin and prints the deny JSON).
# Without python3 it cannot judge, so it denies a command whose text names --no-verify or hooksPath next to git.
set -u

input="$(cat)"

# Fast path: shell quoting can hide any keyword, so only the absence of `git` (or a GIT_ name) is skipped.
case "${input,,}" in
  *git*) ;;
  *) exit 0 ;;
esac

lib="$(dirname "${BASH_SOURCE[0]}")/../scripts/lib/stronghold_hook_bypass.py"
if command -v python3 >/dev/null 2>&1 && [ -f "$lib" ]; then
  out="$(printf '%s' "$input" | python3 "$lib")" && rc=0 || rc=$?
  if [ "$rc" -eq 0 ]; then
    [ -n "$out" ] && printf '%s\n' "$out"
    exit 0
  fi
  # The core crashed: fall through to the text match below (fail closed).
fi

if printf '%s' "$input" | grep -qiE 'git.*(--no-verify|hookspath|live_root)'; then
  printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"stronghold pre-push rule: python3 is missing, so a command naming --no-verify or hooksPath cannot be judged and is refused."}}'
fi
exit 0
