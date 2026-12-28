#!/usr/bin/env bash
#
# llama-serve-start.sh — start llama-server detached and return once it is loaded (for llama-server.service).
#
# Runs INSIDE `hostq.sh run --inline --exclusive --mem-need 6G` (see misc/systemd/llama-server.service): the model
# load is the dangerous part (the NVIDIA driver pins host RAM for the upload, outside every memory limit), so the
# queue is held exclusively only until /health answers, then this script exits 0 and releases it while the server
# keeps running in the unit's cgroup. Use with Type=forking + PIDFile.
#
# Environment (set by the unit): LLAMA_MODEL (file in ~/.cache/llama-models), LLAMA_CTX, LLAMA_PORT, LLAMA_PIDFILE,
# LLAMA_HEALTH_TIMEOUT (seconds, default 180).
# Always passes `--load-mode none` (no mmap): the mmap load caused three host-wide OOMs on 2026-12-25.
# Fail closed: no GPU device or no model file -> exit 1 before anything loads; a server that has not answered
# /health within the timeout is killed and the script exits 1. Logs UTC start/end, rc and duration to the journal.
# Exit: 0 server is up | 1 failed (reason on stderr) | 2 bad environment
set -euo pipefail
case "${1:-}" in
  -h|--help)
    sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

ROOT="${LLAMA_CPP_ROOT:-$HOME/.local/share/llama-cpp}"
MODEL="$HOME/.cache/llama-models/${LLAMA_MODEL:?LLAMA_MODEL is not set}"
CTX="${LLAMA_CTX:?LLAMA_CTX is not set}"
PORT="${LLAMA_PORT:?LLAMA_PORT is not set}"
PIDFILE="${LLAMA_PIDFILE:?LLAMA_PIDFILE is not set}"
TIMEOUT="${LLAMA_HEALTH_TIMEOUT:-180}"
[[ "$PORT" =~ ^[0-9]+$ && "$CTX" =~ ^[0-9]+$ && "$TIMEOUT" =~ ^[0-9]+$ ]] || { echo "llama-serve-start: PORT, CTX and TIMEOUT must be numbers" >&2; exit 2; }
[[ "$LLAMA_MODEL" != */* ]] || { echo "llama-serve-start: LLAMA_MODEL must be a bare file name" >&2; exit 2; }

log() { printf '%s llama-serve-start: %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
start=$(date +%s)
[[ -f "$MODEL" ]] || { log "error: no such model $MODEL"; exit 1; }
[[ -x "$ROOT/current/llama-server" ]] || { log "error: no llama.cpp at $ROOT/current (run: make llama-install)"; exit 1; }
if ! timeout 60 "$ROOT/current/llama-cli" --list-devices 2>&1 | grep -qE 'Vulkan0: .*(NVIDIA|GeForce)'; then
  log "error: Vulkan0 NVIDIA device not found (is the nvidia module loaded? run nvidia-smi); refusing to start"
  exit 1
fi

log "start model=$LLAMA_MODEL ctx=$CTX port=$PORT (loopback only, load-mode none)"
# setsid detaches the server from this wrapper so it survives hostq releasing the queue; it stays in the unit's cgroup.
setsid "$ROOT/current/llama-server" --host 127.0.0.1 --port "$PORT" --model "$MODEL" --device Vulkan0 \
  --load-mode none --n-gpu-layers 99 --ctx-size "$CTX" --parallel 1 --alias local </dev/null &
pid=$!
echo "$pid" >"$PIDFILE"

deadline=$(( $(date +%s) + TIMEOUT ))
while (( $(date +%s) < deadline )); do
  if ! kill -0 "$pid" 2>/dev/null; then
    log "error: server exited during load after $(( $(date +%s) - start ))s"; rm -f "$PIDFILE"; exit 1
  fi
  if [[ "$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" || true)" == "200" ]]; then
    log "end rc=0 duration=$(( $(date +%s) - start ))s pid=$pid"
    exit 0
  fi
  sleep 1
done
log "error: /health not ready within ${TIMEOUT}s; killing pid $pid"
kill "$pid" 2>/dev/null || true
rm -f "$PIDFILE"
exit 1
