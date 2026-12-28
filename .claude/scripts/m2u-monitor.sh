#!/usr/bin/env bash
# m2u-monitor.sh: stronghold-side monitor for giovanni-mbookair; Claude runs it in the background and watches its output
#
# Plan: plans/stronghold/open/mbookair-ubuntu-conversion (Step 6; Design contracts: "Outside watchers" and "State files").
# Every 60 s it polls two independent paths, each under `timeout 30`:
#   path A  `tailscale ssh owner@giovanni-mbookair` (the laptop's watch.log last line and the guard.state action keys)
#   path B  `ssh pdxrpi0` reading the newest line of /var/log/m2u-lanwatch/lanwatch.jsonl written by m2u-lanwatch there
# It prints one line only on a CHANGE (path A up/down, LAN state, boot id, the watch/guard summary, the watcher going stale or
# fresh again, the lanwatch.state write failing or recovering); a steady state prints nothing. The first cycle prints one
# `initial:` line. A watcher line older than 180 s prints "watcher stale".
# It also copies the newest lanwatch line to the laptop over path A as /run/m2u/lanwatch.state (owner 0644; `state=`,
# `boot_id=`, `epoch=` where epoch= is the jsonl line's OWN epoch, never the write time) for the gate to read. The write is a temp
# file plus mv on the laptop and only completes with all three lines present; an unreadable or empty newest line writes nothing, and
# a failed write leaves the old file untouched, so it goes stale and the gate (150 s limit) reads it red.
# Usage: m2u-monitor.sh [--once]      (--once: one cycle and exit; the cross-cycle memory lives in the state dir either way)
# Env overrides (tests only): M2UM_STATE_DIR M2UM_NOW M2UM_INTERVAL M2UM_TIMEOUT M2UM_MAX_CYCLES; honoured only with M2UM_TEST=1.
# Exit: 0 ok | 2 usage

set -uo pipefail
export LC_ALL=C
umask 077

if [ "${M2UM_TEST:-}" != 1 ]; then
  _stray="$(compgen -e | grep -E '^M2UM_' | grep -vxE 'M2UM_TEST' | tr '\n' ' ' || true)"
  if [ -n "$_stray" ]; then
    printf 'm2u-monitor: refusing: test-only override variable(s) set without M2UM_TEST=1: %s\n' "$_stray" >&2
    exit 2
  fi
  unset _stray
fi

LAPTOP="owner@giovanni-mbookair"
PI="pdxrpi0"
STATE_DIR="${M2UM_STATE_DIR:-/tmp/claude/m2u-monitor-state}"
INTERVAL="${M2UM_INTERVAL:-60}"
T_CALL="${M2UM_TIMEOUT:-30}"
MAX_CYCLES="${M2UM_MAX_CYCLES:-0}"
STALE_S=180
LAST="$STATE_DIR/last.env"

REMOTE_A='tail -n 1 /var/log/m2u/watch.log 2>/dev/null | sed "s/^/watch: /"; grep -h -E "^(mode|last_action|last_ladder)=" /var/log/m2u/guard.state 2>/dev/null | sed "s/^/guard: /"; true'
REMOTE_B='tail -n 1 /var/log/m2u-lanwatch/lanwatch.jsonl'
# runs on the laptop as owner: stdin is the 3-line file; it is written only when all three lines arrived
# /run/m2u is not ours to create files in (root's dir, or owner's with only the tmpfiles-made lanwatch.state guaranteed), so the
# line is validated in a private mktemp file and then written IN PLACE into the existing owner-owned lanwatch.state; a missing or
# unwritable file is a failure (write=fail), never created here. It never replaces a newer epoch with an older one (a late write
# after a local timeout), and always removes its temp file. A torn in-place write reads as unparsable on the gate, which fails closed.
REMOTE_WRITE='f=/run/m2u/lanwatch.state; [ -f "$f" ] && [ -w "$f" ] || exit 1; t="$(mktemp)" || exit 1; trap "rm -f \"$t\"" EXIT; cat > "$t" && [ "$(wc -l < "$t")" = 3 ] || exit 1; o="$(sed -n "s/^epoch=//p" "$f" 2>/dev/null)"; case "$o" in ""|*[!0-9]*) o=0;; esac; e="$(sed -n "s/^epoch=//p" "$t")"; if [ "$e" -ge "$o" ]; then cat "$t" > "$f"; fi'

now() { if [ "${M2UM_TEST:-}" = 1 ] && [ -n "${M2UM_NOW:-}" ]; then printf '%s' "$M2UM_NOW"; else date +%s; fi; }
is_uint() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; esac; }
clean() { printf '%s' "$1" | tr -cd 'A-Za-z0-9 ._:=,/()+-' | cut -c1-200; }
say() { printf '[%s] %s\n' "$(date -u -d "@$(now)" +%H:%M:%SZ)" "$*"; }
err() { printf 'm2u-monitor: %s\n' "$*" >&2; }

MODE=loop
case "${1:-}" in
  '') ;;
  --once) MODE=once ;;
  *) err "usage: m2u-monitor.sh [--once]"; exit 2 ;;
esac
[ "$#" -le 1 ] || { err "usage: m2u-monitor.sh [--once]"; exit 2; }
for _n in "$INTERVAL" "$T_CALL" "$MAX_CYCLES"; do is_uint "$_n" || { err "numeric override is not a number"; exit 2; }; done
mkdir -p "$STATE_DIR" || { err "cannot create $STATE_DIR"; exit 2; }
# one monitor per state dir: two would race on last.env and both write lanwatch.state
exec 8>"$STATE_DIR/.lock"
flock -n 8 || { err "another m2u-monitor already holds $STATE_DIR"; exit 3; }

declare -A PREV=()
load_prev() {
  local line
  PREV=()
  [ -r "$LAST" ] || return 1
  while IFS= read -r line; do
    [[ "$line" =~ ^([a-z_]+)=(.*)$ ]] && PREV["${BASH_REMATCH[1]}"]="${BASH_REMATCH[2]}"
  done <"$LAST"
  return 0
}

jfield() { # <json line> <key>: a simple string or number field from a line written by m2u-lanwatch
  if [[ "$1" =~ \"$2\":\"([^\"]*)\" ]]; then printf '%s' "${BASH_REMATCH[1]}"; return 0; fi
  if [[ "$1" =~ \"$2\":([0-9]+) ]]; then printf '%s' "${BASH_REMATCH[1]}"; return 0; fi
  return 1
}

cycle() {
  local n out rc pa="down" watch="" guard="" line lan="unreadable" lreason="" lboot="" lepoch="" stale=0 wrote="na" sig first=0 skew=0 full wsig pf stuck
  local -A cur=()
  local t0=$SECONDS lw_out lw_rc
  n="$(now)"
  load_prev || first=1

  # path A
  out="$(timeout -k 5 "$T_CALL" tailscale ssh "$LAPTOP" "$REMOTE_A" </dev/null 2>/dev/null)"
  rc=$?
  if [ "$rc" -eq 0 ]; then
    pa=up
    while IFS= read -r line; do
      case "$line" in
        "watch: "*) watch="$(clean "${line#watch: }")" ;;
        "guard: "*) guard+="$(clean "${line#guard: }") " ;;
      esac
    done <<<"$out"
  fi

  # path B via the Pi
  lw_out="$(timeout -k 5 "$T_CALL" ssh -n -o BatchMode=yes -o ConnectTimeout=10 "$PI" "$REMOTE_B" 2>/dev/null </dev/null)"
  lw_rc=$?
  line="$(printf '%s\n' "$lw_out" | tail -n 1)"
  # only a complete object in lanwatch's own key order is parsed; every text field is validated, never echoed raw
  if [ "$lw_rc" -eq 0 ] && [[ "$line" == '{"ts":'*'}' ]]; then
    lan="$(jfield "$line" state || true)"
    lepoch="$(jfield "$line" epoch || true)"
    lboot="$(jfield "$line" boot_id || true)"
    lreason="$(jfield "$line" reason || true)"
    case "$lan" in up | degraded | down | unknown) ;; *) lan=unreadable ;; esac
    [[ "$lepoch" =~ ^[1-9][0-9]{0,11}$ ]] || { lan=unreadable; lepoch=""; }
    [[ "$lboot" =~ ^[0-9a-f-]{8,64}$ ]] || lboot=""
    [[ "$lreason" =~ ^[a-z0-9-]{1,40}$ ]] || lreason="unparsed"
    # an epoch ahead of this clock would look fresh for as long as the skew lasts: unreadable, and say so
    if [ "$lan" != unreadable ] && [ "$lepoch" -gt $((n + 60)) ]; then lan=unreadable; lepoch=""; skew=1; fi
  fi
  if [ "$lan" != unreadable ] && [ $((n - lepoch)) -gt "$STALE_S" ]; then stale=1; fi
  # an unreadable line says nothing about staleness: keep the previous verdict instead of faking "fresh again"
  if [ "$lan" = unreadable ]; then stale="${PREV[stale]:-0}"; fi

  # lanwatch.state on the laptop over path A (only from a parsed line, only when path A answered this cycle)
  if [ "$pa" = up ] && [ "$lan" != unreadable ] && [ "$lan" != unknown ]; then
    if printf 'state=%s\nboot_id=%s\nepoch=%s\n' "$lan" "${lboot:-none}" "$lepoch" |
      timeout -k 5 "$T_CALL" tailscale ssh "$LAPTOP" "$REMOTE_WRITE" >/dev/null 2>&1; then wrote=ok; else wrote=fail; fi
  fi

  # changes
  cur[pa]="$pa"
  cur[lan]="$lan"
  cur[boot]="${lboot:-none}"
  cur[stale]="$stale"
  cur[write]="$wrote"
  cur[reason]="${lreason:-none}"
  # alerts stuck in the Pi's queue (webhook down, file mode wrong): the watcher is alive but nobody is being told
  pf="$(jfield "$line" post_fails || true)"
  [[ "$pf" =~ ^[0-9]{1,6}$ ]] || pf=0
  stuck=0
  if [ "$lan" = unreadable ]; then stuck="${PREV[stuck]:-0}"; elif [ "$pf" -ge 3 ]; then stuck=1; fi
  cur[stuck]="$stuck"
  cur[skew]="$skew"
  sig="$(printf '%s' "$watch" | sed -E 's/(^| )(ts|epoch|load|boot_id)=[^ ]*//g')"
  # guard keys first and cleaned apart from the watch text, and the comparison runs on a hash of the WHOLE signature, so a long
  # watch line can never push a ladder step past a truncation point
  full="$(clean "$guard") | $(printf '%s' "$sig" | tr -cd 'A-Za-z0-9 ._:=,/()+-')"
  wsig="$(printf '%s' "$full" | sha256sum | cut -c1-16)"
  cur[wsig]="$wsig"
  cur[watch]="$(printf '%s' "$full" | cut -c1-200)"
  if [ "$first" = 1 ]; then
    say "initial: pathA=$pa lan=$lan${lreason:+ ($lreason)} boot=${cur[boot]:0:8} stale=$stale write=$wrote watch=[${cur[watch]}]"
  else
    [ "${cur[pa]}" = "${PREV[pa]:-}" ] || say "path A: ${PREV[pa]:-?} -> ${cur[pa]}"
    if [ "${cur[lan]}" != "${PREV[lan]:-}" ]; then
      say "LAN state: ${PREV[lan]:-?} -> ${cur[lan]}${lreason:+ (reason $lreason)}"
    elif [ "$lan" != unreadable ] && [ "${cur[reason]}" != "${PREV[reason]:-none}" ]; then
      say "LAN reason: ${PREV[reason]:-none} -> ${cur[reason]} (state $lan)"
    fi
    if [ "$lan" != unreadable ] && [ "$stuck" != "${PREV[stuck]:-0}" ]; then
      if [ "$stuck" = 1 ]; then say "lanwatch webhook alerts are STUCK ($pf failed posts in a row): the Pi cannot tell you about changes"; else say "lanwatch webhook alerts delivering again"; fi
    fi
    if [ "$skew" != "${PREV[skew]:-0}" ]; then
      if [ "$skew" = 1 ]; then say "lanwatch epoch is AHEAD of this clock (Pi clock jump?): treated as unreadable, nothing written"; else say "lanwatch epoch no longer ahead of this clock"; fi
    fi
    if [ "${cur[boot]}" != "${PREV[boot]:-}" ] && [ "${cur[boot]}" != none ]; then say "boot id: $(printf '%.8s' "${PREV[boot]:-?}") -> ${cur[boot]:0:8}"; fi
    if [ "${cur[stale]}" != "${PREV[stale]:-0}" ]; then
      if [ "$stale" = 1 ]; then say "watcher stale: the newest lanwatch line is $((n - lepoch)) s old"; else say "watcher fresh again"; fi
    fi
    # also on the return from a path A outage: the carried previous signature is compared, so what happened meanwhile is shown
    if [ "$pa" = up ] && [ -n "${PREV[wsig]:-}" ] && [ "${cur[wsig]}" != "${PREV[wsig]}" ]; then say "watch/guard: ${cur[watch]}"; fi
    if [ "$wrote" != na ] && [ "$wrote" != "${PREV[write]:-na}" ]; then
      if [ "$wrote" = fail ]; then say "lanwatch.state write over path A FAILED (the gate will read it stale)"; else say "lanwatch.state write ok"; fi
    fi
  fi
  # a cycle where path A is down keeps the last known watch/guard/boot so the return does not look like a change
  if [ "$pa" != up ]; then cur[watch]="${PREV[watch]:-${cur[watch]}}"; cur[wsig]="${PREV[wsig]:-${cur[wsig]}}"; fi
  if [ "${cur[boot]}" = none ]; then cur[boot]="${PREV[boot]:-none}"; fi
  if [ "$wrote" = na ]; then cur[write]="${PREV[write]:-na}"; fi
  local tmp="$LAST.tmp.$$" k
  : >"$tmp"
  for k in "${!cur[@]}"; do printf '%s=%s\n' "$k" "${cur[$k]}" >>"$tmp"; done
  mv -f "$tmp" "$LAST"
  if [ -f "$STATE_DIR/cycles.log" ] && [ "$(stat -c %s "$STATE_DIR/cycles.log" 2>/dev/null || echo 0)" -ge 1048576 ]; then mv -f "$STATE_DIR/cycles.log" "$STATE_DIR/cycles.log.1"; fi
  printf '%s m2u-monitor cycle done pathA=%s lan=%s rcB=%s dur=%ss\n' "$(date -u -d "@$n" +%FT%TZ)" "$pa" "$lan" "$lw_rc" "$((SECONDS - t0))" >>"$STATE_DIR/cycles.log"
}

if [ "$MODE" = once ]; then
  cycle
  exit 0
fi
trap 'exit 0' TERM INT
cycles=0
while :; do
  t_cycle=$SECONDS
  cycle
  cycles=$((cycles + 1))
  if [ "$MAX_CYCLES" -gt 0 ] && [ "$cycles" -ge "$MAX_CYCLES" ]; then break; fi
  # hold a 60 s cadence: sleep the interval minus the cycle's own time (floor 5 s), so a slow cycle does not stretch the period
  gap=$((INTERVAL - (SECONDS - t_cycle)))
  [ "$INTERVAL" -le 5 ] || [ "$gap" -ge 5 ] || gap=5
  [ "$gap" -ge 0 ] || gap=0
  sleep "$gap" &
  wait $! || true
done
