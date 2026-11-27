#!/usr/bin/env bash
# cloudflared-drift-check.sh: weekly check that every tunnel host runs a current cloudflared.
#
# Usage: cloudflared-drift-check.sh [--notify] [--hosts <file>]
#        cloudflared-drift-check.sh --test-alert
#        cloudflared-drift-check.sh install-timer
# Data source: the Cloudflare API with a read-only token (Account > Cloudflare Tunnel > Read): the tunnel listing
# (GET /accounts/<id>/cfd_tunnel, paginated; its `connections` field is deprecated and empty) gives name, status and
# id, then each mapped tunnel's GET /accounts/<id>/cfd_tunnel/<tunnel id>/connections gives its connectors (clients);
# the newest connector's version and its active connection count are judged. No host is contacted.
# Docs: https://developers.cloudflare.com/api/resources/zero_trust/subresources/tunnels/subresources/cloudflared/
# A duplicate tunnel name, an unknown tunnel status or 0 active connections count as down. A `FILL-IN-` tunnel name in
# the hosts file is a config error (exit 2, no API call, no alert), and install-timer refuses while one remains.
# Hosts file (default .claude/cloudflared-hosts.txt, tracked, non-secret): `host tunnel-name` per line, `#` comments.
# On every run the script prints the tunnel names the API returned (unmapped ones as info, never an alert).
# Config dir (outside git, default ~/.config/cloudflared-drift): cf-api-token and account-id, each owned by the
# invoking user, non-empty and mode 0600 (anything group/world-accessible is refused), and an optional webhook file.
# Exit code: 1 when a mapped tunnel is missing, down or has no connectors, the latest release is unknown, or a host
# is behind the latest release for longer than CFD_BEHIND_DAYS (the same rule as the behind alert); --notify never
# changes it. Other alerts: ready < EXPECTED_CONNECTIONS, version older than CFD_MAX_AGE_DAYS, release age unknown.
# Env: CFD_HOSTS_FILE, CFD_CONFIG_DIR, CFD_STATE_DIR, CFD_WEBHOOK_FILE, CFD_BEHIND_DAYS (7), CFD_MAX_AGE_DAYS (300),
# EXPECTED_CONNECTIONS (4), CF_REMINDER_SECONDS (86400), CF_CHECK_TIMEOUT (30), CFD_API_BASE is not overridable.
# CFD_PER_PAGE (1000, 1..1000; more than 50 pages fails closed).
# Alerts: with --notify, every alert due in a run (after the per-key dedupe and reminder) goes out as ONE Discord digest
# message, one line per alert, cut at ~1900 chars with a "...and N more" tail; a failed POST marks no key as sent.
# Test seams: CFD_NOW (epoch seconds, honoured only when CFD_TEST=1), CFD_UNIT_DIR (install-timer target).
set -u

SCRIPT_PATH=$(readlink -f "${BASH_SOURCE[0]}")
STRONGHOLD=$(dirname "$(dirname "$(dirname "$SCRIPT_PATH")")")
PARSER=$(dirname "$SCRIPT_PATH")/lib/cloudflared_drift_tunnels.py
API_BASE=https://api.cloudflare.com/client/v4

export TZ=UTC
log() { printf '%s drift-check %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { local rc=$1; shift; log "phase=fatal rc=$rc $*"; exit "$rc"; }

is_uint() { case "${1:-}" in '' | *[!0-9]*) return 1 ;; esac; return 0; }
uint_env() { # <target var> <env name> <default>
  local raw=${!2:-$3}
  is_uint "$raw" || die 2 "invalid $2=$raw"
  printf -v "$1" '%s' "$((10#$raw))" # base 10, so 08 is not read as octal
}

load_config() {
  HOSTS_FILE=${CFD_HOSTS_FILE:-$STRONGHOLD/.claude/cloudflared-hosts.txt}
  CONFIG_DIR=${CFD_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/cloudflared-drift}
  STATE_DIR=${CFD_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/cloudflared-drift}
  WEBHOOK_FILE=${CFD_WEBHOOK_FILE:-$CONFIG_DIR/webhook}
  uint_env BEHIND_DAYS CFD_BEHIND_DAYS 7
  uint_env MAX_AGE_DAYS CFD_MAX_AGE_DAYS 300
  uint_env EXPECTED EXPECTED_CONNECTIONS 4
  uint_env REMINDER_S CF_REMINDER_SECONDS 86400
  uint_env TIMEOUT_S CF_CHECK_TIMEOUT 30
  if [ "$TIMEOUT_S" -lt 1 ]; then die 2 "CF_CHECK_TIMEOUT must be at least 1"; fi
  uint_env PER_PAGE CFD_PER_PAGE 1000
  if [ "$PER_PAGE" -lt 1 ] || [ "$PER_PAGE" -gt 1000 ]; then die 2 "CFD_PER_PAGE must be 1..1000"; fi
  NOW=$(date +%s)
  if [ "${CFD_TEST:-}" = 1 ] && [ -n "${CFD_NOW:-}" ]; then NOW=$CFD_NOW; fi
  [[ $NOW =~ ^[0-9]+(\.[0-9]+)?$ ]] || die 2 "invalid CFD_NOW=$NOW"
  NOW_INT=${NOW%.*}
  ALERT_DIR=$STATE_DIR/alerts
}

secret_value() { # <file> <label>: print the content of a private file; refuse anything looser (fail closed)
  local f=$1 mode owner
  [ -f "$f" ] || die 2 "$2 file $f is missing"
  [ -s "$f" ] || die 2 "$2 file $f is empty"
  mode=$(stat -c %a "$f") || die 2 "cannot stat $f"
  owner=$(stat -c %u "$f") || die 2 "cannot stat $f"
  [ "$owner" = "$(id -u)" ] || die 2 "$2 file $f is not owned by the invoking user"
  if [ $((8#$mode & 8#077)) -ne 0 ]; then die 2 "$2 file $f is accessible to group or others (mode $mode, need 0600)"; fi
  head -n1 "$f" | tr -d '\r\n'
}

ver_gt() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n1)" = "$1" ]; }

# ---- releases ----------------------------------------------------------------------------------
declare -A REL_EPOCH=()
LATEST=""
fetch_release() { # <tag|latest>: sets REL_TAG and REL_PUB (epoch) and REL_EPOCH[tag]; rc 1 when unusable
  local url=https://api.github.com/repos/cloudflare/cloudflared/releases body rc t0 pub
  if [ "$1" = latest ]; then url=$url/latest; else url=$url/tags/$1; fi
  t0=$SECONDS
  body=$(timeout "$TIMEOUT_S" curl -sS --fail -L --proto '=https' --proto-redir '=https' \
    --max-time "$TIMEOUT_S" -H 'Accept: application/vnd.github+json' "$url" </dev/null 2>&1) && rc=0 || rc=$?
  log "phase=release tag=$1 rc=$rc dur=$((SECONDS - t0))s"
  if [ "$rc" -ne 0 ]; then log "phase=release tag=$1 err=${body:0:200}"; return 1; fi
  REL_TAG=$(printf '%s\n' "$body" | grep -o '"tag_name": *"[^"]*"' | head -n1 | sed 's/.*: *"\(.*\)"/\1/')
  REL_TAG=${REL_TAG#v}
  pub=$(printf '%s\n' "$body" | grep -o '"published_at": *"[^"]*"' | head -n1 | sed 's/.*: *"\(.*\)"/\1/')
  case "$REL_TAG" in '' | *[!0-9.]* | .*) log "phase=release tag=$1 err=unusable-tag"; return 1 ;; esac
  # an empty date would parse as today's midnight, so require a strict ISO timestamp first
  [[ $pub =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || { log "phase=release tag=$1 err=unusable-published_at"; return 1; }
  REL_PUB=$(date -u -d "$pub" +%s 2>/dev/null) || { log "phase=release tag=$1 err=unusable-published_at"; return 1; }
  REL_EPOCH[$REL_TAG]=$REL_PUB
}

# ---- alerts ------------------------------------------------------------------------------------
API_OK=1
declare -A ALERT_MSG=()
declare -A DOWN=()
want_alert() { ALERT_MSG[$1]=$2; } # <key> <message>

post_webhook() { # <message>: the URL travels on curl's stdin config, never argv or a temp file
  local url text err rc t0
  url=$(head -n1 "$WEBHOOK_FILE" 2>/dev/null | tr -d '\r\n')
  if [ -z "$url" ]; then log "phase=webhook rc=1 reason=no-url"; return 1; fi
  if [ $((8#$(stat -c %a "$WEBHOOK_FILE") & 8#077)) -ne 0 ]; then
    log "phase=webhook rc=1 reason=webhook-file-accessible-to-group-or-others (need 0600)"
    return 1
  fi
  if [[ ! $url =~ ^https://[A-Za-z0-9._~:/?#@!\&\'\(\)*+,\;=%-]+$ ]]; then
    log "phase=webhook rc=1 reason=webhook-url-not-a-plain-https-url"
    return 1
  fi
  # newlines survive the filter and become the two characters \n inside the JSON string (curl's config reader
  # turns \\n into \n); Discord's content limit is 2000 characters, so cap well below it
  text=$(printf '%s' "[drift-check] $1" | tr -cd 'A-Za-z0-9 .,:;_/=()[]+\n-')
  text=${text:0:1990}
  text=${text//$'\n'/\\\\n}
  t0=$SECONDS
  err=$(printf 'url = "%s"\nheader = "Content-Type: application/json"\ndata = "{\\"content\\":\\"%s\\"}"\n' "$url" "$text" \
    | timeout "$TIMEOUT_S" curl -sS --fail --proto '=https' --max-time "$TIMEOUT_S" -o /dev/null -K - 2>&1)
  rc=$?
  err=${err//"$url"/***}
  log "phase=webhook rc=$rc dur=$((SECONDS - t0))s err=${err:-none}"
  return "$rc"
}

webhook_enabled() { [ -r "$WEBHOOK_FILE" ] && [ -s "$WEBHOOK_FILE" ]; }

DIGEST_LIMIT=1880 # body characters; post_webhook adds a short prefix and Discord allows 2000
DIGEST=""
build_digest() { # <due keys...>: one line per alert into DIGEST, cut with a "...and N more" tail when over the limit
  local total=$# i=0 included=0 key line tail="" reserve=24
  DIGEST=""
  for key in "$@"; do
    line="- ${ALERT_MSG[$key]}"
    if [ "$included" -eq "$i" ]; then # still filling; stop at the first line that does not fit
      local need=$((${#DIGEST} + ${#line} + 1))
      if [ "$i" -lt $((total - 1)) ]; then need=$((need + reserve)); fi
      if [ "$need" -le "$DIGEST_LIMIT" ]; then
        DIGEST+="$line"$'\n'
        included=$((included + 1))
      elif [ "$included" -eq 0 ]; then # a single oversized line is cut rather than dropped
        DIGEST+="${line:0:$((DIGEST_LIMIT - reserve))}"$'\n'
        included=1
      fi
    fi
    i=$((i + 1))
  done
  if [ "$included" -lt "$total" ]; then tail="...and $((total - included)) more"; fi
  DIGEST=${DIGEST%$'\n'}
  if [ -n "$tail" ]; then DIGEST+=$'\n'"$tail"; fi
}

send_alerts() { # keyed dedupe with a reminder; cleared conditions are forgotten so a recurrence alerts at once
  local key last k h due=()
  if ! mkdir -p "$ALERT_DIR"; then log "phase=alert decision=skipped reason=cannot-create-$ALERT_DIR"; return 0; fi
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    last=$(cat "$ALERT_DIR/$key" 2>/dev/null)
    is_uint "$last" || last=""
    if [ -n "$last" ] && [ "$((NOW_INT - last))" -lt "$REMINDER_S" ]; then
      log "phase=alert key=$key decision=suppressed"
      continue
    fi
    if ! webhook_enabled; then
      log "phase=alert key=$key decision=log-only alerts=disabled msg=${ALERT_MSG[$key]}"
      continue
    fi
    log "phase=alert key=$key decision=send msg=${ALERT_MSG[$key]}"
    due+=("$key")
  done < <(printf '%s\n' "${!ALERT_MSG[@]}" | sort)
  if [ "${#due[@]}" -gt 0 ]; then
    build_digest "${due[@]}"
    # one POST for the run; a failure marks nothing as sent, so every due alert fires again next run (fail closed)
    if post_webhook "$DIGEST"; then
      for key in "${due[@]}"; do
        printf '%s' "$NOW_INT" >"$ALERT_DIR/$key" || log "phase=alert key=$key decision=record-failed (it will re-alert next run)"
      done
    else
      log "phase=alert decision=failed keys=${#due[@]} (none marked sent)"
    fi
  fi
  for key in "$ALERT_DIR"/*; do
    [ -e "$key" ] || continue
    k=$(basename "$key")
    # keep the dedupe record of a rule that could not be evaluated this run (down host, unknown release)
    case "$k" in behind-* | old-* | agex-*) if [ -z "$LATEST" ]; then continue; fi ;; esac
    # a failed tunnel listing evaluated no per-host rule, so every per-host record is kept
    case "$k" in down-* | ready-* | behind-* | old-* | agex-*) if [ "$API_OK" = 0 ]; then continue; fi ;; esac
    for h in "${!DOWN[@]}"; do
      case "$k" in down-"$h" | ready-"$h" | behind-"$h" | old-"$h" | agex-"$h") continue 2 ;; esac
    done
    if [ -z "${ALERT_MSG[$k]:-}" ]; then rm -f "$key"; fi
  done
}

# ---- Cloudflare API ----------------------------------------------------------------------------
WORK=""
cleanup() { if [ -n "$WORK" ]; then rm -rf "$WORK"; fi; }

api_get() { # <path after the account> <outfile> <label>: the token and URL go through curl's stdin config only
  local url="$API_BASE/accounts/$ACCOUNT_ID/$1" err rc t0
  t0=$SECONDS
  err=$(printf 'header = "Authorization: Bearer %s"\nurl = "%s"\n' "$TOKEN" "$url" \
    | timeout "$TIMEOUT_S" curl -sS --fail --proto '=https' --proto-redir '=https' --max-time "$TIMEOUT_S" -K - -o "$2" 2>&1)
  rc=$?
  err=${err//"$TOKEN"/***}
  err=${err//"$ACCOUNT_ID"/***}
  log "phase=api what=$3 rc=$rc dur=$((SECONDS - t0))s err=${err:0:200}"
  return "$rc"
}

declare -A TUN_STATUS=() TUN_ID=() TUN_DUP=() TUN_CONN=() TUN_VER=() TUN_READY=()
TUN_NAMES=()
fetch_tunnels() { # fills TUN_STATUS/TUN_ID/TUN_DUP; rc 1 on any API or parse failure
  local total=1 page=1 files=() name st id out
  while [ "$page" -le "$total" ]; do
    if [ "$page" -gt 50 ]; then log "phase=api err=more-than-50-pages-refusing-to-truncate"; return 1; fi
    api_get "cfd_tunnel?is_deleted=false&per_page=$PER_PAGE&page=$page" "$WORK/page-$page.json" "tunnels-page-$page" || return 1
    if [ "$page" = 1 ]; then
      total=$(python3 -I "$PARSER" pages "$WORK/page-1.json") || return 1
      is_uint "$total" || return 1
    fi
    files+=("$WORK/page-$page.json")
    page=$((page + 1))
  done
  out=$(python3 -I "$PARSER" tunnels "${files[@]}") || return 1
  while IFS=$'\t' read -r name st id; do
    [ -n "$name" ] || continue
    if [ -n "${TUN_STATUS[$name]+x}" ]; then TUN_DUP[$name]=1; continue; fi
    TUN_NAMES+=("$name")
    TUN_STATUS[$name]=$st
    TUN_ID[$name]=$id
  done <<<"$out"
  return 0
}

fetch_conns() { # <tunnel name>: fills TUN_CONN/TUN_VER/TUN_READY from the tunnel's connections listing; rc 1 on failure
  local tun=$1 id=${TUN_ID[$1]} row c v a
  case "$id" in '' | *[!A-Za-z0-9-]*) log "phase=api what=connections tunnel=$tun err=unusable-tunnel-id"; return 1 ;; esac
  api_get "cfd_tunnel/$id/connections" "$WORK/conns-$id.json" "connections-$tun" || return 1
  row=$(python3 -I "$PARSER" conns "$WORK/conns-$id.json") || return 1
  IFS=$'\t' read -r c v a <<<"$row"
  is_uint "$c" && is_uint "$a" || return 1
  TUN_CONN[$tun]=$c
  TUN_VER[$tun]=$v
  TUN_READY[$tun]=$a
}

# ---- one host ----------------------------------------------------------------------------------
HOST_DOWN=0
HOST_BEHIND=0
check_host() { # <host> <tunnel-name>
  local host=$1 tun=$2 st conn ver ready days age_s note=""
  HOST_DOWN=0
  HOST_BEHIND=0
  if [ -z "${TUN_STATUS[$tun]+x}" ]; then
    printf 'host=%s tunnel=%s status=down reason=tunnel-not-found-in-api\n' "$host" "$tun"
    want_alert "down-$host" "$host: tunnel $tun not found in the Cloudflare API"
    HOST_DOWN=1
    return
  fi
  st=${TUN_STATUS[$tun]}
  if [ -n "${TUN_DUP[$tun]:-}" ]; then
    printf 'host=%s tunnel=%s status=down reason=duplicate-tunnel-name\n' "$host" "$tun"
    want_alert "down-$host" "$host: tunnel name $tun is not unique in the Cloudflare account"
    HOST_DOWN=1
    return
  fi
  case "$st" in
    healthy | degraded | down | inactive) ;;
    *)
      printf 'host=%s tunnel=%s status=down reason=unknown-tunnel-status\n' "$host" "$tun"
      want_alert "down-$host" "$host: tunnel $tun has an unknown status"
      HOST_DOWN=1
      return
      ;;
  esac
  if ! fetch_conns "$tun"; then
    printf 'host=%s tunnel=%s status=down reason=connections-unreadable\n' "$host" "$tun"
    want_alert "down-$host" "$host: cannot read the connections of tunnel $tun"
    HOST_DOWN=1
    return
  fi
  conn=${TUN_CONN[$tun]}
  ver=${TUN_VER[$tun]}
  ready=${TUN_READY[$tun]}
  if [ "$conn" = 0 ] || [ "$ready" = 0 ] || [ "$st" = down ] || [ "$st" = inactive ]; then
    printf 'host=%s tunnel=%s status=down tunnel_status=%s connectors=%s ready=%s\n' "$host" "$tun" "$st" "$conn" "$ready"
    want_alert "down-$host" "$host: tunnel $tun is $st with $conn connectors and $ready active connections"
    HOST_DOWN=1
    return
  fi
  case "$ver" in '' | *[!0-9.]* | .*)
    printf 'host=%s tunnel=%s status=down reason=bad-version\n' "$host" "$tun"
    want_alert "down-$host" "$host: tunnel $tun reports an unusable cloudflared version"
    HOST_DOWN=1
    return
    ;;
  esac
  local flags="ok"
  if [ "$ready" -lt "$EXPECTED" ]; then
    flags=low-ready
    want_alert "ready-$host" "$host has $ready active connections on $tun, expected $EXPECTED"
  fi
  if [ -n "$LATEST" ] && ver_gt "$LATEST" "$ver"; then
    age_s=$((NOW_INT - REL_EPOCH[$LATEST]))
    if [ "$age_s" -gt $((BEHIND_DAYS * 86400)) ]; then
      flags=$flags,behind
      HOST_BEHIND=1
      want_alert "behind-$host" "$host runs cloudflared $ver, $((age_s / 86400)) days behind $LATEST"
    else
      flags=$flags,behind-within-grace
    fi
  fi
  if [ -z "${REL_EPOCH[$ver]:-}" ]; then fetch_release "$ver" || true; fi
  if [ -z "${REL_EPOCH[$ver]:-}" ]; then
    days=unknown
    flags=$flags,age-unknown
    want_alert "agex-$host" "$host runs cloudflared $ver but its release date cannot be looked up"
  else
    age_s=$((NOW_INT - REL_EPOCH[$ver]))
    days=$((age_s / 86400))
    if [ "$age_s" -gt $((MAX_AGE_DAYS * 86400)) ]; then
      flags=$flags,old
      want_alert "old-$host" "$host runs cloudflared $ver, $days days old (limit $MAX_AGE_DAYS)"
    fi
  fi
  if [ "$tun" != "" ] && [ "$st" = degraded ]; then note=" tunnel_status=degraded"; fi
  printf 'host=%s tunnel=%s status=%s version=%s latest=%s ready=%s connectors=%s version_age_days=%s%s\n' \
    "$host" "$tun" "$flags" "$ver" "${LATEST:-unknown}" "$ready" "$conn" "$days" "$note"
}

# ---- subcommands -------------------------------------------------------------------------------
declare -A HOST_TUN=()
HOST_ORDER=()
PLACEHOLDERS=0
read_hosts() { # validate the hosts file and fill HOST_TUN/HOST_ORDER; any bad line is a config error (exit 2)
  local host tun extra n=0
  [ -r "$HOSTS_FILE" ] || die 2 "cannot read hosts file $HOSTS_FILE"
  while read -r host tun extra || [ -n "$host" ]; do
    case "$host" in '' | '#'*) continue ;; esac
    n=$((n + 1))
    case "$host" in -* | *[!A-Za-z0-9._-]*) die 2 "bad host name '$host' in $HOSTS_FILE" ;; esac
    case "$tun" in '' | -* | *[!A-Za-z0-9._-]*) die 2 "host $host: bad or missing tunnel name '$tun'" ;; esac
    case "$tun" in
      FILL-IN-*)
        if [ "${1:-}" != placeholders-ok ]; then die 2 "unconfigured mapping: host $host still has the placeholder tunnel name $tun in $HOSTS_FILE"; fi
        PLACEHOLDERS=$((PLACEHOLDERS + 1))
        ;;
    esac
    if [ -n "$extra" ]; then die 2 "host $host: unexpected extra field '$extra'"; fi
    if [ -n "${HOST_TUN[$host]+x}" ]; then die 2 "host $host appears twice in $HOSTS_FILE"; fi
    HOST_TUN[$host]=$tun
    HOST_ORDER+=("$host")
  done <"$HOSTS_FILE"
  [ "$n" -gt 0 ] || die 2 "no hosts in $HOSTS_FILE"
}

run_check() { # <notify 0|1>
  local notify=$1 host rc=0 n name seen=" " skew=0
  declare -A MAPPED=()
  read_hosts placeholders-ok # a placeholder still lets the first run list the API's tunnel names (then exit 2 below)
  # die inside $(...) only ends the subshell, so the rc is checked here (fail closed)
  TOKEN=$(secret_value "$CONFIG_DIR/cf-api-token" "API token") || exit 2
  ACCOUNT_ID=$(secret_value "$CONFIG_DIR/account-id" "account id") || exit 2
  case "$TOKEN" in '' | *[!A-Za-z0-9_-]*) die 2 "API token has unexpected characters" ;; esac
  case "$ACCOUNT_ID" in '' | *[!0-9a-f]*) die 2 "account id must be lowercase hex" ;; esac
  WORK=$(mktemp -d) || die 1 "cannot create a work dir"
  trap cleanup EXIT
  if webhook_enabled; then echo "alerts=enabled"; else echo "alerts=disabled (no webhook file at $WEBHOOK_FILE)"; fi
  if fetch_release latest; then
    LATEST=$REL_TAG
    echo "latest=$LATEST published_days_ago=$(((NOW_INT - REL_PUB) / 86400))"
    if [ "$REL_PUB" -gt "$NOW_INT" ]; then skew=1; fi
  else
    echo "latest=unknown"
    want_alert release-unavailable "cannot read the latest cloudflared release"
    rc=1
  fi
  if [ "$skew" = 1 ]; then
    echo "warning=clock-before-latest-release (this machine's clock is behind the release date)"
    want_alert clock-skew "the clock is earlier than the latest cloudflared release date"
  fi
  if ! fetch_tunnels; then
    API_OK=0
    echo "api=unreachable (tunnel listing failed, see the log)"
    if [ "$PLACEHOLDERS" -gt 0 ]; then die 2 "unconfigured mapping and the tunnel listing failed; no alert sent"; fi
    want_alert api-unavailable "cannot read the Cloudflare tunnel listing"
    echo "alerts_pending=${#ALERT_MSG[@]} exit=1"
    if [ "$notify" = 1 ]; then send_alerts; fi
    return 1
  fi
  echo "api_tunnels=${#TUN_NAMES[@]}"
  for name in "${TUN_NAMES[@]}"; do
    case "$seen" in *" $name "*) continue ;; esac
    seen+="$name "
    n=$(printf '%s' "$name" | tr -cd 'A-Za-z0-9._-')
    echo "api tunnel name=$n status=${TUN_STATUS[$name]}"
  done
  if [ "$PLACEHOLDERS" -gt 0 ]; then
    die 2 "unconfigured mapping: $PLACEHOLDERS host(s) in $HOSTS_FILE still have FILL-IN- tunnel names; pick them from the names listed above (no alert sent)"
  fi
  for n in "${!HOST_TUN[@]}"; do MAPPED[${HOST_TUN[$n]}]=1; done
  for host in "${HOST_ORDER[@]}"; do
    check_host "$host" "${HOST_TUN[$host]}"
    if [ "$HOST_DOWN" = 1 ]; then DOWN[$host]=1; fi
    if [ "$HOST_DOWN" = 1 ] || [ "$HOST_BEHIND" = 1 ]; then rc=1; fi
  done
  for name in "${TUN_NAMES[@]}"; do
    n=$(printf '%s' "$name" | tr -cd 'A-Za-z0-9._-')
    if [ -z "${MAPPED[$name]:-}" ]; then echo "info: unmapped tunnel name=$n status=${TUN_STATUS[$name]} (add '<host> $n' to the hosts file to track it)"; fi
  done
  echo "alerts_pending=${#ALERT_MSG[@]} exit=$rc"
  if [ "$notify" = 1 ]; then send_alerts; fi
  return "$rc"
}

run_test_alert() {
  if ! webhook_enabled; then
    log "phase=test-alert rc=1 reason=no-webhook-file file=$WEBHOOK_FILE"
    echo "alerts=disabled (no webhook file at $WEBHOOK_FILE)"
    exit 1
  fi
  post_webhook "test alert from $(hostname)" || exit 1
  echo "test alert sent"
}

unit_text() { # <service|timer>
  case "$1" in
    service)
      printf '%s\n' "[Unit]" "Description=cloudflared drift check across tunnel hosts" "" "[Service]" \
        "Type=oneshot" "ExecStart=\"$SCRIPT_PATH\" --notify" "TimeoutStartSec=600"
      ;;
    timer)
      printf '%s\n' "[Unit]" "Description=weekly cloudflared drift check" "" "[Timer]" "OnCalendar=weekly" \
        "RandomizedDelaySec=1h" "Persistent=true" "" "[Install]" "WantedBy=timers.target"
      ;;
  esac
}

install_timer() {
  local dir=${CFD_UNIT_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user} changed=0 kind file linger
  read_hosts # a placeholder mapping would make every weekly run fail, so refuse to install until it is filled in
  mkdir -p "$dir" || die 1 "cannot create $dir"
  for kind in service timer; do
    file=$dir/cloudflared-drift.$kind
    if [ "$(cat "$file" 2>/dev/null)" != "$(unit_text "$kind")" ]; then
      unit_text "$kind" >"$file" || die 1 "cannot write $file"
      changed=1
      log "phase=install-timer wrote=$file"
    fi
  done
  linger=$(timeout "$TIMEOUT_S" loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)
  if [ "$linger" != yes ]; then
    timeout "$TIMEOUT_S" loginctl enable-linger "$(id -un)" || die 1 "loginctl enable-linger failed (Linger=yes is required)"
    changed=1
  fi
  if [ "$changed" = 1 ] || ! timeout "$TIMEOUT_S" systemctl --user is-enabled --quiet cloudflared-drift.timer 2>/dev/null; then
    timeout "$TIMEOUT_S" systemctl --user daemon-reload || die 1 "daemon-reload failed"
    timeout "$TIMEOUT_S" systemctl --user enable --now cloudflared-drift.timer || die 1 "enable --now failed"
    echo "timer installed"
  else
    echo "timer unchanged"
  fi
}

# ---- main --------------------------------------------------------------------------------------
notify=0
action=check
while [ $# -gt 0 ]; do
  case "$1" in
    --notify) notify=1; shift ;;
    --hosts)
      [ $# -ge 2 ] || die 2 "--hosts needs a value"
      export CFD_HOSTS_FILE=$2
      shift 2
      ;;
    --test-alert) action=test-alert; shift ;;
    install-timer) action=install-timer; shift ;;
    *) echo "usage: cloudflared-drift-check.sh [--notify] [--hosts <file>] | --test-alert | install-timer" >&2; exit 2 ;;
  esac
done

load_config
case "$action" in
  check) run_check "$notify" ;;
  test-alert) run_test_alert ;;
  install-timer) install_timer ;;
esac
