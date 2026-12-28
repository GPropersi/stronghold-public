#!/usr/bin/env bash
# Move already-running Claude sessions into claude.slice without restarting them.
#
#   claude-slice-adopt.sh            dry run: which panes would move, with their PIDs
#   claude-slice-adopt.sh --apply    move them
#
# For every tmux pane whose foreground command is `claude` and whose processes still sit in a tmux-spawn-*.scope,
# it asks the user manager (StartTransientUnit, the call `systemd-run --scope` makes) to create
# claude.slice/claude-<window>-<ns>.scope holding every PID of that pane's scope (the pane's zsh, claude, its MCP
# servers). Nothing is signalled or restarted. Pages already charged stay with the old cgroup (they reparent to
# user@.service when it empties); new allocations charge claude.slice, so the protection grows in as sessions run.
# The name is claude-*, never run-*: the leak watcher and hostq's sweep read run-*.scope as queued work.
# No root. Idempotent: a pane already in claude.slice is skipped. Every line logs UTC.
set -euo pipefail

APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1
UMGR="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service"

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }

[[ -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/claude.slice" ]] \
  || { log "ERROR: claude.slice is not installed (make -C ~/code host-guard)"; exit 1; }

moved=0 skipped=0 failed=0
while read -r win pane_pid cmd; do
  [[ "$cmd" == claude ]] || continue
  cg=$(cut -d: -f3- "/proc/$pane_pid/cgroup" 2>/dev/null) || { log "skip $win: pane pid $pane_pid is gone"; continue; }
  if [[ "$cg" != */tmux-spawn-*.scope ]]; then
    log "skip $win: already in ${cg#*user@*.service/}"; skipped=$((skipped + 1)); continue
  fi
  mapfile -t pids < "$UMGR/${cg##*/}/cgroup.procs"
  [[ ${#pids[@]} -gt 0 ]] || { log "skip $win: ${cg##*/} has no processes"; continue; }
  safe="${win//[^A-Za-z0-9_]/_}"
  unit="claude-${safe:-sh}-$(date +%s%N).scope"
  if (( ! APPLY )); then
    log "would move $win (${cg##*/}, ${#pids[@]} pids: ${pids[*]}) -> claude.slice/$unit"; continue
  fi
  # A PID that exits between the read and the call (a session's short-lived shell command) fails the whole call
  # with "No such process", so re-read the scope right before each of up to 5 attempts. A process forked after the
  # read stays behind in the old scope; claude's later children inherit the new one.
  ok=0 err=""
  for attempt in 1 2 3 4 5; do
    mapfile -t pids < "$UMGR/${cg##*/}/cgroup.procs"
    if err=$(timeout 20 busctl --user call org.freedesktop.systemd1 /org/freedesktop/systemd1 \
        org.freedesktop.systemd1.Manager StartTransientUnit 'ssa(sv)a(sa(sv))' "$unit" fail 3 \
        PIDs au "${#pids[@]}" "${pids[@]}" Slice s claude.slice Description s "Claude session $win (adopted)" 0 \
        2>&1 >/dev/null); then
      ok=1; break
    fi
    [[ "$err" == *"No such process"* ]] || break
  done
  if (( ok )); then
    log "moved $win (${#pids[@]} pids, attempt $attempt) -> claude.slice/$unit"; moved=$((moved + 1))
  else
    log "FAILED $win after $attempt attempt(s): ${err:-unknown} (the pane is unchanged)"; failed=$((failed + 1))
  fi
done < <(tmux list-panes -a -F '#{window_name} #{pane_pid} #{pane_current_command}')

log "done: moved=$moved skipped=$skipped failed=$failed$( (( APPLY )) || echo ' (dry run; --apply to move)')"
(( failed == 0 ))
