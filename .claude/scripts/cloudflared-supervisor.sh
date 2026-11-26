#!/usr/bin/env bash
# cloudflared-supervisor.sh: container entrypoint that runs cloudflared and upgrades it blue/green.
#
# Once per CF_CHECK_INTERVAL it looks for a newer cloudflared release, downloads it into the
# persistent state directory, verifies its sha256, starts it as a second connector on the same
# tunnel token (beside the running one) and stops the old one only after the new one reports
# EXPECTED_CONNECTIONS ready connections. A new version that never gets ready is killed and
# blocked; the old connector is never touched. Plan: plans/stronghold/open/cloudflared-self-updating-image.
#
# Modes: (no args) run; --health (Docker HEALTHCHECK); --test-alert (send one alert, exit).
# Env contract: see the plan's Step 2 (TUNNEL_TOKEN or TUNNEL_TOKEN_FILE, CF_STATE_DIR, CF_METRICS_A/B,
# EXPECTED_CONNECTIONS, CF_READY_TIMEOUT, CF_GRACE_PERIOD, CF_CHECK_INTERVAL, CF_FIRST_CHECK_DELAY,
# CF_CHECK_TIMEOUT, CF_DOWNLOAD_TIMEOUT, CF_HEALTH_INTERVAL, CF_MAX_FAILED_STARTS, CF_RELEASE_BASE,
# CF_WEBHOOK_FILE, CF_REMINDER_SECONDS, CF_DRILL, CF_RESTART_BACKOFF (first restart delay, doubles per
# consecutive failure), CF_RESTART_BACKOFF_MAX (cap, default 300), CF_BACKOFF_RESET (seconds a process
# must stay ready before the delay resets, default 60)). Test seams: CF_BAKED_BIN, CF_UNAME_M, CF_POLL,
# CF_ALLOW_INSECURE_HTTP=1 (drops the https-only pin on the release and download curls).
set -u

DEFAULT_STATE_DIR=/var/lib/cloudflared-supervisor
STATE_DIR_EXPLICIT=0
if [ -n "${CF_STATE_DIR:-}" ]; then STATE_DIR_EXPLICIT=1; fi

export TZ=UTC
log() {
  local t=$EPOCHREALTIME
  printf '%(%Y-%m-%dT%H:%M:%S)T.%sZ supervisor[%s] %s\n' "${t%[.,]*}" "${t#*[.,]}" "$BASHPID" "$*" >&2
}
die() { local rc=$1; shift; log "phase=fatal rc=$rc $*"; exit "$rc"; }

now_ms() { local t=$EPOCHREALTIME; t=${t/[.,]/}; printf '%s' "$((t / 1000))"; }
fmt_ms() { printf '%d.%03d' "$(($1 / 1000))" "$(($1 % 1000))"; }

# set_ms <target var> <env name> <default seconds>: validate a (fractional) seconds value, store ms.
set_ms() {
  local raw=${!2:-}
  raw=${raw:-$3}
  case "$raw" in
    '' | . | *[!0-9.]* | *.*.*) die 2 "invalid $2=$raw" ;;
  esac
  printf -v "$1" '%s' "$(awk -v v="$raw" 'BEGIN { printf "%d", v * 1000 + 0.5 }')"
}

load_config() {
  STATE_DIR=${CF_STATE_DIR:-$DEFAULT_STATE_DIR}
  METRICS_A=${CF_METRICS_A:-127.0.0.1:20251}
  METRICS_B=${CF_METRICS_B:-127.0.0.1:20252}
  EXPECTED=${EXPECTED_CONNECTIONS:-4}
  MAX_FAILED=${CF_MAX_FAILED_STARTS:-3}
  case "$EXPECTED" in '' | *[!0-9]*) die 2 "invalid EXPECTED_CONNECTIONS=$EXPECTED" ;; esac
  case "$MAX_FAILED" in '' | *[!0-9]*) die 2 "invalid CF_MAX_FAILED_STARTS=$MAX_FAILED" ;; esac
  GRACE_RAW=${CF_GRACE_PERIOD:-30}
  CHECK_TIMEOUT=${CF_CHECK_TIMEOUT:-30}
  DOWNLOAD_TIMEOUT=${CF_DOWNLOAD_TIMEOUT:-900}
  HEALTH_RAW=${CF_HEALTH_INTERVAL:-60}
  set_ms READY_TIMEOUT_MS CF_READY_TIMEOUT 60
  set_ms GRACE_MS CF_GRACE_PERIOD 30
  set_ms CHECK_INTERVAL_MS CF_CHECK_INTERVAL 86400
  set_ms FIRST_DELAY_MS CF_FIRST_CHECK_DELAY 300
  set_ms CHECK_TIMEOUT_MS CF_CHECK_TIMEOUT 30
  set_ms DOWNLOAD_TIMEOUT_MS CF_DOWNLOAD_TIMEOUT 900
  set_ms HEALTH_MS CF_HEALTH_INTERVAL 60
  set_ms REMINDER_MS CF_REMINDER_SECONDS 86400
  set_ms POLL_MS CF_POLL 1
  set_ms BACKOFF_MS CF_RESTART_BACKOFF 2
  set_ms BACKOFF_MAX_MS CF_RESTART_BACKOFF_MAX 300
  set_ms BACKOFF_RESET_MS CF_BACKOFF_RESET 60
  # a zero delay would respawn a crash loop with no pause at all
  if [ "$BACKOFF_MS" -lt 50 ]; then BACKOFF_MS=50; fi
  if [ "$BACKOFF_MAX_MS" -lt "$BACKOFF_MS" ]; then BACKOFF_MAX_MS=$BACKOFF_MS; fi
  CUR_BACKOFF_MS=$BACKOFF_MS
  # the release API and the binary download only ever travel over https, redirects included
  PIN=(--proto '=https' --proto-redir '=https')
  if [ "${CF_ALLOW_INSECURE_HTTP:-}" = 1 ]; then PIN=(); fi
  # curl --speed-time takes whole seconds: round the stall limit up, never below 1.
  # The main loop is deaf to SIGTERM while a foreground curl runs, so its /ready polls get a short cap.
  MAIN_RT=$CHECK_TIMEOUT
  if [ "$CHECK_TIMEOUT_MS" -gt 2000 ]; then MAIN_RT=2; fi
  if [ "$METRICS_A" = "$METRICS_B" ]; then die 2 "CF_METRICS_A and CF_METRICS_B must differ"; fi
  SPEED_TIME=$(((CHECK_TIMEOUT_MS + 999) / 1000))
  if [ "$SPEED_TIME" -lt 1 ]; then SPEED_TIME=1; fi
  RELEASE_BASE=${CF_RELEASE_BASE:-https://api.github.com/repos/cloudflare/cloudflared/releases/latest}
  WEBHOOK_FILE=${CF_WEBHOOK_FILE:-/run/secrets/cloudflared-webhook}
  BAKED_BIN=${CF_BAKED_BIN:-/usr/local/bin/cloudflared}
  BIN_DIR=$STATE_DIR/bin
  GOOD_DIR=$STATE_DIR/good
  FAILED_DIR=$STATE_DIR/failed_starts
  ALERT_DIR=$STATE_DIR/alerts
  STATE_ENV=$STATE_DIR/state.env
  STATUS_FILE=$STATE_DIR/status
  LOCK_FILE=$STATE_DIR/check.lock
  RESULT_FILE=$STATE_DIR/check.result
  STAGED_FILE=$STATE_DIR/staged
  HB_READY=$STATE_DIR/heartbeat.ready
  ALERTS=disabled
  if [ -r "$WEBHOOK_FILE" ] && [ -s "$WEBHOOK_FILE" ]; then ALERTS=enabled; fi
  unset TUNNEL_METRICS
}

atomic_write() { # <path> <content>
  local tmp="$1.tmp.$BASHPID"
  printf '%s\n' "$2" >"$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$1"
}

# ---- external reads -------------------------------------------------------------------------
ready_count() { # <addr> [max-time]: live readyConnections from /ready, 0 when down, unreadable or hung
  local out n
  out=$(curl -sS --max-time "${2:-$CHECK_TIMEOUT}" "http://$1/ready" 2>/dev/null) || out=${out:-}
  n=$(printf '%s' "$out" | sed -n 's/.*"readyConnections": *\([0-9][0-9]*\).*/\1/p' | head -n1)
  printf '%s' "${n:-0}"
}

version_of() { # <binary>
  timeout "$CHECK_TIMEOUT" "$1" --version 2>/dev/null | sed -n 's/^cloudflared version \([^ ]*\).*/\1/p' | head -n1
}

ver_gt() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n1)" = "$1" ]; }

# ---- state ----------------------------------------------------------------------------------
declare -A ST=([version]="" [active_metrics]="" [good_version]="" [blocked_versions]="" [last_check]="" [last_result]="" [alerts]="")
HB_PID=""

state_load() { # restore only what must survive a restart; version/active_metrics are rebuilt live
  local k v
  for k in blocked_versions last_check good_version last_result; do
    v=$(sed -n "s/^$k=//p" "$STATE_ENV" 2>/dev/null | head -n1)
    ST[$k]=$v
  done
  if [[ ! ${ST[last_check]} =~ ^[0-9]+\.[0-9]{3}$ ]]; then
    ST[last_check]=""
  elif [ "$((${ST[last_check]/./}))" -gt "$(now_ms)" ]; then
    log "phase=state last_check=${ST[last_check]} is in the future (clock step), clamping to now"
    ST[last_check]=$(fmt_ms "$(now_ms)")
  fi
}

refresh_alerts() { # the webhook file may be mounted after start
  ALERTS=disabled
  if [ -r "$WEBHOOK_FILE" ] && [ -s "$WEBHOOK_FILE" ]; then ALERTS=enabled; fi
}

state_flush() {
  local k body=""
  refresh_alerts
  ST[alerts]=$ALERTS
  for k in version active_metrics good_version blocked_versions last_check last_result alerts; do
    body+="$k=${ST[$k]}"$'\n'
  done
  atomic_write "$STATE_ENV" "${body%$'\n'}"
  if [ -n "$HB_PID" ]; then kill -USR1 "$HB_PID" 2>/dev/null; fi
  return 0
}

env_get() { sed -n "s/^$1=//p" "$STATE_ENV" 2>/dev/null | head -n1; }

is_blocked() { case ",${ST[blocked_versions]}," in *",$1,"*) return 0 ;; esac; return 1; }

block_version() {
  if is_blocked "$1"; then return 0; fi
  if [ -z "${ST[blocked_versions]}" ]; then ST[blocked_versions]=$1; else ST[blocked_versions]+=",$1"; fi
}

# ---- heartbeat (the only writer of $STATUS_FILE) --------------------------------------------
write_status() {
  local am n ts body k v
  local -A snap=()
  # one read of state.env, so a concurrent main-loop update never yields a half-merged status
  while IFS='=' read -r k v; do
    if [ -n "$k" ]; then snap[$k]=$v; fi
  done <"$STATE_ENV"
  am=${snap[active_metrics]:-}
  n=0
  if [ -n "$am" ]; then n=$(ready_count "$am"); fi
  ts=$(fmt_ms "$(now_ms)")
  body="version=${snap[version]:-}
active_metrics=$am
ready=$n
timestamp=$ts
good_version=${snap[good_version]:-}
blocked_versions=${snap[blocked_versions]:-}
last_check=${snap[last_check]:-}
last_result=${snap[last_result]:-}
alerts=${snap[alerts]:-}"
  atomic_write "$STATUS_FILE" "$body"
  return 0
}

heartbeat_loop() {
  # USR1 only sets a flag and cuts the sleep short; the loop does the write, so a signal that lands
  # while a write is running is never lost (bash does not re-run a trap inside its own handler).
  local sleeper="" wake=0
  trap 'wake=1; if [ -n "$sleeper" ]; then kill "$sleeper" 2>/dev/null; fi' USR1
  trap 'if [ -n "$sleeper" ]; then kill "$sleeper" 2>/dev/null; fi; exit 0' TERM
  : >"$HB_READY"
  while kill -0 "$$" 2>/dev/null; do
    wake=0
    write_status
    while [ "$wake" = 1 ]; do
      wake=0
      write_status
    done
    sleep "$HEALTH_RAW" &
    sleeper=$!
    if [ "$wake" = 0 ]; then wait "$sleeper"; fi
    kill "$sleeper" 2>/dev/null
  done
}

start_heartbeat() {
  local tries=0
  rm -f "$HB_READY"
  heartbeat_loop &
  HB_PID=$!
  while [ ! -e "$HB_READY" ] && [ "$tries" -lt 100 ]; do
    sleep 0.02
    tries=$((tries + 1))
  done
  if [ ! -e "$HB_READY" ]; then die 1 "heartbeat loop did not start"; fi
  log "phase=heartbeat pid=$HB_PID interval=${HEALTH_RAW}s"
}

# ---- alerts ---------------------------------------------------------------------------------
post_webhook() { # <message>: POST through a curl -K config so the URL never appears in argv
  local url text cfg err rc t0
  url=$(head -n1 "$WEBHOOK_FILE" 2>/dev/null | tr -d '\r\n')
  if [ -z "$url" ]; then log "phase=webhook rc=1 reason=no-url"; return 1; fi
  text=$(printf '%s' "[$(hostname)] $1" | tr -cd 'A-Za-z0-9 .,:;_/=()[]+-' | cut -c1-1500)
  cfg=$(mktemp "$STATE_DIR/webhook.XXXXXX") || return 1
  printf 'url = "%s"\nheader = "Content-Type: application/json"\ndata = "{\\"content\\":\\"%s\\"}"\n' "$url" "$text" >"$cfg"
  t0=$(now_ms)
  err=$(curl -sS --fail --max-time "$CHECK_TIMEOUT" -o /dev/null -K "$cfg" 2>&1)
  rc=$?
  rm -f "$cfg"
  err=${err//"$url"/***}
  log "phase=webhook rc=$rc dur_ms=$(($(now_ms) - t0)) err=${err:-none}"
  return "$rc"
}

ALERT_SYNC=0
alert() { # <key> <message>: keyed dedupe with a reminder interval
  local key=$1 msg=$2 now last
  now=$(now_ms)
  last=$(cat "$ALERT_DIR/$key" 2>/dev/null)
  case "$last" in '' | *[!0-9]*) last="" ;; esac
  if [ -n "$last" ] && [ "$((now - last))" -lt "$REMINDER_MS" ]; then
    log "phase=alert key=$key decision=suppressed"
    return 0
  fi
  refresh_alerts
  if [ "$ALERTS" = disabled ]; then
    log "phase=alert key=$key decision=log-only alerts=disabled msg=$msg"
    return 0
  fi
  printf '%s' "$now" >"$ALERT_DIR/$key"
  log "phase=alert key=$key decision=send msg=$msg"
  if [ "$ALERT_SYNC" = 1 ]; then
    if ! post_webhook "$msg"; then rm -f "$ALERT_DIR/$key"; log "phase=alert key=$key decision=failed"; fi
  else
    (
      if ! post_webhook "$msg"; then rm -f "$ALERT_DIR/$key"; log "phase=alert key=$key decision=failed"; fi
    ) &
  fi
  return 0
}

# ---- binaries -------------------------------------------------------------------------------
verify_volume() { # <version>: sha256 file must match the binary
  local bin="$BIN_DIR/$1/cloudflared" sumf="$BIN_DIR/$1/sha256" want got
  if [ ! -x "$bin" ] || [ ! -r "$sumf" ]; then
    log "phase=verify version=$1 decision=skip reason=missing-binary-or-sha256"
    alert "corrupt-$1" "volume cloudflared $1 is missing its binary or sha256 file, skipped"
    return 1
  fi
  want=$(cut -d' ' -f1 <"$sumf")
  got=$(sha256sum "$bin" | cut -d' ' -f1)
  if [ "$want" != "$got" ]; then
    log "phase=verify version=$1 decision=skip reason=sha256-mismatch"
    alert "corrupt-$1" "volume cloudflared $1 failed its sha256 check, skipped"
    return 1
  fi
  return 0
}

SEL_BIN=""
SEL_VER=""
select_binary() { # best verified volume-good (not blocked) vs the baked fallback; higher wins
  local d v best="" bv=""
  for d in "$BIN_DIR"/*/; do
    [ -d "$d" ] || continue
    v=$(basename "$d")
    [ -e "$GOOD_DIR/$v" ] || continue
    if is_blocked "$v"; then log "phase=select version=$v decision=skip reason=blocked"; continue; fi
    verify_volume "$v" || continue
    if [ -z "$best" ] || ver_gt "$v" "$best"; then best=$v; fi
  done
  if [ -x "$BAKED_BIN" ]; then
    bv=$(version_of "$BAKED_BIN")
    bv=${bv:-0.0.0}
  fi
  if [ -n "$best" ] && { [ -z "$bv" ] || ver_gt "$best" "$bv"; }; then
    SEL_BIN=$BIN_DIR/$best/cloudflared
    SEL_VER=$best
  elif [ -n "$bv" ]; then
    SEL_BIN=$BAKED_BIN
    SEL_VER=$bv
  else
    return 1
  fi
  log "phase=select version=$SEL_VER bin=$SEL_BIN volume_best=${best:-none} baked=${bv:-none}"
}

mark_good() { # <version>: record as good; keep only the two newest markers
  local all v n keep
  : >"$GOOD_DIR/$1"
  ST[good_version]=$1
  all=$(for v in "$GOOD_DIR"/*; do [ -e "$v" ] && basename "$v"; done | sort -V)
  n=$(printf '%s\n' "$all" | wc -l)
  keep=$((n - 2))
  for v in $all; do
    if [ "$keep" -gt 0 ]; then rm -f "$GOOD_DIR/$v"; keep=$((keep - 1)); fi
  done
}

prune_bin() { # keep at most 3 versions; never the active or a recorded-good one
  local d v list="" count=0
  for d in "$BIN_DIR"/*/; do
    [ -d "$d" ] || continue
    list+=$(basename "$d")$'\n'
  done
  list=$(printf '%s' "$list" | sort -V)
  for v in $list; do count=$((count + 1)); done
  for v in $list; do
    [ "$count" -gt 3 ] || break
    if [ "$v" = "$ACTIVE_VER" ] || [ -e "$GOOD_DIR/$v" ]; then continue; fi
    rm -rf "${BIN_DIR:?}/$v"
    count=$((count - 1))
    log "phase=prune removed=$v"
  done
}

# ---- processes ------------------------------------------------------------------------------
ACTIVE_PID=""
ACTIVE_VER=""
ACTIVE_BIN=""
ACTIVE_ADDR=""
ACTIVE_READY_SEEN=0
NEW_PID=""
OLD_PID=""
CHECK_PID=""
SHUTDOWN=0
STARTED_PID=""
FIRST_READY_DONE=0
ACTIVE_READY_MS=0
TOKEN_ARGS=()
FIRST_START_MS=0
FIRST_TIME_MS=0

start_proc() { # <binary> <addr>
  "$1" tunnel --no-autoupdate --metrics "$2" --grace-period "${GRACE_RAW}s" run ${TOKEN_ARGS[@]+"${TOKEN_ARGS[@]}"} &
  STARTED_PID=$!
}

start_active() {
  start_proc "$ACTIVE_BIN" "$ACTIVE_ADDR"
  ACTIVE_PID=$STARTED_PID
  ACTIVE_READY_SEEN=0
  ACTIVE_READY_MS=0
  ST[version]=$ACTIVE_VER
  ST[active_metrics]=$ACTIVE_ADDR
  state_flush
  log "phase=start version=$ACTIVE_VER bin=$ACTIVE_BIN metrics=$ACTIVE_ADDR pid=$ACTIVE_PID"
}

nap() { # <ms>: sleep in slices, stopping early on shutdown
  local left=$1 slice
  while [ "$left" -gt 0 ] && [ "$SHUTDOWN" = 0 ]; do
    slice=$left
    if [ "$slice" -gt 100 ]; then slice=100; fi
    sleep "$(printf '0.%03d' "$slice")"
    left=$((left - slice))
  done
}

on_active_ready() {
  ACTIVE_READY_SEEN=1
  ACTIVE_READY_MS=$(now_ms)
  if [ "$ACTIVE_BIN" != "$BAKED_BIN" ]; then mark_good "$ACTIVE_VER"; else ST[good_version]=$ACTIVE_VER; fi
  if [ "$FIRST_READY_DONE" = 0 ]; then
    FIRST_READY_DONE=1
    local t
    t=$(now_ms)
    if [ "$t" -lt "$FIRST_START_MS" ]; then FIRST_TIME_MS=$((t + FIRST_DELAY_MS)); fi
  fi
  state_flush
  log "phase=ready version=$ACTIVE_VER metrics=$ACTIVE_ADDR"
}

handle_active_exit() {
  local rc n stable=0
  wait "$ACTIVE_PID" 2>/dev/null
  rc=$?
  # stable = ready for at least BACKOFF_RESET_MS; anything else (never ready, or ready then dead too soon)
  # counts as a failed start, so an unknown state fails closed
  if [ "$ACTIVE_READY_SEEN" = 1 ] && [ "$ACTIVE_READY_MS" -gt 0 ] && [ "$(($(now_ms) - ACTIVE_READY_MS))" -ge "$BACKOFF_RESET_MS" ]; then stable=1; fi
  log "phase=active-exit version=$ACTIVE_VER rc=$rc seen_ready=$ACTIVE_READY_SEEN stable=$stable"
  if [ "$stable" = 1 ]; then
    rm -f "$FAILED_DIR/$ACTIVE_VER" "$ALERT_DIR/baked-failing"
    CUR_BACKOFF_MS=$BACKOFF_MS
  else
    n=$(($(cat "$FAILED_DIR/$ACTIVE_VER" 2>/dev/null || echo 0) + 1))
    printf '%s' "$n" >"$FAILED_DIR/$ACTIVE_VER"
    log "phase=failed-start version=$ACTIVE_VER count=$n max=$MAX_FAILED"
    if [ "$n" -ge "$MAX_FAILED" ]; then
      if [ "$ACTIVE_BIN" = "$BAKED_BIN" ]; then
        log "phase=failed-start version=$ACTIVE_VER decision=keep-retrying reason=baked-fallback-never-blocked backoff_ms=$CUR_BACKOFF_MS"
        alert "baked-failing" "baked cloudflared $ACTIVE_VER failed to start $n times in a row, nothing left to fall back to; retrying with backoff, tunnel is DOWN"
      else
        block_version "$ACTIVE_VER"
        rm -f "$FAILED_DIR/$ACTIVE_VER"
        ST[last_result]=blocked:$ACTIVE_VER
        alert "crash-blocked-$ACTIVE_VER" "cloudflared $ACTIVE_VER exited $n times before ready, blocked; falling back"
        select_binary || die 1 "no usable cloudflared binary after blocking $ACTIVE_VER"
        ACTIVE_BIN=$SEL_BIN
        ACTIVE_VER=$SEL_VER
      fi
    fi
  fi
  log "phase=restart-backoff version=$ACTIVE_VER delay_ms=$CUR_BACKOFF_MS max_ms=$BACKOFF_MAX_MS"
  nap "$CUR_BACKOFF_MS"
  CUR_BACKOFF_MS=$((CUR_BACKOFF_MS * 2))
  if [ "$CUR_BACKOFF_MS" -gt "$BACKOFF_MAX_MS" ]; then CUR_BACKOFF_MS=$BACKOFF_MAX_MS; fi
  if [ "$SHUTDOWN" = 0 ]; then start_active; fi
}

monitor_active() {
  local r
  if ! kill -0 "$ACTIVE_PID" 2>/dev/null; then handle_active_exit; return 0; fi
  if [ "$ACTIVE_READY_SEEN" = 0 ]; then
    r=$(ready_count "$ACTIVE_ADDR" "$MAIN_RT")
    if [ "$r" -ge "$EXPECTED" ]; then on_active_ready; fi
  fi
  return 0
}

# ---- blue/green switch ----------------------------------------------------------------------
wait_status_rotated() { # <addr>: block until the heartbeat's status names the new active address
  local deadline cur
  deadline=$(($(now_ms) + 2 * CHECK_TIMEOUT_MS + HEALTH_MS + 1000))
  while [ "$(now_ms)" -lt "$deadline" ] && [ "$SHUTDOWN" = 0 ]; do
    cur=$(sed -n 's/^active_metrics=//p' "$STATUS_FILE" 2>/dev/null | head -n1)
    if [ "$cur" = "$1" ]; then return 0; fi
    nap 20
  done
  log "phase=switch warn=status-not-rotated-before-stop wanted=$1"
}

do_switch() { # <version>: the new binary is already verified in bin/<version>/
  local ver=$1 nbin="$BIN_DIR/$1/cloudflared" naddr oldpid oldver old_alive=0 old_healthy=0
  local deadline t0 reason="" ok=0 r npid
  if [ ! -x "$nbin" ]; then log "phase=switch version=$ver decision=skip reason=no-binary"; return 0; fi
  if [ "$ACTIVE_ADDR" = "$METRICS_A" ]; then naddr=$METRICS_B; else naddr=$METRICS_A; fi
  oldpid=$ACTIVE_PID
  oldver=$ACTIVE_VER
  if kill -0 "$oldpid" 2>/dev/null; then
    old_alive=1
    if [ "$(ready_count "$ACTIVE_ADDR" "$MAIN_RT")" -ge "$EXPECTED" ]; then old_healthy=1; fi
  fi
  t0=$(now_ms)
  log "phase=switch-start old=$oldver new=$ver new_metrics=$naddr old_healthy=$old_healthy old_alive=$old_alive"
  start_proc "$nbin" "$naddr"
  npid=$STARTED_PID
  NEW_PID=$npid
  deadline=$((t0 + READY_TIMEOUT_MS))
  while :; do
    if [ "$SHUTDOWN" = 1 ]; then reason=shutdown; break; fi
    if ! kill -0 "$npid" 2>/dev/null; then reason=exited-before-ready; break; fi
    if [ "$old_alive" = 1 ] && ! kill -0 "$oldpid" 2>/dev/null; then
      old_alive=0
      log "phase=switch old-process-died-during-overlap version=$oldver"
    fi
    if [ "${CF_DRILL:-}" != fail-new ]; then
      r=$(ready_count "$naddr" "$MAIN_RT")
      if [ "$r" -ge "$EXPECTED" ]; then ok=1; break; fi
    fi
    if [ "$(now_ms)" -ge "$deadline" ]; then reason=ready-timeout; break; fi
    nap "$POLL_MS"
  done
  if [ "$reason" = shutdown ]; then return 0; fi
  if [ "$ok" = 0 ]; then
    kill -KILL "$npid" 2>/dev/null
    wait "$npid" 2>/dev/null
    NEW_PID=""
    block_version "$ver"
    ST[last_result]=blocked:$ver
    state_flush
    log "phase=switch-end decision=blocked version=$ver reason=$reason dur_ms=$(($(now_ms) - t0)) old_untouched=1"
    alert "switch-blocked-$ver" "cloudflared $ver never became ready ($reason), blocked; $oldver keeps serving"
    return 0
  fi
  # rotate "active" first so the heartbeat and --health never sample a process about to be stopped
  ACTIVE_PID=$npid
  ACTIVE_VER=$ver
  ACTIVE_BIN=$nbin
  ACTIVE_ADDR=$naddr
  ACTIVE_READY_SEEN=1
  ACTIVE_READY_MS=$(now_ms)
  NEW_PID=""
  ST[version]=$ver
  ST[active_metrics]=$naddr
  state_flush
  wait_status_rotated "$naddr"
  if [ "$old_alive" = 1 ]; then
    OLD_PID=$oldpid
    kill -TERM "$oldpid" 2>/dev/null
    deadline=$(($(now_ms) + GRACE_MS + 2000))
    while kill -0 "$oldpid" 2>/dev/null; do
      if [ "$SHUTDOWN" = 1 ]; then return 0; fi
      if [ "$(now_ms)" -ge "$deadline" ]; then kill -KILL "$oldpid" 2>/dev/null; break; fi
      nap 50
    done
    wait "$oldpid" 2>/dev/null
    OLD_PID=""
  fi
  rm -f "$FAILED_DIR/$ver"
  mark_good "$ver"
  ST[last_result]=switched:$ver
  state_flush
  prune_bin
  log "phase=switch-end decision=adopted version=$ver dur_ms=$(($(now_ms) - t0)) old=$oldver old_stopped=$old_alive"
}

# ---- release check (runs in a background job) -----------------------------------------------
result() { printf 'last_result=%s\n' "$1" >"$RESULT_FILE"; }

check_job() {
  local t0 body rc tag ver arch asset sums url tmp dl got dest stage
  ALERT_SYNC=1
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    log "phase=check decision=skip reason=another-check-running"
    result skipped-locked
    exit 3
  fi
  t0=$(now_ms)
  log "phase=check-start running=${ST[version]} blocked=${ST[blocked_versions]:-none}"
  # every curl here runs as a background job under wait, so a SIGTERM from shutdown_all is acted on at once
  dl=""
  tmp=""
  trap 'if [ -n "$dl" ]; then kill "$dl" 2>/dev/null; fi; rm -f "$tmp"; exit 143' TERM
  tmp=$(mktemp "$STATE_DIR/download.XXXXXX") || exit 1
  curl -sS --fail -L ${PIN[@]+"${PIN[@]}"} --max-time "$CHECK_TIMEOUT" -H 'Accept: application/vnd.github+json' -o "$tmp" "$RELEASE_BASE" 2>"$tmp.err" &
  dl=$!
  wait "$dl"
  rc=$?
  dl=""
  body=$(cat "$tmp" "$tmp.err" 2>/dev/null)
  rm -f "$tmp" "$tmp.err"
  tmp=""
  if [ "$rc" -ne 0 ]; then
    log "phase=check-api rc=$rc dur_ms=$(($(now_ms) - t0)) err=$body"
    alert "release-api" "release check could not read the release API (rc=$rc)"
    result api-unreachable
    exit 1
  fi
  tag=$(printf '%s\n' "$body" | grep -o '"tag_name": *"[^"]*"' | head -n1 | sed 's/.*: *"\(.*\)"/\1/')
  ver=${tag#v}
  case "$ver" in
    '' | *[!0-9.]* | .*) alert "release-tag" "release API returned an unusable tag"; result bad-tag; exit 1 ;;
  esac
  case "${CF_UNAME_M:-$(uname -m)}" in
    x86_64) arch=amd64 ;;
    aarch64 | arm64) arch=arm64 ;;
    *) alert "arch" "unknown architecture ${CF_UNAME_M:-$(uname -m)}, cannot pick a cloudflared asset"; result unknown-arch; exit 1 ;;
  esac
  asset=cloudflared-linux-$arch
  if ! ver_gt "$ver" "${ST[version]}"; then log "phase=check decision=skip reason=not-newer tag=$ver running=${ST[version]}"; result "up-to-date:$ver"; exit 0; fi
  if is_blocked "$ver"; then log "phase=check decision=skip reason=blocked tag=$ver"; result "blocked:$ver"; exit 0; fi
  sums=""
  if printf '%s' "$body" | grep -q '### SHA256 Checksums:'; then
    sums=$(printf '%s' "$body" | grep -o "$asset: *[0-9a-f]\{64\}" | head -n1 | sed 's/.*: *//')
  fi
  if [ -z "$sums" ]; then
    alert "checksum-$ver" "no sha256 checksum for $asset in release $ver, not downloading"
    result checksum-missing
    exit 1
  fi
  dest=$BIN_DIR/$ver
  if [ -x "$dest/cloudflared" ] && [ -r "$dest/sha256" ] && [ "$(sha256sum "$dest/cloudflared" | cut -d' ' -f1)" = "$sums" ]; then
    log "phase=check decision=reuse version=$ver"
    printf '%s' "$ver" >"$STAGED_FILE"
    result "staged:$ver"
    exit 0
  fi
  url=$(printf '%s\n' "$body" | grep -o '"browser_download_url": *"[^"]*/'"$asset"'"' | head -n1 | sed 's/.*: *"\(.*\)"/\1/')
  if [ -z "$url" ]; then alert "download-$ver" "release $ver has no $asset download url"; result no-asset; exit 1; fi
  tmp=$(mktemp "$STATE_DIR/download.XXXXXX") || exit 1
  t0=$(now_ms)
  curl -sS --fail -L ${PIN[@]+"${PIN[@]}"} --speed-limit 1024 --speed-time "$SPEED_TIME" --max-time "$DOWNLOAD_TIMEOUT" -o "$tmp" "$url" &
  dl=$!
  wait "$dl"
  rc=$?
  log "phase=download version=$ver rc=$rc dur_ms=$(($(now_ms) - t0))"
  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp"
    alert "download-$ver" "download of cloudflared $ver failed or stalled (rc=$rc), nothing installed"
    result download-failed
    exit 1
  fi
  got=$(sha256sum "$tmp" | cut -d' ' -f1)
  if [ "$got" != "$sums" ]; then
    rm -f "$tmp"
    log "phase=verify version=$ver decision=reject reason=sha256-mismatch"
    alert "checksum-$ver" "sha256 mismatch for cloudflared $ver, download discarded"
    result checksum-mismatch
    exit 1
  fi
  chmod 0755 "$tmp"
  stage=$BIN_DIR/.stage.$BASHPID
  rm -rf "$stage"
  mkdir -p "$stage"
  mv -f "$tmp" "$stage/cloudflared"
  printf '%s  cloudflared\n' "$got" >"$stage/sha256"
  rm -rf "${BIN_DIR:?}/$ver"
  mv "$stage" "$BIN_DIR/$ver"
  printf '%s' "$ver" >"$STAGED_FILE"
  result "staged:$ver"
  log "phase=check-end decision=staged version=$ver dur_ms=$(($(now_ms) - t0))"
  exit 0
}

start_check() {
  ST[last_check]=$(fmt_ms "$(now_ms)")
  state_flush
  rm -f "$RESULT_FILE" "$STAGED_FILE"
  check_job &
  CHECK_PID=$!
}

next_check_ms() {
  local n=$FIRST_TIME_MS lc=${ST[last_check]} t
  if [ -n "$lc" ]; then
    t=$((${lc/./} + CHECK_INTERVAL_MS))
    if [ "$t" -gt "$n" ]; then n=$t; fi
  fi
  printf '%s' "$n"
}

manage_check() {
  local staged
  if [ -n "$CHECK_PID" ]; then
    if kill -0 "$CHECK_PID" 2>/dev/null; then return 0; fi
    wait "$CHECK_PID" 2>/dev/null
    CHECK_PID=""
    ST[last_result]=$(sed -n 's/^last_result=//p' "$RESULT_FILE" 2>/dev/null | head -n1)
    staged=$(cat "$STAGED_FILE" 2>/dev/null)
    rm -f "$STAGED_FILE"
    state_flush
    if [ -n "$staged" ]; then do_switch "$staged"; fi
    return 0
  fi
  if [ "$(now_ms)" -ge "$(next_check_ms)" ]; then start_check; fi
  return 0
}

# ---- run / shutdown -------------------------------------------------------------------------
shutdown_all() {
  local p deadline alive
  log "phase=shutdown signal=received active=$ACTIVE_PID new=${NEW_PID:-none}"
  for p in "$ACTIVE_PID" "$NEW_PID" "$CHECK_PID" "$OLD_PID"; do
    if [ -n "$p" ]; then kill -TERM "$p" 2>/dev/null; fi
  done
  deadline=$(($(now_ms) + GRACE_MS))
  while :; do
    alive=0
    for p in "$ACTIVE_PID" "$NEW_PID" "$CHECK_PID" "$OLD_PID"; do
      if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then alive=1; fi
    done
    if [ "$alive" = 0 ] || [ "$(now_ms)" -ge "$deadline" ]; then break; fi
    sleep 0.05
  done
  for p in "$ACTIVE_PID" "$NEW_PID" "$CHECK_PID" "$OLD_PID"; do
    if [ -n "$p" ]; then kill -KILL "$p" 2>/dev/null; fi
  done
  if [ -n "$HB_PID" ]; then kill -TERM "$HB_PID" 2>/dev/null; fi
  log "phase=shutdown rc=0"
  exit 0
}

run_supervisor() {
  if [ -n "${CF_DRILL:-}" ]; then
    if [ "$CF_DRILL" != fail-new ]; then die 2 "unknown CF_DRILL=$CF_DRILL"; fi
    if [ "$STATE_DIR_EXPLICIT" != 1 ] || [ "$(realpath -m -- "$STATE_DIR")" = "$(realpath -m -- "$DEFAULT_STATE_DIR")" ]; then
      die 2 "CF_DRILL needs CF_STATE_DIR set explicitly to a non-production path"
    fi
  fi
  if [ -z "${TUNNEL_TOKEN:-}" ]; then
    if [ -z "${TUNNEL_TOKEN_FILE:-}" ] || [ ! -r "$TUNNEL_TOKEN_FILE" ] || [ ! -s "$TUNNEL_TOKEN_FILE" ]; then
      die 2 "no TUNNEL_TOKEN and no readable TUNNEL_TOKEN_FILE; refusing to start"
    fi
  fi
  # hand the token to cloudflared as an explicit path flag (never its contents); the env var must not
  # stay in the child env beside it
  TOKEN_ARGS=()
  if [ -z "${TUNNEL_TOKEN:-}" ]; then TOKEN_ARGS=(--token-file "$TUNNEL_TOKEN_FILE"); fi
  unset TUNNEL_TOKEN_FILE
  mkdir -p "$STATE_DIR" "$BIN_DIR" "$GOOD_DIR" "$FAILED_DIR" "$ALERT_DIR" || die 1 "cannot create state dirs under $STATE_DIR"
  trap 'SHUTDOWN=1' TERM INT
  # leftovers of a killed check or alert (partial downloads, staging dirs, webhook curl configs)
  rm -rf "${BIN_DIR:?}"/.stage.*
  rm -f "${STATE_DIR:?}"/download.* "${STATE_DIR:?}"/webhook.*
  log "phase=boot state_dir=$STATE_DIR alerts=$ALERTS drill=${CF_DRILL:-off} expected=$EXPECTED"
  state_load
  select_binary || die 1 "no usable cloudflared binary (volume empty and no baked fallback at $BAKED_BIN)"
  ACTIVE_BIN=$SEL_BIN
  ACTIVE_VER=$SEL_VER
  ACTIVE_ADDR=$METRICS_A
  FIRST_START_MS=$(($(now_ms) + FIRST_DELAY_MS))
  FIRST_TIME_MS=$FIRST_START_MS
  start_active
  start_heartbeat
  while [ "$SHUTDOWN" = 0 ]; do
    monitor_active
    if [ "$SHUTDOWN" = 1 ]; then break; fi
    manage_check
    nap "$POLL_MS"
  done
  shutdown_all
}

run_health() {
  local ts am age n
  if [ ! -r "$STATUS_FILE" ]; then echo "health: status file missing"; exit 1; fi
  ts=$(sed -n 's/^timestamp=//p' "$STATUS_FILE" | head -n1)
  am=$(sed -n 's/^active_metrics=//p' "$STATUS_FILE" | head -n1)
  if [[ ! $ts =~ ^[0-9]+\.[0-9]{3}$ ]]; then echo "health: unreadable timestamp"; exit 1; fi
  age=$(($(now_ms) - ${ts/./}))
  if [ "$age" -lt 0 ] || [ "$age" -ge $((3 * HEALTH_MS)) ]; then echo "health: status stale (${age}ms)"; exit 1; fi
  if [ -z "$am" ]; then echo "health: no active_metrics"; exit 1; fi
  n=$(ready_count "$am")
  if [ "$n" -lt "$EXPECTED" ]; then echo "health: ready=$n < $EXPECTED"; exit 1; fi
  echo "health: ok ready=$n"
}

run_test_alert() {
  mkdir -p "$STATE_DIR" || die 1 "cannot create $STATE_DIR"
  if [ "$ALERTS" = disabled ]; then
    echo "alerts=disabled"
    log "phase=test-alert rc=1 reason=no-webhook-file file=$WEBHOOK_FILE"
    exit 1
  fi
  if post_webhook "cloudflared-supervisor test alert"; then
    echo "alerts=enabled"
    exit 0
  fi
  echo "alerts=enabled post=failed"
  exit 1
}

load_config
case "${1:-}" in
  --health) run_health ;;
  --test-alert) run_test_alert ;;
  '') run_supervisor ;;
  *) echo "usage: cloudflared-supervisor.sh [--health | --test-alert]" >&2; exit 2 ;;
esac
