#!/usr/bin/env bash
# PreToolUse hook (matcher: Edit|Write|MultiEdit|NotebookEdit): refuse a write to stronghold CODE in the live tree
# (~/code, $CLAUDE_PROJECT_DIR). Code is built in a stronghold worktree (`make wt-new REPO=stronghold
# BRANCH=stronghold/<topic>`) and lands through stronghold-land.sh; only docs (plans, changelog, misc
# notes, root *.md), git-ignored paths, test/, .claude/settings.local.json, worktrees and sub-repos are
# written directly in the live tree.
#
# All parsing lives in lib/stronghold_live_edit.py (reads the payload on stdin and prints the deny JSON):
# paths are judged on their real path (a symlink into the live tree is judged by its target), an
# unparsable payload is denied only when its raw text names a path under the live tree, and a failing
# `git check-ignore` denies. Without python3 the hook cannot judge, so it denies a payload whose text
# names a path under the live tree outside .claude/worktrees/ (fail closed).
set -u

input="$(cat)"
root="${CLAUDE_PROJECT_DIR:-}"
if [ -z "$root" ]; then
  # Unset variable: default to the checkout this hook lives in (as stronghold_live_edit.live_root() does).
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fi

lib="$(dirname "${BASH_SOURCE[0]}")/../scripts/lib/stronghold_live_edit.py"
if command -v python3 >/dev/null 2>&1 && [ -f "$lib" ]; then
  out="$(printf '%s' "$input" | python3 "$lib")" && rc=0 || rc=$?
  if [ "$rc" -eq 0 ]; then
    [ -n "$out" ] && printf '%s\n' "$out"
    exit 0
  fi
  # The core crashed: fall through to the text match below (fail closed).
fi

if [ -n "$root" ]; then
  stripped="${input//"$root/.claude/worktrees/"/}"
  case "$stripped" in
    *"$root/"*)
      printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"stronghold code standards: python3 is missing or failed, so a write naming a path in the live tree cannot be judged and is refused. stronghold code is built in a worktree: `make wt-new REPO=stronghold BRANCH=stronghold/<topic>`"}}'
      ;;
  esac
fi
exit 0
