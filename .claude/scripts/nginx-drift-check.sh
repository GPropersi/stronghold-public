#!/usr/bin/env bash
# nginx-drift-check.sh: weekly check that no host's distro offers a newer nginx than the host's pin.
#
# Usage: nginx-drift-check.sh [--notify]
#        nginx-drift-check.sh --test-alert
#        nginx-drift-check.sh install-timer
# Table: .claude/nginx-hosts.txt (parsed by lib/nginx-hosts.sh; a bad row is exit 2, no lookup, no alert).
# Data sources (no host is contacted):
#   debian: the QA madison text API for <suite>, <suite>-security and <suite>-updates; only rows whose architecture
#           column contains `source` count (a newer +bN binNMU row lacks it).
#   ubuntu: the Launchpad getPublishedSources API, source nginx (exact), series <suite>, pockets Release, Security and
#           Updates, status Published. Backports and proposed are never read.
# A version newer than the pin (dpkg --compare-versions) raises `behind:<host>` and the alert text names the version to
# pin. An unreachable or unparsable source raises `unknown:<host>` and the run exits 1 (fail closed).
# Exit code: 0 every host current, 1 any host behind or unknown, 2 config error. --notify never changes it.
# Alerts: with --notify every alert due in a run (after the per-key dedupe and 24 h reminder) goes out as ONE digest
# through the shared webhook machinery (lib/drift-alerts.sh). The weekly timer reminds on every run until fixed; the 24 h
# window only suppresses manual re-runs.
# Env: NGD_HOSTS_FILE, NGD_STATE_DIR (default ~/.local/state/nginx-drift), NGD_WEBHOOK_FILE (default
# ~/.config/cloudflared-drift/webhook, the shared drift webhook), NGD_UNIT_DIR (install-timer target),
# NGD_TIMEOUT (seconds per external call, default 30). Test seam: NGD_NOW (epoch seconds) honoured only with NGD_TEST=1.
set -u

SCRIPT_PATH=$(readlink -f "${BASH_SOURCE[0]}")
SCRIPT_DIR=$(dirname "$SCRIPT_PATH")
STRONGHOLD=$(dirname "$(dirname "$SCRIPT_DIR")")

export TZ=UTC
log() { printf '%s nginx-drift %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { local rc=$1; shift; log "phase=fatal rc=$rc $*"; exit "$rc"; }

# shellcheck source=lib/drift-alerts.sh
. "$SCRIPT_DIR/lib/drift-alerts.sh"
# shellcheck source=lib/nginx-hosts.sh
. "$SCRIPT_DIR/lib/nginx-hosts.sh"

# shellcheck disable=SC2034 # read by lib/drift-alerts.sh
REMINDER_S=86400
# shellcheck disable=SC2034 # read by lib/drift-alerts.sh
DRIFT_PREFIX="[nginx-drift]"

load_config() {
  HOSTS_FILE=${NGD_HOSTS_FILE:-$STRONGHOLD/.claude/nginx-hosts.txt}
  STATE_DIR=${NGD_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/nginx-drift}
  WEBHOOK_FILE=${NGD_WEBHOOK_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/cloudflared-drift/webhook}
  local raw=${NGD_TIMEOUT:-30}
  is_uint "$raw" || die 2 "invalid NGD_TIMEOUT=$raw"
  TIMEOUT_S=$((10#$raw))
  if [ "$TIMEOUT_S" -lt 1 ]; then die 2 "NGD_TIMEOUT must be at least 1"; fi
  NOW=$(date +%s)
  if [ "${NGD_TEST:-}" = 1 ] && [ -n "${NGD_NOW:-}" ]; then NOW=$NGD_NOW; fi
  is_uint "$NOW" || die 2 "invalid NGD_NOW=$NOW"
  # shellcheck disable=SC2034 # read by lib/drift-alerts.sh
  NOW_INT=$((10#$NOW))
  # shellcheck disable=SC2034 # read by lib/drift-alerts.sh
  ALERT_DIR=$STATE_DIR/alerts
}

# ---- alerts ------------------------------------------------------------------------------------
declare -A LOOKUP_FAILED=()

drift_keep_record() { # <key>: rc 0 keeps the record of a host whose lookup failed this run (the rule was not evaluated)
  local k=$1 h
  for h in "${!LOOKUP_FAILED[@]}"; do
    case "$k" in "behind:$h" | "unknown:$h") return 0 ;; esac
  done
  return 1
}

# ---- version sources ---------------------------------------------------------------------------
# Each fetcher prints "<version> <pocket>" lines for the published candidates of a host; rc 1 on any failure.
fetch_url() { # <label> <url>: body on stdout; rc 1 on failure (logged with timing)
  local body rc t0=$SECONDS
  body=$(timeout "$TIMEOUT_S" curl -sS --fail -L --proto '=https' --proto-redir '=https' --max-time "$TIMEOUT_S" "$2" </dev/null 2>&1) && rc=0 || rc=$?
  log "phase=lookup what=$1 rc=$rc dur=$((SECONDS - t0))s"
  if [ "$rc" -ne 0 ]; then
    log "phase=lookup what=$1 err=${body:0:200}"
    return 1
  fi
  printf '%s\n' "$body"
}

fetch_debian() { # <suite>: prints "<version> <pocket>" for source rows in suite, suite-security, suite-updates
  local suite=$1 body
  body=$(fetch_url "madison-$suite" "https://qa.debian.org/madison.php?package=nginx&s=$suite,$suite-security,$suite-updates&text=on") || return 1
  printf '%s\n' "$body" | awk -F'|' -v s="$suite" '
    function trim(x) { gsub(/^[ \t]+|[ \t]+$/, "", x); return x }
    NF >= 4 {
      pkg = trim($1); ver = trim($2); st = trim($3); arch = trim($4)
      if (pkg != "nginx") next
      if (arch !~ /(^|[ ,])source($|[ ,])/) next
      if (st == s || st == s "-security" || st == s "-updates") print ver, st
    }'
}

fetch_ubuntu() { # <suite>: prints "<version> <pocket>" for Published Release/Security/Updates sources
  local suite=$1 pocket body out
  for pocket in Release Security Updates; do
    body=$(fetch_url "launchpad-$suite-$pocket" "https://api.launchpad.net/devel/ubuntu/+archive/primary?ws.op=getPublishedSources&source_name=nginx&exact_match=true&distro_series=https%3A%2F%2Fapi.launchpad.net%2Fdevel%2Fubuntu%2F$suite&pocket=$pocket&status=Published") || return 1
    out=$(printf '%s' "$body" | python3 -I -c '
import json, sys
suite, pocket = sys.argv[1], sys.argv[2]
try:
    data = json.load(sys.stdin)
    if data.get("next_collection_link"):
        sys.exit(3)  # more pages than one call returns: refuse to judge a truncated list
    for e in data["entries"]:
        if (e.get("source_package_name") == "nginx" and e.get("pocket") == pocket
                and e.get("status") == "Published"
                and str(e.get("distro_series_link", "")).rstrip("/").endswith("/ubuntu/" + suite)):
            print(e["source_package_version"], e["pocket"])
except SystemExit:
    raise
except Exception:
    sys.exit(2)
' "$suite" "$pocket") || { log "phase=lookup what=launchpad-$suite-$pocket err=unparsable"; return 1; }
    [ -z "$out" ] || printf '%s\n' "$out"
  done
}

ver_cmp_gt() { # <a> <b>: rc 0 when a > b, 1 when not, 2 when dpkg cannot compare
  timeout "$TIMEOUT_S" dpkg --compare-versions "$1" gt "$2" 2>/dev/null
  case $? in 0) return 0 ;; 1) return 1 ;; *) return 2 ;; esac
}

# ---- one host ----------------------------------------------------------------------------------
HOST_BAD=0
check_host() { # <host>
  local host=$1 os suite pin rows ver pocket best="" best_pocket="" rc t0=$SECONDS
  os=$(ngx_host_field "$host" os)
  suite=$(ngx_host_field "$host" suite)
  pin=$(ngx_host_field "$host" pin)
  HOST_BAD=0
  case "$os" in
    debian) rows=$(fetch_debian "$suite") && rc=0 || rc=$? ;;
    ubuntu) rows=$(fetch_ubuntu "$suite") && rc=0 || rc=$? ;;
    *) rows=""; rc=1 ;; # fail closed: an unhandled os is unknown, never current
  esac
  if [ "$rc" -ne 0 ] || [ -z "$rows" ]; then
    log "phase=host host=$host rc=1 dur=$((SECONDS - t0))s reason=lookup-failed-or-empty"
    printf 'host=%s status=unknown pin=%s\n' "$host" "$pin"
    want_alert "unknown:$host" "$host: cannot determine the newest nginx for $suite (lookup failed or returned nothing); pinned $pin"
    LOOKUP_FAILED[$host]=1
    HOST_BAD=1
    return
  fi
  while read -r ver pocket; do
    [ -n "$ver" ] || continue
    if [[ ! $ver =~ ^[0-9][A-Za-z0-9.+~:-]*$ ]]; then
      log "phase=host host=$host rc=1 reason=unusable-version"
      printf 'host=%s status=unknown pin=%s\n' "$host" "$pin"
      want_alert "unknown:$host" "$host: the version source returned an unusable nginx version; pinned $pin"
      LOOKUP_FAILED[$host]=1
      HOST_BAD=1
      return
    fi
    if [ -z "$best" ]; then
      best=$ver
      best_pocket=$pocket
      continue
    fi
    ver_cmp_gt "$ver" "$best"
    case $? in
      0) best=$ver; best_pocket=$pocket ;;
      1) ;;
      *)
        log "phase=host host=$host rc=1 reason=dpkg-compare-failed"
        printf 'host=%s status=unknown pin=%s\n' "$host" "$pin"
        want_alert "unknown:$host" "$host: cannot compare nginx versions; pinned $pin"
        LOOKUP_FAILED[$host]=1
        HOST_BAD=1
        return
        ;;
    esac
  done <<<"$rows"
  ver_cmp_gt "$best" "$pin"
  case $? in
    0)
      printf 'host=%s status=behind pin=%s newest=%s pocket=%s\n' "$host" "$pin" "$best" "$best_pocket"
      want_alert "behind:$host" "$host pinned $pin, newer $best available in $best_pocket"
      HOST_BAD=1
      ;;
    1) printf 'host=%s status=current pin=%s newest=%s\n' "$host" "$pin" "$best" ;;
    *)
      log "phase=host host=$host rc=1 reason=dpkg-compare-failed"
      printf 'host=%s status=unknown pin=%s\n' "$host" "$pin"
      want_alert "unknown:$host" "$host: cannot compare nginx versions; pinned $pin"
      LOOKUP_FAILED[$host]=1
      HOST_BAD=1
      ;;
  esac
  log "phase=host host=$host rc=0 dur=$((SECONDS - t0))s"
}

# ---- subcommands -------------------------------------------------------------------------------
load_table() {
  ngx_hosts_load "$HOSTS_FILE" || die 2 "bad host table $HOSTS_FILE (no lookup, no alert)"
  [ "${#_NGX_HOSTS[@]}" -gt 0 ] || die 2 "no hosts in $HOSTS_FILE"
}

run_check() { # <notify 0|1>
  local notify=$1 host rc=0
  load_table
  if webhook_enabled; then echo "alerts=enabled"; else echo "alerts=disabled (no webhook file at $WEBHOOK_FILE)"; fi
  for host in "${_NGX_HOSTS[@]}"; do
    check_host "$host"
    if [ "$HOST_BAD" = 1 ]; then rc=1; fi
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
      printf '%s\n' "[Unit]" "Description=nginx drift check across hosts" "" "[Service]" \
        "Type=oneshot" "ExecStart=\"$SCRIPT_PATH\" --notify" "TimeoutStartSec=600"
      ;;
    timer)
      printf '%s\n' "[Unit]" "Description=weekly nginx drift check" "" "[Timer]" "OnCalendar=weekly" \
        "RandomizedDelaySec=1h" "Persistent=true" "" "[Install]" "WantedBy=timers.target"
      ;;
  esac
}

install_timer() {
  local dir=${NGD_UNIT_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user} changed=0 kind file linger
  load_table # a bad table would make every weekly run fail, so refuse to install until it is fixed
  mkdir -p "$dir" || die 1 "cannot create $dir"
  for kind in service timer; do
    file=$dir/nginx-drift.$kind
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
  if [ "$changed" = 1 ] || ! timeout "$TIMEOUT_S" systemctl --user is-enabled --quiet nginx-drift.timer 2>/dev/null; then
    timeout "$TIMEOUT_S" systemctl --user daemon-reload || die 1 "daemon-reload failed"
    timeout "$TIMEOUT_S" systemctl --user enable --now nginx-drift.timer || die 1 "enable --now failed"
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
    --test-alert) action=test-alert; shift ;;
    install-timer) action=install-timer; shift ;;
    *) echo "usage: nginx-drift-check.sh [--notify] | --test-alert | install-timer" >&2; exit 2 ;;
  esac
done

load_config
case "$action" in
  check) run_check "$notify" ;;
  test-alert) run_test_alert ;;
  install-timer) install_timer ;;
esac
