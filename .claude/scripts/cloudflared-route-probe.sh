#!/usr/bin/env bash
# cloudflared-route-probe.sh: request each tunnel's permanent public probe hostname and report what came back.
#
# Usage: cloudflared-route-probe.sh [--hosts FILE] [--count N] [--interval SECONDS] [--timeout SECONDS]
# Why: the drift check and the supervisor status file only show connector state; only a real public request shows
# whether traffic dropped while a connector switched. Run it from the operator machine across a cutover (a long
# --count, Ctrl-C when done) and read the per-host counts and the longest gap between good responses.
# Hosts file (outside git, default ~/.config/cloudflared-probe/hosts; --hosts, else CF_PROBE_HOSTS, overrides): owned by
# the invoking user and exactly mode 0600, else exit 2 with no request. Lines are `name url expected-status-list`:
#   name   [A-Za-z0-9._-]+, not starting with `-`, unique
#   url    https://... (no credentials) or tcp://host:port (a plain connect check, for the Minecraft host)
#   list   comma-separated status codes 100-599 for https, the literal `-` for tcp
# `#` and blank lines are skipped. A bad line is exit 2 naming the line number only, never its content.
# A good https response is a status in the host's list with, for a 200, an empty body (a 200 with a body means the
# probe hostname is misrouted to a real app). Every other outcome gets its own canned reason: timeout,
# curl-error-<rc>, bad-output, nonempty-body, redirect-<301|302>, forbidden-403, unexpected-status-<code>,
# tcp-timeout, tcp-failed-<rc>. Only the rc and these reasons are logged, never the tool's own error text, and no URL or
# hostname is printed anywhere (only the `name`). A TCP accept at the edge can succeed with no connector behind it, so the
# tcp check is weaker proof than the https one.
# Each host runs its own independent background loop (its own --count requests, the interval slept between its own
# requests, no shared barrier), so a slow or hanging host never stretches another host's gaps. Each loop logs one live
# stderr line per request; stdout carries only the final summary:
#   host=<name> pass=<n> fail=<n> reasons=<reason>:<n>,...|none longest_gap_ms=<n|none> gap_open=<0|1> first_fail=<utc>|none
#   probe: hosts=<n> rounds=<n> dropped=<total fail> interrupted=<0|1> exit=<0|1>
# Exit: 0 every request passed and every host completed one; 1 a request failed or a host completed none
# (`no-requests`, not counted in dropped=); 2 config error, bad args or a clock-seam error.
# Via `make cloudflared-probe` any nonzero script rc shows as make exit 2: read the `probe: ... exit=` stdout line (no
# `probe:` line means a config error, exit 2, reason on stderr) or run this script directly to tell 1 from 2.
# INT/TERM stop every loop, discard requests still in flight, print the summary with interrupted=1 and exit on the
# completed requests only. The temp dir is removed on every exit path.
# Env: CF_PROBE_HOSTS, CFP_TIMEOUT (10), CFP_TEST=1 with CFP_CLOCK_FILE (test clock, one epoch-ms per completed request,
# read host-major; ignored without CFP_TEST=1). Needs bash 4.3+, curl, timeout.
set -u

SCRIPT_PATH=$(readlink -f "${BASH_SOURCE[0]}")
export TZ=UTC

log() { printf '%(%Y-%m-%dT%H:%M:%SZ)T route-probe %s\n' -1 "$*" >&2; }
die() { local rc=$1; shift; log "phase=fatal rc=$rc $*"; exit "$rc"; }
usage() { printf 'usage: %s [--hosts FILE] [--count N] [--interval SECONDS] [--timeout SECONDS]\n' "${SCRIPT_PATH##*/}" >&2; }

is_uint() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; esac; return 0; }
now_ms() { local t=${EPOCHREALTIME/[.,]/}; NOW_MS=$((10#$t / 1000)); }

# ---- arguments ---------------------------------------------------------------------------------
HOSTS_ARG=""
COUNT=1
INTERVAL=1
TIMEOUT_S=${CFP_TIMEOUT:-10}
TIMEOUT_ARG=""
need_value() { [ "$#" -ge 2 ] || { usage; die 2 "$1 needs a value"; }; }
while [ "$#" -gt 0 ]; do
  case "$1" in
    --hosts) need_value "$@"; HOSTS_ARG=$2; shift 2 ;;
    --count) need_value "$@"; COUNT=$2; shift 2 ;;
    --interval) need_value "$@"; INTERVAL=$2; shift 2 ;;
    --timeout) need_value "$@"; TIMEOUT_ARG=$2; shift 2 ;;
    *) usage; die 2 "unknown argument" ;;
  esac
done
if [ -n "$TIMEOUT_ARG" ]; then TIMEOUT_S=$TIMEOUT_ARG; fi
is_uint "$TIMEOUT_S" || die 2 "invalid timeout (CFP_TIMEOUT or --timeout): need an integer >= 1"
TIMEOUT_S=$((10#$TIMEOUT_S))
[ "$TIMEOUT_S" -ge 1 ] || die 2 "invalid timeout (CFP_TIMEOUT or --timeout): need an integer >= 1"
is_uint "$COUNT" || die 2 "invalid --count: need an integer >= 1"
COUNT=$((10#$COUNT))
[ "$COUNT" -ge 1 ] || die 2 "invalid --count: need an integer >= 1"
[[ $INTERVAL =~ ^([0-9]+\.?[0-9]*|\.[0-9]+)$ ]] || die 2 "invalid --interval: need a non-negative decimal"

# ---- clock seam (tests only) -------------------------------------------------------------------
CLOCK=()
CIDX=0
CLOCK_FILE=""
if [ "${CFP_TEST:-}" = 1 ] && [ -n "${CFP_CLOCK_FILE:-}" ]; then
  CLOCK_FILE=$CFP_CLOCK_FILE
  [ -r "$CLOCK_FILE" ] || die 2 "cannot read clock file $CLOCK_FILE"
  mapfile -t CLOCK < "$CLOCK_FILE"
fi
next_clock() { # sets CLK; a parent-shell variable, never a $(...) substitution
  [ "$CIDX" -lt "${#CLOCK[@]}" ] || die 2 "clock file $CLOCK_FILE is exhausted"
  CLK=${CLOCK[CIDX]}
  CIDX=$((CIDX + 1))
  [[ $CLK =~ ^[0-9]+$ ]] || die 2 "clock file $CLOCK_FILE has a non-numeric value"
  CLK=$((10#$CLK))
}

# ---- hosts file --------------------------------------------------------------------------------
if [ -n "$HOSTS_ARG" ]; then
  HOSTS_FILE=$HOSTS_ARG
elif [ -n "${CF_PROBE_HOSTS:-}" ]; then
  HOSTS_FILE=$CF_PROBE_HOSTS
else
  [ -n "${HOME:-}" ] || die 2 "HOME is unset or empty and no --hosts or CF_PROBE_HOSTS was given"
  HOSTS_FILE=${HOME:-}/.config/cloudflared-probe/hosts
fi
[ -f "$HOSTS_FILE" ] || die 2 "hosts file $HOSTS_FILE is missing"
owner=$(stat -c %u "$HOSTS_FILE") || die 2 "cannot stat $HOSTS_FILE"
mode=$(stat -c %a "$HOSTS_FILE") || die 2 "cannot stat $HOSTS_FILE"
[ "$owner" = "$(id -u)" ] || die 2 "hosts file $HOSTS_FILE is not owned by the invoking user"
[ "$mode" = 600 ] || die 2 "hosts file $HOSTS_FILE has mode $mode, need exactly 0600"

NAMES=()
KINDS=()
URLS=()
LISTS=()
TCP_HOSTS=()
TCP_PORTS=()
declare -A SEEN=()
re_url='^https://[A-Za-z0-9._~:/?#!&()*+,;=%-]+$'
re_tcp='^tcp://([A-Za-z0-9._-]+):([0-9]{1,5})$'
re_name='^[A-Za-z0-9._-]+$'
re_list='^[0-9]{3}(,[0-9]{3})*$'
lineno=0
while IFS= read -r line || [ -n "$line" ]; do
  lineno=$((lineno + 1))
  [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
  read -r -a f <<< "$line"
  [ "${#f[@]}" -eq 3 ] || die 2 "hosts file line $lineno is malformed (field count)"
  name=${f[0]} url=${f[1]} list=${f[2]}
  [[ $name =~ $re_name ]] && [ "${name:0:1}" != - ] || die 2 "hosts file line $lineno is malformed (name)"
  [ -z "${SEEN[$name]:-}" ] || die 2 "hosts file line $lineno is malformed (duplicate name)"
  SEEN[$name]=1
  if [[ $url =~ $re_url ]]; then
    rest=${url#https://}
    auth=${rest%%[/?#]*}
    { [ -n "$auth" ] && [[ $auth != *@* ]]; } || die 2 "hosts file line $lineno is malformed (url)"
    [[ $list =~ $re_list ]] || die 2 "hosts file line $lineno is malformed (status list)"
    IFS=, read -r -a codes <<< "$list"
    for c in "${codes[@]}"; do
      { [ $((10#$c)) -ge 100 ] && [ $((10#$c)) -le 599 ]; } || die 2 "hosts file line $lineno is malformed (status code)"
    done
    KINDS+=(https)
    TCP_HOSTS+=("")
    TCP_PORTS+=("")
  elif [[ $url =~ $re_tcp ]]; then
    port=${BASH_REMATCH[2]}
    { [ $((10#$port)) -ge 1 ] && [ $((10#$port)) -le 65535 ]; } || die 2 "hosts file line $lineno is malformed (port)"
    [ "$list" = - ] || die 2 "hosts file line $lineno is malformed (tcp needs - as its list)"
    KINDS+=(tcp)
    TCP_HOSTS+=("${BASH_REMATCH[1]}")
    TCP_PORTS+=("$((10#$port))")
  else
    die 2 "hosts file line $lineno is malformed (url)"
  fi
  NAMES+=("$name")
  URLS+=("$url")
  LISTS+=("$list")
done < "$HOSTS_FILE"
NH=${#NAMES[@]}
[ "$NH" -gt 0 ] || die 2 "no hosts in $HOSTS_FILE"

# ---- judging (shared by the host loops for the live line and by the parent for the summary) -------
judge() { # <status> <size> <rc> <kind> <list>: sets REASON to `pass` or a canned reason
  local status=$1 size=$2 rc=$3 kind=$4 list=$5
  if [ "$kind" = tcp ]; then
    case "$rc" in
      0) REASON=pass ;;
      124) REASON=tcp-timeout ;;
      *) REASON=tcp-failed-$rc ;;
    esac
    return
  fi
  if [ "$rc" != 0 ]; then
    case "$rc" in
      28 | 124) REASON=timeout ;;
      *) REASON=curl-error-$rc ;;
    esac
    return
  fi
  if [ "$status" = bad ]; then REASON=bad-output; return; fi
  if [[ ",$list," == *",$status,"* ]]; then
    if [ "$status" = 200 ] && [ $((10#$size)) -ne 0 ]; then REASON=nonempty-body; else REASON=pass; fi
    return
  fi
  case "$status" in
    301 | 302) REASON=redirect-$status ;;
    403) REASON=forbidden-403 ;;
    *) REASON=unexpected-status-$status ;;
  esac
}

# ---- one host loop (a background subshell per host) -----------------------------------------------
request() { # <index>: sets R_STATUS R_SIZE R_RC for one request
  local i=$1 out rc
  R_STATUS=000 R_SIZE=0
  if [ "${KINDS[i]}" = tcp ]; then
    # host and port travel in the environment only, so neither is in any argv
    # shellcheck disable=SC2016
    CFP_TCP_HOST=${TCP_HOSTS[i]} CFP_TCP_PORT=${TCP_PORTS[i]} timeout --foreground "$TIMEOUT_S" \
      bash -c 'exec 3<>/dev/tcp/$CFP_TCP_HOST/$CFP_TCP_PORT' > /dev/null 2>&1
    R_RC=$?
    R_STATUS=- R_SIZE=0
    return
  fi
  # the URL travels on curl's stdin config (never argv); curl's stderr is discarded, only the rc is kept
  out=$(printf 'url = "%s"\n' "${URLS[i]}" \
    | timeout --foreground "$TIMEOUT_S" curl -q -sS --max-time "$TIMEOUT_S" --proto '=https' -o /dev/null \
      -w '%{http_code} %{size_download}' -K - 2> /dev/null)
  rc=$?
  R_RC=$rc
  if [ "$rc" -ne 0 ]; then return; fi
  if [[ $out =~ ^[0-9]{3}\ [0-9]+$ ]]; then
    R_STATUS=${out% *}
    R_SIZE=${out#* }
  else
    R_STATUS=bad R_SIZE=0
  fi
}

host_loop() { # <index>
  local i=$1 n t0
  local dir=$TMPD/$i
  trap - EXIT
  trap 'exit 0' TERM INT
  for ((n = 1; n <= COUNT; n++)); do
    now_ms
    t0=$NOW_MS
    request "$i"
    now_ms
    printf '%s %s %s %s %s\n' "$R_STATUS" "$R_SIZE" "$R_RC" "$((NOW_MS - t0))" "$NOW_MS" > "$dir/.w$n"
    mv "$dir/.w$n" "$dir/r$n"
    judge "$R_STATUS" "$R_SIZE" "$R_RC" "${KINDS[i]}" "${LISTS[i]}"
    printf '%(%Y-%m-%dT%H:%M:%SZ)T route-probe phase=probe host=%s result=%s rc=%s dur=%sms\n' -1 \
      "${NAMES[i]}" "$REASON" "$R_RC" "$((NOW_MS - t0))" >&2
    if [ "$n" -lt "$COUNT" ]; then sleep "$INTERVAL"; fi
  done
  : > "$dir/done"
}

# ---- run ---------------------------------------------------------------------------------------
TMPD=$(mktemp -d "${TMPDIR:-/tmp}/cfprobe.XXXXXX") || die 2 "cannot create a temp dir"
cleanup() { rm -rf "$TMPD"; }
trap cleanup EXIT

STOPPED=0
INTERRUPTED=0
PIDS=()
on_signal() {
  trap '' INT TERM
  [ "$STOPPED" = 0 ] || return 0
  STOPPED=1
  local i alive=0
  for i in "${!PIDS[@]}"; do
    if [ ! -e "$TMPD/$i/done" ]; then
      alive=1
      kill -TERM -- "-${PIDS[i]}" 2> /dev/null
    fi
  done
  INTERRUPTED=$alive
}

START_S=$SECONDS
log "phase=start hosts=$NH count=$COUNT interval=$INTERVAL timeout=${TIMEOUT_S}s"
trap on_signal INT TERM
set -m # each host loop gets its own process group, so one group kill reaches its curl, timeout and sleep
for ((i = 0; i < NH; i++)); do mkdir "$TMPD/$i" || die 2 "cannot create a temp dir"; done
for ((i = 0; i < NH; i++)); do
  [ "$STOPPED" = 0 ] || break
  host_loop "$i" < /dev/null &
  PIDS[i]=$!
done
wait
wait
set +m

# ---- summary (host-major, request order; only renamed 5-field records count) -----------------------
OUT=""
ROUNDS=0
DROPPED=0
EXIT=0
for ((i = 0; i < NH; i++)); do
  pass=0 fail=0 haspass=0 lastpass=0 longest=-1 lastok=1 lastend=0 first_fail=""
  declare -A R=()
  completed=0
  for ((n = 1; n <= COUNT; n++)); do
    [ -f "$TMPD/$i/r$n" ] || break
    read -r -a rec < "$TMPD/$i/r$n"
    [ "${#rec[@]}" -eq 5 ] || break
    completed=$n
    if [ -n "$CLOCK_FILE" ]; then next_clock; ts=$CLK; else ts=${rec[4]}; fi
    judge "${rec[0]}" "${rec[1]}" "${rec[2]}" "${KINDS[i]}" "${LISTS[i]}"
    if [ "$REASON" = pass ]; then
      pass=$((pass + 1))
      if [ "$haspass" = 1 ] && [ $((ts - lastpass)) -gt "$longest" ]; then longest=$((ts - lastpass)); fi
      lastpass=$ts haspass=1 lastok=1
    else
      fail=$((fail + 1))
      R[$REASON]=$((${R[$REASON]:-0} + 1))
      [ -n "$first_fail" ] || first_fail=$ts
      lastok=0 lastend=$ts
    fi
  done
  [ "$completed" -le "$ROUNDS" ] || ROUNDS=$completed
  gap_open=0
  if [ "$completed" -eq 0 ]; then
    OUT+="host=${NAMES[i]} pass=0 fail=0 reasons=no-requests:1 longest_gap_ms=none gap_open=0 first_fail=none"$'\n'
    EXIT=1
    unset R
    continue
  fi
  if [ "$lastok" = 0 ] && [ "$haspass" = 1 ]; then
    gap_open=1
    if [ $((lastend - lastpass)) -gt "$longest" ]; then longest=$((lastend - lastpass)); fi
  fi
  reasons=none
  if [ "$fail" -gt 0 ]; then
    reasons=""
    while IFS= read -r k; do reasons+=${reasons:+,}$k:${R[$k]}; done < <(printf '%s\n' "${!R[@]}" | LC_ALL=C sort)
    EXIT=1
    DROPPED=$((DROPPED + fail))
  fi
  ff=none
  if [ -n "$first_fail" ]; then
    printf -v ff '%(%Y-%m-%dT%H:%M:%S)T.%03dZ' "$((first_fail / 1000))" "$((first_fail % 1000))"
  fi
  gap=none
  [ "$longest" -lt 0 ] || gap=$longest
  OUT+="host=${NAMES[i]} pass=$pass fail=$fail reasons=$reasons longest_gap_ms=$gap gap_open=$gap_open first_fail=$ff"$'\n'
  unset R
done
OUT+="probe: hosts=$NH rounds=$ROUNDS dropped=$DROPPED interrupted=$INTERRUPTED exit=$EXIT"
printf '%s\n' "$OUT"
log "phase=done rc=$EXIT dur=$((SECONDS - START_S))s"
exit "$EXIT"
