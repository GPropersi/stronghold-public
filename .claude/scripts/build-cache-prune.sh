#!/usr/bin/env bash
#
# build-cache-prune.sh — drop Docker build cache records older than a cutoff (daily from the guard crontab).
#
# Usage:
#   build-cache-prune.sh [--until H] [--dry-run]
#
#   --until     keep records used in the last H hours (default 72, or $BUILD_CACHE_PRUNE_UNTIL)
#   --dry-run   log the cache size only, prune nothing (the tmp-sweep logs what it would delete)
#
# Why age and not size: on example-host the cache reached 580 GB of 915 GB (2026-12-24) and
# `--max-used-space` freed 0 B, because the size accounting skips records marked "shared"; `--filter until=`
# is the only form that worked (see misc/infra-notes.md, "Docker build cache"). Images, containers and volumes
# are never touched, and a record in use by a running build is never pruned.
# Every run logs to ~/.local/state/hostq/cache-prune.log ($BUILD_CACHE_PRUNE_LOG): UTC start, cache size
# before and after, the freed total docker reports, rc and duration. The prune has a timeout
# ($BUILD_CACHE_PRUNE_TIMEOUT, 1800 s) and runs at nice 19 / idle IO class.
# Before the docker check it also runs the hostq-tmp sweep: regular files and symlinks older than
# $BUILD_CACHE_PRUNE_TMP_DAYS (default 7, integer >= 1) under $HOSTQ_CACHE_ROOT (default ~/.cache/hostq-tmp), plus
# empty directories (depth >= 2, own mtime also older) left behind. Never the root or a kind dir, never follows
# symlinks (find -P -xdev). A root that is empty, relative, `/`, $HOME or not named hostq-tmp is refused
# (`tmp-sweep refused root=`, counted as a failure); a missing root is a logged skip. Log lines:
# `tmp-sweep start root= days= dry_run=` and `tmp-sweep end rc= duration= deleted= freed_kb=`; --dry-run logs the
# would-delete count/size and up to 20 `tmp-sweep would-delete <path>` lines. A sweep failure does not stop the
# docker prune. The --dry-run end line and the docker-absent skip line end with `sweep_rc=<0|1>`.
# Exit: 0 ok (docker absent counts as ok) | 1 the prune or the tmp-sweep failed or was refused | 2 bad argument
set -euo pipefail
case "${1:-}" in
  -h|--help)
    sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

UNTIL="${BUILD_CACHE_PRUNE_UNTIL:-72}"
DRY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --until) UNTIL="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    *) echo "build-cache-prune: unknown argument $1" >&2; exit 2 ;;
  esac
done
[[ "$UNTIL" =~ ^[0-9]+$ && "$UNTIL" -ge 24 ]] || { echo "build-cache-prune: --until must be a whole number of hours >= 24" >&2; exit 2; }
TMP_DAYS="${BUILD_CACHE_PRUNE_TMP_DAYS:-7}"
[[ "$TMP_DAYS" =~ ^[0-9]+$ && "$TMP_DAYS" -ge 1 ]] || { echo "build-cache-prune: BUILD_CACHE_PRUNE_TMP_DAYS must be a whole number of days >= 1" >&2; exit 2; }

LOG="${BUILD_CACHE_PRUNE_LOG:-$HOME/.local/state/hostq/cache-prune.log}"
TIMEOUT="${BUILD_CACHE_PRUNE_TIMEOUT:-1800}"
mkdir -p "$(dirname "$LOG")"
log() { printf '%s epoch=%s %s\n' "$(date -u +%FT%TZ)" "$(date +%s)" "$*" >>"$LOG"; }
cache_size() { timeout 60 docker system df --format '{{.Type}} {{.Size}}' 2>&1 | awk '/^Build Cache /{print $3; f=1} END{if(!f) print "unknown"}'; }

# tmp-sweep: age out ~/.cache/hostq-tmp (see header). Sets sweep_rc (0 ok or skipped, 1 refused or failed).
sweep_rc=0
tmp_sweep() {
  local root="${HOSTQ_CACHE_ROOT-$HOME/.cache/hostq-tmp}"
  if [[ -z "$root" || "$root" != /* || "${root%/}" == "" || "${root%/}" == "${HOME%/}" \
        || "$root" == */../* || "$root" == */.. || "$(basename "$root")" != hostq-tmp ]]; then
    log "tmp-sweep refused root=$root"; sweep_rc=1; return 0
  fi
  root="${root%/}"
  if [[ ! -d "$root" ]]; then log "tmp-sweep skip: no $root"; return 0; fi
  local t0 mins out line kb path pass frc rc=0 deleted=0 freed=0 shown=0 errs=""
  t0=$(date +%s); mins=$(( TMP_DAYS * 1440 ))
  log "tmp-sweep start root=$root days=$TMP_DAYS dry_run=$DRY"
  for pass in files dirs; do
    local -a sel act=()
    if [[ "$pass" == files ]]; then sel=( \( -type f -o -type l \) ); else sel=( -type d -empty ); fi
    (( DRY )) || act=( -delete )
    frc=0
    # files first, dirs second: the dir pass stats afresh, so a dir this run just emptied (fresh mtime) is kept
    out=$(timeout "$TIMEOUT" nice -n 19 ionice -c3 find -P "$root" -xdev -mindepth 2 "${sel[@]}" -mmin "+$mins" -printf '%k %p\n' "${act[@]}" 2>&1) || frc=$?
    (( frc == 0 )) || rc=1
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      if [[ "$line" =~ ^([0-9]+)\ (/.*)$ ]]; then
        kb="${BASH_REMATCH[1]}"; path="${BASH_REMATCH[2]}"
        deleted=$(( deleted + 1 )); freed=$(( freed + kb ))
        if (( DRY && shown < 20 )); then log "tmp-sweep would-delete $path"; shown=$(( shown + 1 )); fi
      else
        errs+="$line "
      fi
    done <<<"$out"
    (( frc != 124 )) || errs+="(timed out after ${TIMEOUT}s) "
  done
  [[ -z "$errs" ]] || log "tmp-sweep error: ${errs: -300}"
  sweep_rc=$rc
  log "tmp-sweep end rc=$rc duration=$(( $(date +%s) - t0 ))s deleted=$deleted freed_kb=$freed"
}
tmp_sweep

if ! command -v docker >/dev/null 2>&1; then
  log "skip: no docker on this host sweep_rc=$sweep_rc"; exit "$sweep_rc"
fi
start=$(date +%s)
before=$(cache_size)
log "start until=${UNTIL}h dry_run=$DRY cache=$before"
if (( DRY )); then
  log "end rc=0 duration=$(( $(date +%s) - start ))s (dry run) sweep_rc=$sweep_rc"; exit "$sweep_rc"
fi

rc=0
out=$(timeout "$TIMEOUT" nice -n 19 ionice -c3 docker builder prune -a -f --filter "until=${UNTIL}h" 2>&1) || rc=$?
freed=$(printf '%s\n' "$out" | awk -F'[:[:space:]]+' '/^Total:/{print $2}')
(( rc == 0 )) || log "error: $(printf '%s' "$out" | tail -n 3 | tr '\n' ' ')$( (( rc == 124 )) && echo "(timed out after ${TIMEOUT}s)")"
log "end rc=$rc duration=$(( $(date +%s) - start ))s freed=${freed:-0B} cache_before=$before cache_after=$(cache_size)"
(( rc == 0 && sweep_rc == 0 )) || exit 1
