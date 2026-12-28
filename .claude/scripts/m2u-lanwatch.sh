#!/usr/bin/env bash
# m2u-lanwatch.sh: LAN watcher for giovanni-mbookair, run on pdxrpi0 (path B, independent of the laptop's Tailscale and Claude)
#
# Plan: plans/stronghold/open/mbookair-ubuntu-conversion (Step 6; Design contracts: "Outside watchers" and "State files").
# Installed on pdxrpi0 as /usr/local/sbin/m2u-lanwatch.sh by `make m2u-lanwatch ARGS=start` and run by the persistent
# m2u-lanwatch.service (Restart=always, root). Nothing here is tracked with a real address: the unit reads WIRED_MAC, WIFI_IP and
# GATEWAY from /etc/m2u-lanwatch.env (root 0600, written from ~/backups/giovanni-mbookair/m2u-lan.env by the make target).
#
# Usage: m2u-lanwatch.sh [--once|--check] <WIRED_MAC> <WIFI_IP> <GATEWAY>
#        m2u-lanwatch.sh [--once|--check] --env-file <file>   (the installed unit: WIRED_MAC=, WIFI_IP=, GATEWAY= lines, root 0600)
#   WIRED_MAC  the laptop's wired adapter MAC (aa:bb:cc:dd:ee:ff). There is no DHCP reservation (Step 1 decision), so each round the
#              wired IP is resolved from the Pi's neighbour table (`ip -4 neigh`); a miss or a dead entry triggers one bounded ping
#              sweep of the gateway's /24 and a second lookup. "MAC not found" is its own reason (never silently treated as up).
#   WIFI_IP, GATEWAY  IPv4 (the gateway is only a Pi-side sanity probe: a down gateway is its own down reason).
#   --once     run one round and exit (state persists in the log dir, so repeated --once calls behave like the loop); tests use it
#   --check    verify the install (tools, key, known_hosts, webhook file, args) without probing; rc 1 when anything is missing
# Every 15 s: ping the wired IP and the Wi-Fi IP, ping the gateway, read the :22 banner on the wired IP. Every 60 s (and at once
#   when the wired IP changes): path B login (ssh -n, BatchMode, ConnectTimeout=8, absolute -i / UserKnownHostsFile, user owner)
#   running a fixed read-only status. Path B is a success when ssh connects and the first output line is a boot id, whatever the
#   remote exit status (the remote command ends with `; true`); the unit states it prints are recorded, never judged.
# Host key: the wired IP is dynamic, so the laptop's key is pinned under the alias `giovanni-mbookair` (-o HostKeyAlias) in
#   known_hosts_m2u; Step 7 pins it with `ssh-keyscan`/`ssh-keygen -H` style tooling under THAT name, never under an address.
# Classes of one round: up (wired alive, :22 banner ok, path B not failing) | degraded (wired down but Wi-Fi up, or wired alive with
#   ssh/path B failing) | fail (nothing answers). State: up -> down only after 3 consecutive fail rounds (about 45 s); degraded and
#   up change at once. This matches the Step 5 gate classes (only `up` is green).
# Output: one JSON line per 15 s round (every round, each with its own `epoch`) in $LOG_DIR/lanwatch.jsonl (root 0644, rotated at
#   4 MB to lanwatch.jsonl.1) and on stdout (journald). Diagnostics go to stderr with timestamps, rc and duration per external phase.
#   The JSON never carries an IP or a MAC.
# Webhook: transitions (state changes, boot-id changes) are queued and posted to the shared drift-check webhook
#   ($WEBHOOK_FILE, /etc/platform/cloudflared.webhook, root 0600). At most 1 DELIVERED post per 5 min per state (boot changes have
#   their own slot); a failed post (non-2xx, curl error, timeout 8) stays queued, does not consume the slot and is retried on the
#   next round. The URL is read from the file at post time, passed on curl's stdin, and never logged.
# Env overrides (tests only): M2UW_LOG_DIR M2UW_WEBHOOK_FILE M2UW_KEY M2UW_KNOWN_HOSTS M2UW_NOW M2UW_TCP_CMD M2UW_MAX_ROUNDS
#   M2UW_ROUND_S M2UW_PATHB_S M2UW_POST_GAP_S. Honoured only with M2UW_TEST=1; any other M2UW_* variable without it makes the script
#   refuse with rc 2, and M2UW_TEST=1 is refused under uid 0.
# Exit: 0 ok | 1 --check failed | 2 usage

set -uo pipefail
export LC_ALL=C
umask 022

# ---- env override guard ---------------------------------------------------------------------------------------------------------
if [ "${M2UW_TEST:-}" != 1 ]; then
  _stray="$(compgen -e | grep -E '^M2UW_' | grep -vxE 'M2UW_TEST' | tr '\n' ' ' || true)"
  if [ -n "$_stray" ]; then
    printf 'm2u-lanwatch: refusing: test-only override variable(s) set without M2UW_TEST=1: %s\n' "$_stray" >&2
    exit 2
  fi
  unset _stray
elif [ "$(id -u)" = 0 ]; then
  printf 'm2u-lanwatch: refusing: M2UW_TEST=1 under uid 0\n' >&2
  exit 2
fi

LOG_DIR="${M2UW_LOG_DIR:-/var/log/m2u-lanwatch}"
WEBHOOK_FILE="${M2UW_WEBHOOK_FILE:-/etc/platform/cloudflared.webhook}"
KEY_FILE="${M2UW_KEY:-/home/gowner/.ssh/id_m2u_ed25519}"
KNOWN_HOSTS="${M2UW_KNOWN_HOSTS:-/home/gowner/.ssh/known_hosts_m2u}"
TCP_CMD="${M2UW_TCP_CMD:-}"
ROUND_S="${M2UW_ROUND_S:-15}"
PATHB_S="${M2UW_PATHB_S:-60}"
POST_GAP_S="${M2UW_POST_GAP_S:-300}"
MAX_ROUNDS="${M2UW_MAX_ROUNDS:-0}"
REMOTE_USER="owner"
HOST_LABEL="giovanni-mbookair"
FAIL_LIMIT=3
JSONL="$LOG_DIR/lanwatch.jsonl"
STATE_FILE="$LOG_DIR/state.env"
QUEUE_FILE="$LOG_DIR/pending.q"
JSONL_MAX=4194304
QUEUE_MAX=20

# fixed read-only status: first line is the boot id, then labelled lines; ends with `; true` so the exit status never matters
REMOTE_CMD='cat /proc/sys/kernel/random/boot_id; uptime; ip route show default | sed "s/^/route: /"; for u in NetworkManager ssh.socket tailscaled docker m2u-guard.timer; do echo "unit $u $(systemctl is-active $u 2>&1 | head -n 1)"; done; tail -n 3 /var/log/m2u/watch.log 2>&1 | sed "s/^/watch: /"; true'

# ---- helpers --------------------------------------------------------------------------------------------------------------------
err() { printf 'm2u-lanwatch: %s\n' "$*" >&2; }
now() { if [ "${M2UW_TEST:-}" = 1 ] && [ -n "${M2UW_NOW:-}" ]; then printf '%s' "$M2UW_NOW"; else date +%s; fi; }
utc() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
log() { printf '%s m2u-lanwatch[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$$" "$*" >&2; }
is_ipv4() {
  local ip="$1" o
  [[ "$ip" =~ ^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$ ]] || return 1
  for o in "${BASH_REMATCH[@]:1}"; do [ "$o" -le 255 ] || return 1; done
}
is_mac() { [[ "$1" =~ ^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$ ]]; }
is_uint() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; esac; }
clean() { printf '%s' "$1" | tr -cd 'A-Za-z0-9 ._:=,/()+-'; } # JSON-safe and message-safe text (no quotes, backslashes or newlines)
bool() { if [ "$1" = 1 ]; then printf true; else printf false; fi; }

usage() {
  err "usage: m2u-lanwatch.sh [--once|--check] <WIRED_MAC> <WIFI_IP> <GATEWAY>"
  exit 2
}

# ---- arguments (validated before any probe runs) -----------------------------------------------------------------------------------
MODE=loop
if [ "${1:-}" = --once ] || [ "${1:-}" = --check ]; then
  MODE="${1#--}"
  shift
fi
if [ "${1:-}" = --env-file ] && [ "$#" -eq 2 ]; then
  # the installed unit passes its root 0600 env file: KEY=value lines, parsed (never sourced)
  [ -r "$2" ] || { err "env file $2 is missing or unreadable"; exit 2; }
  set -- "$(sed -n 's/^WIRED_MAC=//p' "$2" | head -n 1)" "$(sed -n 's/^WIFI_IP=//p' "$2" | head -n 1)" "$(sed -n 's/^GATEWAY=//p' "$2" | head -n 1)"
fi
[ "$#" -eq 3 ] || usage
WIRED_MAC="${1,,}"
WIFI_IP="$2"
GATEWAY="$3"
is_mac "$WIRED_MAC" || { err "WIRED_MAC is not a MAC address"; exit 2; }
is_ipv4 "$WIFI_IP" || { err "WIFI_IP is not an IPv4 address"; exit 2; }
is_ipv4 "$GATEWAY" || { err "GATEWAY is not an IPv4 address"; exit 2; }
for _n in "$ROUND_S" "$PATHB_S" "$POST_GAP_S" "$MAX_ROUNDS"; do is_uint "$_n" || { err "numeric override is not a number"; exit 2; }; done
[ "$ROUND_S" -gt 0 ] || { err "round interval must be > 0"; exit 2; }

# ---- check mode ------------------------------------------------------------------------------------------------------------------
cmd_check() {
  local bad=0 t m
  for t in ip ping curl timeout ssh awk sed tr date flock sync; do
    if command -v "$t" >/dev/null 2>&1; then printf 'ok: %s present\n' "$t"; else printf 'FAIL: %s missing\n' "$t"; bad=1; fi
  done
  if [ -r "$KEY_FILE" ]; then
    m="$(stat -c %a "$KEY_FILE" 2>/dev/null || echo 0)"
    if [ $((8#$m & 8#077)) -eq 0 ]; then printf 'ok: path B key present, mode %s\n' "$m"; else printf 'FAIL: path B key mode %s is not 0600\n' "$m"; bad=1; fi
  else printf 'FAIL: path B key %s missing or unreadable\n' "$KEY_FILE"; bad=1; fi
  if [ -s "$KNOWN_HOSTS" ]; then printf 'ok: known_hosts present\n'; else printf 'FAIL: known_hosts %s missing or empty (pin the laptop host key first)\n' "$KNOWN_HOSTS"; bad=1; fi
  if [ -s "$WEBHOOK_FILE" ] && [ -r "$WEBHOOK_FILE" ]; then
    m="$(stat -c %a "$WEBHOOK_FILE" 2>/dev/null || echo 0)"
    if [ $((8#$m & 8#077)) -eq 0 ]; then printf 'ok: webhook file present, mode %s\n' "$m"; else printf 'FAIL: webhook file mode %s is not 0600\n' "$m"; bad=1; fi
  else printf 'FAIL: webhook file %s missing, empty or unreadable\n' "$WEBHOOK_FILE"; bad=1; fi
  if install -d -m 0755 "$LOG_DIR" 2>/dev/null; then printf 'ok: log dir writable\n'; else printf 'FAIL: cannot create %s\n' "$LOG_DIR"; bad=1; fi
  return "$bad"
}
if [ "$MODE" = check ]; then
  cmd_check
  exit $?
fi

# ---- state file (key=value, parsed, never sourced) ---------------------------------------------------------------------------------
declare -A ST=()
st_load() {
  local line
  ST=([state]=unknown [fails]=0 [wired_ip]="" [pathb]=unknown [pathb_epoch]=0 [pathb_reason]="" [boot_id]="" [last_sweep]=0 [post_fails]=0)
  [ -r "$STATE_FILE" ] || return 0
  while IFS= read -r line; do
    [[ "$line" =~ ^([a-z_0-9]+)=([A-Za-z0-9._:,-]*)$ ]] && ST["${BASH_REMATCH[1]}"]="${BASH_REMATCH[2]}"
  done <"$STATE_FILE"
  # semantic validation: a corrupt or truncated file must never become a bogus previous state; numbers are forced to decimal
  case "${ST[state]}" in unknown | up | degraded | down) ;; *) ST[state]=unknown ;; esac
  case "${ST[pathb]}" in unknown | ok | fail | none) ;; *) ST[pathb]=unknown ;; esac
  is_uint "${ST[fails]}" && ST[fails]=$((10#${ST[fails]})) || ST[fails]=0
  is_uint "${ST[pathb_epoch]}" && ST[pathb_epoch]=$((10#${ST[pathb_epoch]})) || ST[pathb_epoch]=0
  is_uint "${ST[last_sweep]:-}" && ST[last_sweep]=$((10#${ST[last_sweep]})) || ST[last_sweep]=0
  is_uint "${ST[post_fails]:-}" && ST[post_fails]=$((10#${ST[post_fails]})) || ST[post_fails]=0
  if [ -n "${ST[boot_id]}" ] && [[ ! "${ST[boot_id]}" =~ ^[0-9a-f-]{36}$ ]]; then ST[boot_id]=""; fi
  return 0
}
st_save() {
  local k tmp="$STATE_FILE.tmp.$$"
  : >"$tmp" || return 1
  for k in "${!ST[@]}"; do printf '%s=%s\n' "$k" "${ST[$k]}" >>"$tmp"; done
  sync "$tmp" 2>/dev/null || true # the Pi runs from a USB disk behind power cuts
  chmod 0644 "$tmp" && mv -f "$tmp" "$STATE_FILE"
}

# ---- webhook queue ---------------------------------------------------------------------------------------------------------------
queue_add() { # <key> <text>
  local tmp="$QUEUE_FILE.tmp.$$"
  { [ -r "$QUEUE_FILE" ] && cat "$QUEUE_FILE"; printf '%s\t%s\t%s\n' "$1" "$(now)" "$(clean "$2")"; } | tail -n "$QUEUE_MAX" >"$tmp" || return 1
  chmod 0644 "$tmp" && mv -f "$tmp" "$QUEUE_FILE"
}

post_webhook() { # <text>: the URL travels on curl's stdin config, never argv, a log or the JSON
  local url text out rc t0=$SECONDS
  url="$(head -n1 "$WEBHOOK_FILE" 2>/dev/null | tr -d '\r\n')"
  if [ -z "$url" ]; then log "phase=webhook rc=1 reason=no-url"; return 1; fi
  if [ $((8#$(stat -c %a "$WEBHOOK_FILE" 2>/dev/null || echo 777) & 8#077)) -ne 0 ]; then
    log "phase=webhook rc=1 reason=webhook-file-accessible-to-group-or-others (need 0600)"
    return 1
  fi
  if [[ ! $url =~ ^https://[A-Za-z0-9._~:/?#@!\&\'\(\)*+,\;=%-]+$ ]]; then
    log "phase=webhook rc=1 reason=webhook-url-not-a-plain-https-url"
    return 1
  fi
  text="$(printf '%s' "[m2u-lanwatch] $1" | tr -cd 'A-Za-z0-9 .,:;_/=()[]+~-')"
  text="${text:0:1900}"
  out="$(printf 'url = "%s"\nheader = "Content-Type: application/json"\ndata = "{\\"content\\":\\"%s\\"}"\n' "$url" "$text" |
    timeout 8 curl -sS --fail --proto '=https' --max-time 6 -o /dev/null -K - 2>&1)"
  rc=$?
  out="$(printf '%s' "${out//"$url"/***}" | sed -E 's#https?://[^ ]+#<url>#g' | tr -d '\r\n' | cut -c1-200)"
  log "phase=webhook rc=$rc dur=$((SECONDS - t0))s err=${out:-none}"
  return "$rc"
}

deliver_pending() {
  [ -s "$QUEUE_FILE" ] || return 0
  local key at text last keep=() stop=0 line n
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    if [ "$stop" = 1 ]; then keep+=("$line"); continue; fi
    IFS=$'\t' read -r key at text <<<"$line"
    last="${ST[last_post_$key]:-0}"
    is_uint "$last" || last=0
    n="$(now)"
    # a clock stepped backwards (n < last) never suppresses a post
    if [ "$last" -gt 0 ] && [ "$n" -ge "$last" ] && [ $((n - last)) -lt "$POST_GAP_S" ]; then
      keep+=("$line")
      continue
    fi
    if post_webhook "$text (event $(utc "$at"))"; then
      ST["last_post_$key"]="$n"
      ST[post_fails]=0
    else
      ST[post_fails]=$((ST[post_fails] + 1))
      keep+=("$line")
      stop=1 # the uplink is probably down: do not burn 8 s per queued entry
    fi
  done <"$QUEUE_FILE"
  local tmp="$QUEUE_FILE.tmp.$$"
  if [ "${#keep[@]}" -gt 0 ]; then printf '%s\n' "${keep[@]}" >"$tmp"; else : >"$tmp"; fi
  chmod 0644 "$tmp" && mv -f "$tmp" "$QUEUE_FILE"
}

# ---- probes (each external call under a timeout) -------------------------------------------------------------------------------------
ping_ok() { timeout 5 ping -n -c 1 -W 2 "$1" >/dev/null 2>&1; }
tcp_ok() { # <ip>: the :22 banner starts with SSH-
  local out
  if [ "${M2UW_TEST:-}" = 1 ] && [ -n "$TCP_CMD" ]; then
    out="$(timeout 5 "$TCP_CMD" "$1" 22 2>/dev/null | head -n 1)" || true
  else
    out="$(timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/22" && IFS= read -r -t 3 line <&3 && printf "%s" "$line"' "$1" 2>/dev/null)" || true
  fi
  [[ "$out" == SSH-* ]]
}
neigh_candidates() { # IPv4 addresses the neighbour table holds for the wired MAC (not FAILED/INCOMPLETE), at most 3
  timeout 5 ip -4 neigh show 2>/dev/null | awk -v mac="$WIRED_MAC" '
    { m = ""; for (i = 1; i < NF; i++) if ($i == "lladdr") m = tolower($(i + 1))
      if (m == mac && $NF != "FAILED" && $NF != "INCOMPLETE") print $1 }' | head -n 3
}
sweep() { # one bounded ping sweep of the gateway /24 so a moved or expired neighbour entry reappears
  local base="${GATEWAY%.*}" i
  for i in $(seq 1 254); do timeout 3 ping -n -c 1 -W 1 "$base.$i" >/dev/null 2>&1 & done
  wait
}

W_IP="" W_FOUND=0 W_PING=0 W_TCP=0 NOW_T=0
SWEEP_GAP_S=60
resolve_wired() { # sets W_IP W_FOUND (a neighbour entry exists) W_PING W_TCP for the best candidate
  local pass ip cands
  W_IP="" W_FOUND=0 W_PING=0 W_TCP=0
  for pass in 1 2; do
    mapfile -t cands < <(neigh_candidates)
    for ip in "${cands[@]}"; do
      is_ipv4 "$ip" || continue
      W_FOUND=1
      [ -n "$W_IP" ] || W_IP="$ip"
      W_PING=0 W_TCP=0
      ping_ok "$ip" && W_PING=1
      tcp_ok "$ip" && W_TCP=1
      if [ "$W_PING" = 1 ] || [ "$W_TCP" = 1 ]; then
        # ARP flux guard: the probe may have been answered over Wi-Fi for the wired address; the neighbour entry (refreshed by the
        # probe itself) must still carry the wired MAC, else the wired side is not alive
        if neigh_candidates | grep -qx "$ip"; then W_IP="$ip"; return 0; fi
        log "wired address answered but its neighbour entry no longer carries the wired MAC (ARP flux): not counted as wired"
        W_PING=0 W_TCP=0
      fi
    done
    if [ "$pass" = 1 ]; then
      # one sweep per SWEEP_GAP_S at most: with the laptop off every round would otherwise fork 254 pings
      if [ "$NOW_T" -lt "${ST[last_sweep]}" ] || [ $((NOW_T - ST[last_sweep])) -ge "$SWEEP_GAP_S" ]; then
        ST[last_sweep]="$NOW_T"
        sweep
      else
        break
      fi
    fi
  done
  W_PING=0 W_TCP=0
}

PB_RESULT="" PB_REASON="" PB_BOOT="" UNITS_JSON="{}"
path_b() { # <wired ip>: sets PB_RESULT ok|fail, PB_REASON, PB_BOOT, UNITS_JSON
  local ip="$1" out rc t0=$SECONDS first line name state units="" errf sshe
  PB_RESULT=fail PB_REASON="" PB_BOOT="" UNITS_JSON="{}"
  if [ ! -r "$KEY_FILE" ]; then PB_REASON="pathb-key-missing"; log "phase=pathb rc=1 reason=$PB_REASON"; return 0; fi
  # HostKeyAlias: the wired IP is dynamic (no DHCP reservation), so the pinned host key is keyed by the alias, not the address
  errf="$LOG_DIR/.ssh.err.$$"
  out="$(timeout 20 ssh -n -F /dev/null -o BatchMode=yes -o ConnectTimeout=8 -o ProxyCommand=none -o IdentitiesOnly=yes \
    -o StrictHostKeyChecking=yes -o HostKeyAlias="$HOST_LABEL" -o UserKnownHostsFile="$KNOWN_HOSTS" -o GlobalKnownHostsFile=/dev/null \
    -o UpdateHostKeys=no -o CheckHostIP=no -o LogLevel=ERROR \
    -i "$KEY_FILE" "$REMOTE_USER@$ip" "$REMOTE_CMD" 2>"$errf")"
  rc=$?
  sshe="$(head -n 1 "$errf" 2>/dev/null | sed -E 's/[0-9]{1,3}(\.[0-9]{1,3}){3}/<ip>/g; s/([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}/<mac>/g' | tr -cd 'A-Za-z0-9 ._:=,/()<>+-' | cut -c1-160)"
  rm -f "$errf"
  first="$(printf '%s\n' "$out" | head -n 1)"
  if [[ "$first" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
    PB_RESULT=ok PB_BOOT="$first" PB_REASON="ok"
    while IFS= read -r line; do
      if [[ "$line" =~ ^unit\ ([A-Za-z0-9._-]+)\ ([a-z-]+)$ ]]; then
        name="${BASH_REMATCH[1]}" state="${BASH_REMATCH[2]}"
        units+="${units:+,}\"$name\":\"$state\""
      fi
    done <<<"$out"
    UNITS_JSON="{$units}"
  else
    PB_REASON="pathb-login-failed"
    case "$rc:$sshe" in
      124:*) PB_REASON="pathb-timeout" ;;
      *"Host key verification failed"*) PB_REASON="pathb-hostkey" ;;
      *"Permission denied"*) PB_REASON="pathb-auth" ;;
    esac
  fi
  log "phase=pathb rc=$rc result=$PB_RESULT reason=$PB_REASON dur=$((SECONDS - t0))s err=${sshe:-none}"
}

# ---- one round ---------------------------------------------------------------------------------------------------------------------
round() {
  local t0=$SECONDS n wifi=0 gw=0 prev class reason new_state line ts boot_changed=0 pb_run=0 old_boot qlen
  n="$(now)"
  NOW_T="$n"
  install -d -m 0755 "$LOG_DIR" || { err "cannot create $LOG_DIR"; return 1; }
  # one round at a time: a manual --once beside the running unit must not race on the state and queue files
  exec 9>"$LOG_DIR/.lock" && flock -w 30 9 || { err "cannot take $LOG_DIR/.lock"; return 1; }
  rm -f "$LOG_DIR"/*.tmp.* 2>/dev/null || true
  st_load
  old_boot="${ST[boot_id]}"
  prev="${ST[state]}"
  is_uint "${ST[fails]}" || ST[fails]=0
  is_uint "${ST[pathb_epoch]}" || ST[pathb_epoch]=0

  ping_ok "$WIFI_IP" && wifi=1
  ping_ok "$GATEWAY" && gw=1
  resolve_wired

  # path B: due every PATHB_S, and at once when the wired IP changed or the wired side just came back
  if [ "$W_PING" = 1 ] || [ "$W_TCP" = 1 ]; then
    if [ "$W_IP" != "${ST[wired_ip]}" ]; then ST[pathb]=unknown ST[pathb_epoch]=0; fi
    # a clock stepped backwards (n < pathb_epoch) makes path B due at once instead of serving a cached result
    if [ "${ST[pathb_epoch]}" = 0 ] || [ "$n" -lt "${ST[pathb_epoch]}" ] || [ $((n - ST[pathb_epoch])) -ge "$PATHB_S" ]; then pb_run=1; fi
    if [ "$pb_run" = 1 ]; then
      path_b "$W_IP"
      ST[pathb]="$PB_RESULT" ST[pathb_epoch]="$n" ST[pathb_reason]="$PB_REASON"
      if [ "$PB_RESULT" = ok ]; then
        if [ -n "${ST[boot_id]}" ] && [ "${ST[boot_id]}" != "$PB_BOOT" ]; then boot_changed=1; fi
        ST[boot_id]="$PB_BOOT"
      fi
    else
      UNITS_JSON="{}"
    fi
  else
    ST[pathb]=none ST[pathb_epoch]=0 ST[pathb_reason]=""
    UNITS_JSON="{}"
  fi
  ST[wired_ip]="$W_IP"

  # classify this round
  if [ "$W_PING" = 1 ] || [ "$W_TCP" = 1 ]; then
    if [ "$W_TCP" = 1 ] && [ "${ST[pathb]}" != fail ]; then
      class=up reason=ok
    elif [ "$W_TCP" != 1 ]; then
      class=degraded reason=wired-ssh-failing
    else
      class=degraded reason="${ST[pathb_reason]:-pathb-login-failed}"
    fi
  elif [ "$wifi" = 1 ]; then
    class=degraded
    if [ "$W_FOUND" = 1 ]; then reason=wired-down-wifi-up; else reason=mac-not-found-wifi-up; fi
  else
    class=fail
    if [ "$gw" != 1 ]; then reason=gateway-unreachable
    elif [ "$W_FOUND" != 1 ]; then reason=mac-not-found
    else reason=all-probes-failing; fi
  fi

  # state machine: only 3 consecutive fail rounds take the state to down
  new_state="$prev"
  case "$class" in
    up | degraded) ST[fails]=0; new_state="$class" ;;
    fail)
      ST[fails]=$((ST[fails] + 1))
      if [ "${ST[fails]}" -ge "$FAIL_LIMIT" ]; then new_state=down; fi
      ;;
  esac
  if [ "$new_state" != "$prev" ]; then
    # the transition is committed only once its alert is queued, so a full disk retries it next round instead of losing it
    if queue_add "state_$new_state" "$HOST_LABEL state $prev to $new_state reason=$reason"; then
      ST[state]="$new_state"
      log "transition $prev -> $new_state reason=$reason fails=${ST[fails]}"
    else
      log "cannot queue the $prev -> $new_state alert: the transition is retried next round"
    fi
  fi
  if [ "$boot_changed" = 1 ]; then
    if queue_add boot "$HOST_LABEL boot id changed (rebooted or replaced)"; then
      log "boot id changed"
    else
      ST[boot_id]="$old_boot"
      log "cannot queue the boot id alert: retried next round"
    fi
  fi
  st_save || err "cannot write $STATE_FILE" # state first: a slow webhook must not delay or lose the committed transition
  deliver_pending
  qlen=0
  [ -s "$QUEUE_FILE" ] && qlen="$(wc -l <"$QUEUE_FILE")"

  # JSON line: one per round, its own epoch, no IP or MAC
  ts="$(utc "$n")"
  line="$(printf '{"ts":"%s","epoch":%s,"state":"%s","class":"%s","reason":"%s","fails":%s,"wired_found":%s,"wired_ping":%s,"wired_tcp22":%s,"wifi_ping":%s,"gateway_ping":%s,"pathb":"%s","pathb_ran":%s,"boot_id":"%s","units":%s,"queue_len":%s,"post_fails":%s,"dur_s":%s}' \
    "$ts" "$n" "${ST[state]}" "$class" "$reason" "${ST[fails]}" "$(bool "$W_FOUND")" "$(bool "$W_PING")" "$(bool "$W_TCP")" "$(bool "$wifi")" \
    "$(bool "$gw")" "${ST[pathb]}" "$(bool "$pb_run")" "${ST[boot_id]}" "$UNITS_JSON" "$qlen" "${ST[post_fails]}" "$((SECONDS - t0))")"
  if [ -f "$JSONL" ] && [ "$(stat -c %s "$JSONL" 2>/dev/null || echo 0)" -ge "$JSONL_MAX" ]; then mv -f "$JSONL" "$JSONL.1"; fi
  printf '%s\n' "$line" >>"$JSONL" || err "cannot append to $JSONL"
  chmod 0644 "$JSONL" 2>/dev/null || true
  printf '%s\n' "$line"
  st_save || err "cannot write $STATE_FILE"
  exec 9>&-
}

# ---- main ------------------------------------------------------------------------------------------------------------------------
log "start mode=$MODE round=${ROUND_S}s pathb=${PATHB_S}s"
if [ "$MODE" = once ]; then
  round
  exit 0
fi
trap 'log "stop (signal)"; exit 0' TERM INT
rounds=0
while :; do
  t_round=$SECONDS
  round || sleep 5
  rounds=$((rounds + 1))
  if [ "$MAX_ROUNDS" -gt 0 ] && [ "$rounds" -ge "$MAX_ROUNDS" ]; then break; fi
  spent=$((SECONDS - t_round))
  if [ "$spent" -lt "$ROUND_S" ]; then
    sleep $((ROUND_S - spent)) &
    wait $! || true # backgrounded so the TERM trap runs at once
  fi
done
log "end rounds=$rounds"
