#!/usr/bin/env bash
#
# llama-cpp.sh — install, pin and smoke-test the prebuilt Vulkan llama.cpp, and fetch GGUF models, on a GPU host.
#
# Usage:
#   llama-cpp.sh install [--tag bNNNN]        download + sha256-verify + unpack the Vulkan build, prove it sees a GPU,
#                                             then (only then) repoint ~/.local/share/llama-cpp/current at it
#   llama-cpp.sh pull <hf-repo> <file.gguf>   download a model into ~/.cache/llama-models (resumable, sha256-checked)
#   llama-cpp.sh smoke <file.gguf> [CTX]      one short generation with every layer on the GPU; fails if it did not
#   llama-cpp.sh status                       installed tag, GPU devices, models, service state, VRAM
#
# Why Vulkan: CUDA 13 dropped Pascal (GTX 1080, sm_61) and the CUDA 12.8 prebuilt lists no device there
# (see misc/infra-notes.md, "example-host local-LLM"). Why a pinned tag: dependencies are exact-pinned; a bump
# is a deliberate `install --tag`, never "latest". Why on disk: /tmp is a RAM-backed tmpfs with a quota.
# Fail closed: a build that lists no GPU is deleted and `current` is left on the previous good tag.
# Every step logs to ~/.local/state/llama-cpp/llama-cpp.log ($LLAMA_CPP_LOG): UTC time, step, rc, duration, and the
# error text. Each network call has a timeout ($LLAMA_CPP_NET_TIMEOUT, 1800 s).
# Exit: 0 ok | 1 a step failed | 2 usage
set -euo pipefail
case "${1:-}" in
  -h|--help|"")
    sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

PINNED_TAG="b13713"
ROOT="${LLAMA_CPP_ROOT:-$HOME/.local/share/llama-cpp}"
MODELS="${LLAMA_MODELS_DIR:-$HOME/.cache/llama-models}"
LOG="${LLAMA_CPP_LOG:-$HOME/.local/state/llama-cpp/llama-cpp.log}"
NET_TIMEOUT="${LLAMA_CPP_NET_TIMEOUT:-1800}"
GITHUB_API="https://api.github.com/repos/ggml-org/llama.cpp/releases/tags"
GITHUB_DL="https://github.com/ggml-org/llama.cpp/releases/download"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$(dirname "$LOG")" "$ROOT" "$MODELS"
log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; echo "llama-cpp: $*" >&2; }
die() { log "error: $*"; exit 1; }

# step <name> <cmd...>: run a command, log rc + duration + the tail of its output on failure.
step() {
  local name="$1" start rc=0 out
  shift
  start=$(date +%s)
  out=$("$@" 2>&1) || rc=$?
  log "step=$name rc=$rc duration=$(( $(date +%s) - start ))s"
  if (( rc != 0 )); then
    log "step=$name output: $(printf '%s' "$out" | tail -n 5 | tr '\n' ' ')"
    return "$rc"
  fi
}

cmd_install() {
  local tag="$PINNED_TAG"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --tag) tag="$2"; shift 2 ;;
      *) echo "llama-cpp: unknown argument $1" >&2; exit 2 ;;
    esac
  done
  [[ "$tag" =~ ^b[0-9]+$ ]] || { echo "llama-cpp: --tag must look like b13713" >&2; exit 2; }
  local asset="llama-${tag}-bin-ubuntu-vulkan-x64.tar.gz" dest="$ROOT/$tag" work="$ROOT/.work-$tag"
  if [[ -x "$dest/llama-server" ]]; then
    log "tag=$tag already unpacked at $dest"
  else
    rm -rf "$work"; mkdir -p "$work"
    step "digest" timeout 60 curl -fsS --max-time 60 -o "$work/release.json" "$GITHUB_API/$tag" || die "release $tag not found"
    local want
    want=$(python3 -I - "$work/release.json" "$asset" <<'PY'
import json, sys
for a in json.load(open(sys.argv[1]))["assets"]:
    if a["name"] == sys.argv[2]:
        print(a.get("digest", "").removeprefix("sha256:"))
PY
)
    [[ "$want" =~ ^[0-9a-f]{64}$ ]] || die "no sha256 digest published for $asset"
    step "download" timeout "$NET_TIMEOUT" curl -fsSL --max-time "$NET_TIMEOUT" -o "$work/$asset" "$GITHUB_DL/$tag/$asset" || die "download of $asset failed"
    [[ "$(sha256sum "$work/$asset" | cut -d' ' -f1)" == "$want" ]] || die "sha256 mismatch for $asset (wanted $want)"
    mkdir -p "$work/unpack"
    step "unpack" tar -xzf "$work/$asset" -C "$work/unpack" --strip-components=1 || die "unpack failed"
    rm -rf "$dest"; mv "$work/unpack" "$dest"; rm -rf "$work"
  fi
  local devs
  devs=$(timeout 60 "$dest/llama-cli" --list-devices 2>&1 || true)
  log "devices: $(printf '%s' "$devs" | tr '\n' ' ')"
  if ! grep -qE 'Vulkan[0-9]+: .*(NVIDIA|GeForce)' <<<"$devs"; then
    rm -rf "$dest"
    die "build $tag lists no NVIDIA Vulkan device; removed it, 'current' unchanged (is the nvidia module loaded? run nvidia-smi)"
  fi
  ln -sfn "$dest" "$ROOT/current"
  log "current -> $dest"
}

cmd_pull() {
  [[ $# -eq 2 && "$2" == *.gguf && "$2" != */* ]] || { echo "usage: llama-cpp.sh pull <hf-repo> <file.gguf>" >&2; exit 2; }
  local repo="$1" file="$2" url out="$MODELS/$2" want
  url="https://huggingface.co/$repo/resolve/main/$file"
  [[ ! -e "$out" ]] || { log "model already present: $out"; return 0; }
  want=$(timeout 60 curl -sSIL --max-time 60 "$url" | awk 'tolower($1)=="x-linked-etag:"{gsub(/[\r"]/,"",$2); print $2}' | tail -n1)
  step "model-download" timeout "$NET_TIMEOUT" curl -fSL -C - --max-time "$NET_TIMEOUT" -o "$out.part" "$url" || die "download of $file failed (partial kept at $out.part, rerun to resume)"
  if [[ "$want" =~ ^[0-9a-f]{64}$ ]]; then
    [[ "$(sha256sum "$out.part" | cut -d' ' -f1)" == "$want" ]] || die "sha256 mismatch for $file; partial kept at $out.part"
  else
    log "warning: no sha256 published for $file, size only: $(stat -c %s "$out.part") bytes"
  fi
  mv "$out.part" "$out"
  log "model ready: $out ($(stat -c %s "$out") bytes)"
}

cmd_smoke() {
  [[ $# -ge 1 ]] || { echo "usage: llama-cpp.sh smoke <file.gguf> [CTX]" >&2; exit 2; }
  # Fail closed: on 2026-12-25 three 9B Vulkan loads with the default mmap each triggered a host-wide OOM (15:00, 15:10,
  # 15:33 PST) that killed other sessions' jobs: the NVIDIA driver pins several GB of host RAM to stage an mmap'd
  # upload, which no memory cgroup charges and MemAvailable/earlyoom do not see. `-lm none` below removes that burst,
  # but a load is still heavy, so it needs an explicit opt-in: LLAMA_CPP_ALLOW_LOAD=1 for that run only.
  [[ "${LLAMA_CPP_ALLOW_LOAD:-}" == "1" ]] || die "refusing to load a model without LLAMA_CPP_ALLOW_LOAD=1 (loads are heavy; see misc/infra-notes.md, 'example-host local-LLM')"
  local model="$MODELS/$1" ctx="${2:-4096}" out
  [[ -f "$model" ]] || die "no such model: $model"
  [[ -x "$ROOT/current/llama-cli" ]] || die "no llama.cpp installed; run: llama-cpp.sh install"
  out=$(mktemp "$ROOT/.smoke.XXXXXX")
  # 6 GiB host cap: loading a 9B Q4 (4.8 GiB of weights) was OOM-killed at 3 GiB, the 4B passed at 3 GiB.
  local start rc=0
  start=$(date +%s)
  # -lm none (no mmap) is mandatory: with the default mmap load the driver-pinned staging pushed swap +1.3 GB to full
  # (three host-wide OOMs); a plain read stayed flat, MemAvailable dipped about 0.9 GB for ~4 s (2026-12-25 samples).
  "$SCRIPTS/capped.sh" --mem 6G -- "$ROOT/current/llama-cli" -m "$model" -ngl 99 -c "$ctx" -n 24 -st -v -lm none \
    --device Vulkan0 -p "In one sentence, what is a GPU?" >"$out" 2>&1 || rc=$?
  log "step=smoke rc=$rc duration=$(( $(date +%s) - start ))s"
  (( rc == 0 )) || { tail -n 20 "$out" >&2; rm -f "$out"; die "smoke run failed"; }
  if ! grep -qE 'offloaded ([0-9]+)/\1 layers to GPU' "$out"; then
    tail -n 20 "$out" >&2; rm -f "$out"; die "smoke run did not offload every layer to the GPU"
  fi
  grep -E 'offloaded|Vulkan0 model buffer size = +[1-9]|t/s \|' "$out" >&2 || true
  rm -f "$out"
  log "smoke ok: $1 ctx=$ctx"
}

cmd_status() {
  echo "installed: $(readlink "$ROOT/current" 2>/dev/null || echo none) (pinned default: $PINNED_TAG)"
  [[ -x "$ROOT/current/llama-cli" ]] && timeout 60 "$ROOT/current/llama-cli" --list-devices 2>&1 | sed 's/^/  /'
  echo "models in $MODELS:"
  find "$MODELS" -maxdepth 1 -name '*.gguf*' -printf '  %s bytes  %f\n' 2>/dev/null
  echo "service: $(systemctl --user is-active llama-server.service 2>&1 || true)"
  nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total --format=csv,noheader 2>&1 | sed 's/^/gpu: /'
}

sub="$1"; shift
case "$sub" in
  install) cmd_install "$@" ;;
  pull) cmd_pull "$@" ;;
  smoke) cmd_smoke "$@" ;;
  status) cmd_status ;;
  *) echo "llama-cpp: unknown subcommand $sub" >&2; exit 2 ;;
esac
