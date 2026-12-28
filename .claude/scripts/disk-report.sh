#!/usr/bin/env bash
#
# disk-report.sh — where this host's disk went and what is safe to reclaim.
#
# Usage:
#   disk-report.sh [--top N] [--root DIR]
#
# Read-only. Sections: filesystem + inodes, biggest dirs under --root (default $HOME), Docker usage,
# journald, per-repo worktrees / node_modules / caches, /tmp/claude scratch, used space this user cannot
# read, then cleanup candidates, largest first, with the command to run (never run here). Each external
# call has a timeout and logs its rc + duration to stderr when it fails or is slow, so a hang names its step.
# Exit: 0 ok | 2 bad argument
set -uo pipefail
case "${1:-}" in
  -h|--help) sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac

TOP=12
ROOT="$HOME"
while [ $# -gt 0 ]; do
  case "$1" in
    --top) TOP="${2:?--top needs a number}"; shift 2 ;;
    --root) ROOT="${2:?--root needs a directory}"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
CODE="${CODE_DIR:-$HOME/code}"

# step <label> <timeout-s> <cmd...>: run with a timeout, report rc/duration to stderr on failure or >5s.
step() {
  local label="$1" t="$2"; shift 2
  local s=$SECONDS rc=0
  timeout "$t" "$@" || rc=$?
  local d=$((SECONDS - s))
  if [ "$rc" -ne 0 ] || [ "$d" -gt 5 ]; then
    echo "[disk-report] $label: rc=$rc duration=${d}s$([ "$rc" -eq 124 ] && echo ' (timed out)')" >&2
  fi
}
# du exits 1 on any unreadable subdir, which is expected here, so its errors are dropped.
size_of() { timeout 120 du -sh "$1" 2>/dev/null | cut -f1; }
hdr() { printf '\n== %s ==\n' "$1"; }
# Every candidate starts with its size, which the final sort relies on.
CANDIDATES=()

hdr "Filesystems"
step df 20 df -h --output=source,size,used,avail,pcent,target -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs
hdr "Inodes"
step df-i 20 df -ih -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs

hdr "Largest dirs under $ROOT (depth 2, top $TOP)"
du -x -h --max-depth=2 "$ROOT" 2>/dev/null | sort -rh | head -n "$TOP"

hdr "Docker"
if command -v docker >/dev/null 2>&1; then
  step docker-df 60 docker system df
  # `docker system df` counts cache marked "shared" as not reclaimable; `buildx du` has the real figure.
  bx=$(step buildx-du 120 docker buildx du --verbose | tail -n 5)
  echo "Build cache per buildx (docker system df under-reports what is reclaimable):"
  printf '%s\n' "$bx" | grep -E '^(Reclaimable|Total):'
  echo "Build cache limits (it grows up to Max Used while free disk stays above Min Free):"
  step buildx-gc 20 docker buildx inspect default | grep -E 'Max Used|Min Free' | sort -u
  rec=$(printf '%s\n' "$bx" | awk '/^Reclaimable:/ {print $2}')
  [ -n "$rec" ] && CANDIDATES+=("$rec Docker build cache -> docker builder prune -a --filter until=48h (a size limit frees nothing, see infra-notes.md)")
  img=$(step docker-img 60 docker system df --format '{{.Type}} {{.Reclaimable}}' | awk '$1 == "Images" {print $2}')
  [ -n "$img" ] && CANDIDATES+=("$img Docker images with no container -> docker image prune -a (review first)")
else
  echo "docker not installed"
fi

hdr "journald"
command -v journalctl >/dev/null 2>&1 && step journal 20 journalctl --disk-usage

hdr "Worktrees (per sub-repo)"
for r in "$CODE"/*/; do
  name=$(basename "$r")
  wt="$r.claude/worktrees"
  [ -d "$r/.git" ] && [ -d "$wt" ] || continue
  n=$(find "$wt" -mindepth 1 -maxdepth 1 -type d | wc -l)
  sz=$(size_of "$wt")
  printf '%-28s %3s worktrees  %s\n' "$name" "$n" "${sz:-?}"
  [ "$n" -gt 0 ] && CANDIDATES+=("${sz:-0} $name, $n worktrees -> make wt-ls REPO=$name, then make wt-rm for merged branches")
done

hdr "node_modules / caches (top $TOP under $CODE)"
find "$CODE" -maxdepth 6 \( -name node_modules -o -name .venv -o -name __pycache__ -o -name .cache -o -name .next \) \
  -type d -prune -print0 2>/dev/null | xargs -0 -r du -sh 2>/dev/null | sort -rh | head -n "$TOP"

hdr "Scratch (shared across sessions: delete only your own files)"
du -sh /tmp/claude /tmp/claude-* 2>/dev/null | sort -rh | head -n 6

hdr "Other usual suspects"
du -sh "$HOME/.cache" "$HOME/.npm" "$HOME/.local/share/Trash" /var/cache/apt /var/log 2>/dev/null | sort -rh
for d in "$HOME/.cache/go-build:go clean -cache" "$HOME/.npm/_cacache:npm cache clean --force"; do
  p="${d%%:*}"
  [ -d "$p" ] && CANDIDATES+=("$(size_of "$p") regenerable cache $p -> ${d#*:}")
done

hdr "Used space on / not readable as $(id -un)"
used=$(df -B1 --output=used / | tail -n 1 | tr -d ' ')
seen=$(timeout 300 du -x -s -B1 / 2>/dev/null | cut -f1)
if [ -n "$seen" ]; then
  echo "$(numfmt --to=iec "$((used - seen))") of $(numfmt --to=iec "$used") (root-only dirs, mostly Docker data when Docker is installed)"
else
  echo "unknown: du of / failed or timed out"
fi

hdr "Cleanup candidates, largest first (not executed)"
if [ "${#CANDIDATES[@]}" -eq 0 ]; then
  echo "none found"
else
  # Docker prints "GB", du prints "G"; drop the B so sort -h ranks them together.
  printf '%s\n' "${CANDIDATES[@]}" | sed -E 's/^([0-9.]+[kKMGT]?)B/\1/' | sort -rh | nl -w2 -s'. '
fi
