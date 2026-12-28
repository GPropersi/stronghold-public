#!/usr/bin/env bash
# host-os-upgrade.sh — detached, gated Debian release upgrade runner for a remote Pi (pdxrpi0: bullseye -> bookworm -> trixie)
#
# Plan: plans/stronghold/open/pdxrpi0-os-upgrade (Design contracts: "Phase contract", "Go/no-go gate", "Sudo model").
# Paramount rule: never lose the connection. This script never restarts ssh, tailscaled, dhcpcd, networking, docker or
# containerd, never uses --force-confnew, and every apt phase runs as a detached `systemd-run` unit that survives the
# loss of the operator's session. The gate fails closed: it defaults to red and every unknown state is red.
#
# Usage (read-only, streamed over path A):   tailscale ssh gowner@pdxrpi0 bash -s -- gate [--phase P]  < this script
#        (root forms, installed script):     tailscale ssh gowner@pdxrpi0 'sudo -n /usr/local/sbin/host-os-upgrade.sh <cmd>'
#        make host-os-upgrade HOST=pdxrpi0 ARGS="<cmd> ..."   (does all of the above; HOST goes through the allowlist)
#   gate [--phase P]            non-root go/no-go gate; reads the fresh gate-root result; rc 1 on any red; P = bullseye|bookworm|trixie
#   gate-root [--phase P]       (root) root-only checks; writes the timestamped, world-readable $LOG_DIR/gate-root.result
#   prepare <P|usrmerge>        (root) write sources (bookworm|trixie), apt-get update, save + machine-check the simulation, write the stamp
#   run <P|usrmerge>            (root, installed path) refuses without a green gate, hop order and a fresh stamp; launches the detached unit
#   unit <name> --phase P [--repair|--unhold PKG] -- <apt-get args> | --dpkg-configure
#                               (root, installed path) the only launcher for ad-hoc detached units (osup-<name>)
#   restore-sources <P>         (root) put the apt sources back from the one-time backup taken by the first `prepare <P>` (bookworm|trixie)
#   status                      unit states, log tail, dpkg audit, state records, /run/osup/ok age, re-arm cure (always rc 0)
#   finish                      (root) unmask + re-enable the apt timers masked in Step 2, list .dpkg-* leftovers
#   blocks b-check [--rescue] | blocks gate-root --phase P [--no-install] | blocks probe [--rescue]
#                               print the exact copyable operator blocks (text only; the b-check/probe blocks run under `bash -s` on the LAN machine)
#   scaffold arm|remove         (root) append scaffold-armed (refuses unless rescue sshd, :2222 and the live dead-man timer are up) / scaffold-removed
#   nginx-holds                 (root) hold every installed nginx family package and record them in baseline/nginx-holds.txt
#   netbackup                   (root) copy the network + ssh config into /var/backups/osup/network (atomic, previous kept as .prev, sha256 manifest)
#   rescue build|status         (root for build) build /opt/osup-rescue + sshd-rescue.service on :2222 from the RUNNING release; status is read-only
#   table-args <host>        print "<ssh-dest> <transport>" from the host allowlist; an unknown host exits 2
# Env overrides (tests only): OSUP_STATE_DIR OSUP_LOG_DIR OSUP_RUN_DIR OSUP_BASELINE_DIR OSUP_EXPORT_DIR OSUP_APT_DIR OSUP_NOW OSUP_EUID ...
#   They are honoured only with OSUP_TEST=1; any other OSUP_* variable without it makes every subcommand refuse with rc 2.
# Rescue bundle (bundled mode): sshd, mkdir and their libraries run through the bundled loader with --inhibit-cache --library-path, so the
#   system libc/libssl swap cannot break them. RESIDUAL RISK: a /etc/ld.so.preload file (or LD_PRELOAD) is still honoured by the loader and
#   would inject a system library into the rescue sshd; the pdxrpi0 baseline has no /etc/ld.so.preload (checked in Step 6 facts).
#   /run/sshd is created by the unit's ExecStartPre (bundled mkdir), by /etc/tmpfiles.d/osup-rescue.conf at boot and by every dead-man tick.
# Inside a unit, /usr/sbin/policy-rc.d (exit 101, marker "# osup") stops maintainer scripts from starting/stopping/restarting services.
# Exit: 0 ok/green | 1 red, refused or failed | 2 usage or unknown host

set -euo pipefail
export LC_ALL=C

# ---- allowlist: HOST -> "ssh-dest transport" (an unknown host exits 2) --------------------------------------------------
host_lookup() {
  case "$1" in
    pdxrpi0) printf 'gowner@pdxrpi0 tailscale' ;;
    *) return 1 ;;
  esac
}

# ---- env override guard: OSUP_* overrides are for the tests only and need OSUP_TEST=1 -------------------------------------------
if [ "${OSUP_TEST:-}" != 1 ]; then
  _osup_stray="$(compgen -e | grep -E '^OSUP_' | grep -vxE 'OSUP_TEST|OSUP_TSSH|OSUP_HOST|OSUP_ARGS' | tr '\n' ' ' || true)"
  if [ -n "$_osup_stray" ]; then
    printf 'host-os-upgrade: refusing: test-only override variable(s) set without OSUP_TEST=1: %s\n' "$_osup_stray" >&2
    exit 2
  fi
  unset _osup_stray
elif [ "${OSUP_REAL_UID:-$(id -u)}" -eq 0 ] && [ -z "${OSUP_EUID:-}" ]; then
  # OSUP_TEST=1 redirects every path; as a real root it would still act on the real services, so tests must inject a non-root uid
  printf 'host-os-upgrade: refusing: OSUP_TEST=1 as a real root user needs OSUP_EUID injected (OSUP_REAL_UID is a test-only override)\n' >&2
  exit 2
fi

# ---- paths (the Pi layout from Steps 2/3; env overrides exist for the tests) -----------------------------------------------
STATE_DIR="${OSUP_STATE_DIR:-/var/lib/osup}"
STATE_FILE="$STATE_DIR/phase"
LOG_DIR="${OSUP_LOG_DIR:-/var/log/osup}"
RUN_DIR="${OSUP_RUN_DIR:-/run/osup}"
OK_MARKER="$RUN_DIR/ok"
BASELINE="${OSUP_BASELINE_DIR:-/var/backups/osup/baseline}"
EXPORT_DIR="${OSUP_EXPORT_DIR:-/var/backups/osup/export}"
APT_DIR="${OSUP_APT_DIR:-/etc/apt}"
INSTALLED="${OSUP_INSTALLED:-/usr/local/sbin/host-os-upgrade.sh}"
PATHB_MARKER="${OSUP_PATHB_MARKER:-/home/gowner/.osup-pathb}"
RESCUE_MARKER="${OSUP_RESCUE_MARKER:-/home/gowner/.osup-rescue}"
MARKER_OWNER="${OSUP_MARKER_OWNER:-gowner}"
F_FSTAB="${OSUP_FSTAB:-/etc/fstab}"
F_CMDLINE="${OSUP_CMDLINE:-/boot/cmdline.txt}"
F_CONFIG="${OSUP_CONFIG_TXT:-/boot/config.txt}"
F_DHCPCD="${OSUP_DHCPCD_CONF:-/etc/dhcpcd.conf}"
F_WAIT="${OSUP_WAIT_CONF:-/etc/systemd/system/dhcpcd.service.d/wait.conf}"
F_KERNEL="${OSUP_KERNEL_IMG:-/boot/kernel8.img}"
D_MODULES="${OSUP_MODULES_DIR:-/lib/modules/6.1.21-v8+}"
F_SSHD_CONFIG="${OSUP_SSHD_CONFIG:-/etc/ssh/sshd_config}"
F_WATCHDOG="${OSUP_WATCHDOG_CONF:-/etc/systemd/system.conf.d/osup-watchdog.conf}"
ROOT_DIR="${OSUP_ROOT_DIR:-}"
F_OS_RELEASE="${OSUP_OS_RELEASE:-$ROOT_DIR/etc/os-release}"
F_BOOT_ID="${OSUP_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"
F_POLICY_RC="$ROOT_DIR/usr/sbin/policy-rc.d"
DF_PATH="${OSUP_DF_PATH:-/}"
NET_ETC="${OSUP_ETC_ROOT:-/etc}"                                        # source of the netbackup copies
NETBACKUP_DIR="${OSUP_NETBACKUP_DIR:-/var/backups/osup/network}"
RESCUE_DIR="${OSUP_RESCUE_DIR:-/opt/osup-rescue}"
# the rescue config lives INSIDE the bundle, not in /etc/ssh: the dead-man's /etc/ssh restore must never need or touch it
RESCUE_CONFIG="${OSUP_RESCUE_CONFIG:-$RESCUE_DIR/sshd_rescue_config}"
LEGACY_RESCUE_CONFIG="${OSUP_LEGACY_RESCUE_CONFIG:-$NET_ETC/ssh/sshd_rescue_config}"   # the old location; rescue build removes a leftover
DEADMAN_GUARD_STALE="${OSUP_GUARD_STALE:-300}"   # a live guard record older than this means the helper is not ticking
DEADMAN_BUSY_MAX="${OSUP_BUSY_MAX:-900}"         # busy this long with no osup unit active means the helper is inert
TMPFILES_CONF="${OSUP_TMPFILES_CONF:-$NET_ETC/tmpfiles.d/osup-rescue.conf}"            # recreates /run/sshd at boot (removed in Step 11)
RESCUE_UNIT_FILE="${OSUP_RESCUE_UNIT_FILE:-/etc/systemd/system/sshd-rescue.service}"
RESCUE_USER="${OSUP_RESCUE_USER:-gowner}"
SYSTEM_SSHD="${OSUP_SYSTEM_SSHD:-/usr/sbin/sshd}"
PRIVSEP_DIR="${OSUP_PRIVSEP_DIR:-/run/sshd}"
RESCUE_WAIT="${OSUP_RESCUE_WAIT:-10}"
RESCUE_UNIT="sshd-rescue.service"
OK_INTERVAL="${OSUP_OK_INTERVAL:-60}"
T_SHORT="${OSUP_T_SHORT:-30}"
T_MED="${OSUP_T_MED:-120}"
T_APT_UPDATE="${OSUP_T_APT_UPDATE:-900}"
STILL_AFTER="${OSUP_STILL_AFTER:-14400}"   # the marker loop warns "still running" after this many seconds ...
STILL_EVERY="${OSUP_STILL_EVERY:-3600}"    # ... and then every this many seconds
MAX_ROOT_RESULT_AGE=300
MAX_MARKER_AGE=600
MAX_STAMP_AGE=1800
MIN_OPENSSH="1:9.2p1-2+deb12u7"
DEADMAN_LIVE_TIMER="osup-deadman-live.timer"
DEADMAN_LIVE_SERVICE="osup-deadman-live.service"
DEADMAN_DRY_TIMER="osup-deadman-dry.timer"
APT_NI=(-y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)
BASE_FILES=(fstab cmdline.txt config.txt dhcpcd.conf wait.conf kernel8.img.sha256 bootloader_version.txt libraspberrypi-packages.txt failed-ok.txt)
FIXED_HOLDS=(raspberrypi-kernel raspberrypi-bootloader rpi-eeprom docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin docker-ce-rootless-extras tailscale)
REMV_DENY=(openssh-server ifupdown tailscale docker-ce containerd.io postgresql-13 postgresql-16 nginx sudo systemd netbase libc6 apt dpkg systemd-sysv iproute2 raspberrypi-sys-mods wpasupplicant)
DOCKER_FAMILY=(docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin docker-ce-rootless-extras)
PHASES=(bullseye bookworm trixie)

# ---- output + logging ---------------------------------------------------------------------------------------------------
pass() { printf '  \033[32m✓\033[0m %s\n' "$1"; }
warn() { printf '  \033[33m⚠\033[0m %s\n' "$1"; }
info() { printf '  \033[34mℹ\033[0m %s\n' "$1"; }
section() { printf '\n\033[1m%s\033[0m\n' "$1"; }
have() { command -v "$1" >/dev/null 2>&1; }
join_by() { local sep="$1"; shift; local out="" x; for x in "$@"; do out="${out:+$out$sep}$x"; done; printf '%s' "$out"; }
err() { printf 'host-os-upgrade: %s\n' "$*" >&2; }
now() { printf '%s' "${OSUP_NOW:-$(date +%s)}"; }
utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

FAILURES=()
fail() { warn "$1"; FAILURES+=("$2"); }

# Timestamped (UTC) line to stderr and, when the log dir is writable, to $LOG_DIR/host-os-upgrade.log.
log() {
  local line
  line="$(utc) host-os-upgrade[$$] $*"
  printf '%s\n' "$line" >&2
  if [ -d "$LOG_DIR" ] && [ -w "$LOG_DIR" ]; then printf '%s\n' "$line" >>"$LOG_DIR/host-os-upgrade.log" 2>/dev/null || true; fi
}
PH_NAME=""
PH_T0=0
phase_start() { PH_NAME="$1"; PH_T0="$(date +%s)"; log "phase=$1 start"; }
phase_end() { log "phase=$PH_NAME end rc=$1 duration=$(( $(date +%s) - PH_T0 ))s"; }

# Every external call gets a timeout so a hang names its step (rc 124 is logged with the step name).
ext() {
  local step="$1" secs="$2" rc=0
  shift 2
  timeout "$secs" "$@" || rc=$?
  if [ "$rc" -eq 124 ]; then log "TIMEOUT step=$step after ${secs}s: $*"; fi
  return "$rc"
}

is_root() {
  if [ "${OSUP_TEST:-}" = 1 ] && [ -n "${OSUP_EUID:-}" ]; then [ "$OSUP_EUID" -eq 0 ]; else [ "$(id -u)" -eq 0 ]; fi
}
need_root() { is_root || { err "$1 must run as root (tailscale ssh gowner@pdxrpi0 'sudo -n /usr/local/sbin/host-os-upgrade.sh $1 ...')"; return 1; }; }
need_installed() {
  local me inst
  me="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || true)"
  inst="$(readlink -f "$INSTALLED" 2>/dev/null || true)"
  if [ -z "$me" ] || [ "$me" != "$inst" ]; then
    err "$1 must run from the installed script $INSTALLED (install it first: make host-os-upgrade HOST=<host> ARGS=install)"
    return 1
  fi
}
valid_phase() { local p; for p in "${PHASES[@]}"; do [ "$p" = "$1" ] && return 0; done; return 1; }
valid_phase_or_usrmerge() { valid_phase "$1" || [ "$1" = usrmerge ]; }
in_list() { local needle="$1" x; shift; for x in "$@"; do [ "$x" = "$needle" ] && return 0; done; return 1; }
boot_id() { tr -d '[:space:]' <"$F_BOOT_ID" 2>/dev/null || true; }

# ---- state file -----------------------------------------------------------------------------------------------------------
STATE_STATUS="missing"
STATE_REC=()
STATE_EPOCH=()
STATE_BOOT=()
state_load() {
  STATE_REC=(); STATE_EPOCH=(); STATE_BOOT=()
  if [ ! -e "$STATE_FILE" ]; then STATE_STATUS=missing; return 0; fi
  local content line r e b extra
  if ! content="$(cat "$STATE_FILE" 2>/dev/null)"; then STATE_STATUS=unreadable; return 0; fi
  STATE_STATUS=ok
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    r=""; e=""; b=""; extra=""
    read -r r e b extra <<<"$line" || true
    case "$r" in
      bullseye-done | bookworm-done | trixie-done | usrmerge-done | usrmerge-skipped | scaffold-armed | scaffold-removed) ;;
      *) STATE_STATUS=malformed; return 0 ;;
    esac
    if ! [[ "$e" =~ ^[0-9]+$ ]] || [ -z "$b" ] || [ -n "$extra" ]; then STATE_STATUS=malformed; return 0; fi
    STATE_REC+=("$r"); STATE_EPOCH+=("$e"); STATE_BOOT+=("$b")
  done <<<"$content"
}
has_record() { in_list "$1" "${STATE_REC[@]}"; }
latest_scaffold() {
  local i
  for ((i = ${#STATE_REC[@]} - 1; i >= 0; i--)); do
    case "${STATE_REC[$i]}" in
      scaffold-armed) printf 'armed'; return 0 ;;
      scaffold-removed) printf 'removed'; return 0 ;;
    esac
  done
  printf 'none'
}
# boot id of the latest *-done record (never -skipped or scaffold records)
latest_done_boot() {
  local i
  for ((i = ${#STATE_REC[@]} - 1; i >= 0; i--)); do
    case "${STATE_REC[$i]}" in
      bullseye-done | bookworm-done | trixie-done | usrmerge-done) printf '%s' "${STATE_BOOT[$i]}"; return 0 ;;
    esac
  done
  return 1
}
append_record() {
  mkdir -p "$STATE_DIR"
  printf '%s %s %s\n' "$1" "$(now)" "$(boot_id)" >>"$STATE_FILE"
  chmod 0644 "$STATE_FILE" 2>/dev/null || true
  log "state record appended: $1 (boot $(boot_id))"
}
# Scaffold selector (Design contracts): returns 0 when the scaffold checks are REQUIRED. Fail closed.
SCAF_WHY=""
scaffold_required() {
  local phase="$1" latest
  state_load
  case "$STATE_STATUS" in
    unreadable | malformed) SCAF_WHY="state file $STATE_STATUS: fail closed"; return 0 ;;
    missing)
      if [ "$phase" = bullseye ]; then SCAF_WHY="no state file, phase bullseye"; return 1; fi
      SCAF_WHY="no state file with phase $phase: fail closed"; return 0 ;;
  esac
  latest="$(latest_scaffold)"
  case "$latest" in
    armed) SCAF_WHY="latest scaffold record is scaffold-armed"; return 0 ;;
    removed) SCAF_WHY="latest scaffold record is scaffold-removed"; return 1 ;;
  esac
  if [ "$phase" = bullseye ]; then SCAF_WHY="no scaffold record, phase bullseye"; return 1; fi
  SCAF_WHY="no scaffold record with phase $phase: fail closed"; return 0
}

# ---- gate engine ------------------------------------------------------------------------------------------------------------
RES=()          # "OK|id|msg" / "FAIL|id|msg" / "IGN|id|msg"
IGNORE=" "      # space-padded check ids a --repair run does not enforce
UNHOLD=""       # the one package a --unhold run exempts
chk() { # <id> <0 = pass> <msg>
  if [ "$2" -eq 0 ]; then RES+=("OK|$1|$3")
  elif [[ "$IGNORE" == *" $1 "* ]]; then RES+=("IGN|$1|$3 (ignored: --repair)")
  else RES+=("FAIL|$1|$3"); fi
}
res_reset() { RES=(); }
res_failed_ids() { local r out=() rest; for r in "${RES[@]}"; do case "$r" in FAIL\|*) rest="${r#FAIL|}"; out+=("${rest%%|*}") ;; esac; done; printf '%s\n' "${out[@]}"; }
res_print() {
  local r kind id msg rest
  for r in "${RES[@]}"; do
    kind="${r%%|*}"; rest="${r#*|}"; id="${rest%%|*}"; msg="${rest#*|}"
    case "$kind" in
      OK) pass "$id: $msg" ;;
      IGN) info "$id: $msg" ;;
      *) warn "$id: $msg" ;;
    esac
  done
}
res_has_fail() { local r; for r in "${RES[@]}"; do [[ "$r" == FAIL\|* ]] && return 0; done; return 1; }

epoch_age_ok() { # <epoch> <max age> -> 0 when 0 <= age <= max (a future time beyond 60 s is not fresh)
  local e="$1" max="$2" age
  [[ "$e" =~ ^[0-9]+$ ]] || return 1
  age=$(( $(now) - e ))
  [ "$age" -ge -60 ] && [ "$age" -le "$max" ]
}

marker_check() { # <id> <file> <label> <cure>
  local id="$1" f="$2" label="$3" cure="$4" content owner mode
  if [ ! -r "$f" ]; then chk "$id" 1 "$label marker missing ($f): $cure"; return; fi
  content="$(tr -d '[:space:]' <"$f" 2>/dev/null || true)"
  if ! epoch_age_ok "$content" "$MAX_MARKER_AGE"; then chk "$id" 1 "$label marker stale or malformed (epoch '$content', max age ${MAX_MARKER_AGE}s): $cure"; return; fi
  owner="$(stat -c %U "$f" 2>/dev/null || true)"; mode="$(stat -c %a "$f" 2>/dev/null || true)"
  if [ "$owner" != "$MARKER_OWNER" ] || [ "$mode" != 644 ]; then chk "$id" 1 "$label marker has owner/mode $owner/$mode, expected $MARKER_OWNER/644"; return; fi
  chk "$id" 0 "$label marker fresh"
}

port_listening() { # <port> -> 0 when `ss -ltn` shows it
  local out
  out="$(ext ss "$T_SHORT" ss -ltn 2>/dev/null)" || return 2
  awk -v p=":$1" '$1=="LISTEN" && substr($4, length($4)-length(p)+1) == p {f=1} END{exit !f}' <<<"$out"
}
unit_active() { [ "$(ext is-active "$T_SHORT" systemctl is-active "$1" 2>/dev/null || true)" = active ]; }

expected_holds() { # prints the expected hold list; rc 1 when the baseline cannot give it
  local f p
  printf '%s\n' "${FIXED_HOLDS[@]}"
  f="$BASELINE/libraspberrypi-packages.txt"
  [ -r "$f" ] || return 1
  for p in $(cat "$f"); do printf '%s\n' "$p"; done
  f="$BASELINE/nginx-holds.txt"
  if [ -e "$f" ]; then
    [ -r "$f" ] || return 1
    for p in $(cat "$f"); do printf '%s\n' "$p"; done
  fi
}

check_holds() {
  local out exp have_list p expected_out
  if ! out="$(ext showhold "$T_SHORT" apt-mark showhold 2>&1)"; then chk holds 1 "apt-mark showhold failed: $out"; return; fi
  if ! expected_out="$(expected_holds)"; then chk holds 1 "cannot build the expected hold list (baseline libraspberrypi-packages.txt or nginx-holds.txt unreadable)"; return; fi
  mapfile -t exp < <(printf '%s\n' "$expected_out" | sed '/^$/d' | sort -u)
  mapfile -t have_list < <(printf '%s\n' "$out" | sed '/^$/d' | sort -u)
  local bad=0
  for p in "${exp[@]}"; do
    [ "$p" = "$UNHOLD" ] && continue
    if ! in_list "$p" "${have_list[@]}"; then chk "hold-missing:$p" 1 "$p is not held (apt-mark showhold)"; bad=1; fi
  done
  for p in "${have_list[@]}"; do
    [ "$p" = "$UNHOLD" ] && continue
    if ! in_list "$p" "${exp[@]}"; then chk "hold-extra:$p" 1 "$p is held but not on the expected list (nginx-holds.txt lists installed nginx packages)"; bad=1; fi
  done
  if [ "$bad" -eq 0 ]; then chk holds 0 "${#exp[@]} packages held, matching the expected list"; fi
}

baseline_compare() { # <baseline name> <live file> <id>
  local name="$1" live="$2" id="$3"
  if [ -e "$BASELINE/$name.ABSENT" ]; then
    if [ -e "$live" ]; then chk "$id" 1 "$live exists but the baseline records it as absent"; else chk "$id" 0 "$live absent as in the baseline"; fi
    return
  fi
  if [ ! -r "$BASELINE/$name" ]; then chk "$id" 1 "baseline file $BASELINE/$name missing"; return; fi
  if [ ! -r "$live" ]; then chk "$id" 1 "$live missing or unreadable"; return; fi
  if cmp -s "$BASELINE/$name" "$live"; then chk "$id" 0 "$live identical to the baseline"; else chk "$id" 1 "$live differs from the baseline"; fi
}

service_enabled() { # <unit> -> 0 when enabled
  local v
  v="$(ext is-enabled "$T_SHORT" systemctl is-enabled "$1" 2>/dev/null || true)"
  case "$v" in enabled | enabled-runtime | alias) return 0 ;; esac
  return 1
}

# Checks that need root (or the world-readable data root can read): sshd -t, bootloader, baseline files, manifest, :2222.
root_checks() { # <phase>
  local phase="$1" out want f missing=() rc
  rc=0; out="$(ext sshd-t "$T_SHORT" sshd -t 2>&1)" || rc=$?
  if [ "$rc" -eq 0 ]; then chk sshd-t 0 "sshd -t rc 0"; else chk sshd-t 1 "sshd -t failed (rc $rc) or could not run: $(head -3 <<<"$out" | tr '\n' ' ')"; fi
  if [ ! -r "$BASELINE/bootloader_version.txt" ]; then chk bootloader 1 "baseline bootloader_version.txt missing"
  elif ! out="$(ext vcgencmd "$T_SHORT" vcgencmd bootloader_version 2>&1)"; then chk bootloader 1 "vcgencmd bootloader_version failed: $out"
  else
    want="$(cat "$BASELINE/bootloader_version.txt")"
    if [ "$out" = "$want" ]; then chk bootloader 0 "bootloader version equals the baseline"; else chk bootloader 1 "bootloader version differs from the baseline"; fi
  fi
  for f in "${BASE_FILES[@]}"; do
    if [ ! -e "$BASELINE/$f" ] && [ ! -e "$BASELINE/$f.ABSENT" ]; then missing+=("$f"); fi
  done
  if [ "${#missing[@]}" -eq 0 ]; then chk baseline-files 0 "all ${#BASE_FILES[@]} baseline files present"; else chk baseline-files 1 "baseline files missing: ${missing[*]}"; fi
  if [ ! -r "$EXPORT_DIR/MANIFEST.sha256" ]; then chk manifest 1 "$EXPORT_DIR/MANIFEST.sha256 missing or unreadable"
  else
    rc=0
    (cd "$EXPORT_DIR" && ext manifest "$T_MED" sha256sum -c --status MANIFEST.sha256) >/dev/null 2>&1 || rc=$?
    if [ "$rc" -eq 0 ]; then chk manifest 0 "export MANIFEST.sha256 verifies"; else chk manifest 1 "export MANIFEST.sha256 does not verify (rc $rc)"; fi
  fi
  if scaffold_required "$phase"; then
    rc=0; port_listening 2222 || rc=$?
    if [ "$rc" -eq 0 ]; then chk rescue-listen 0 ":2222 listening ($SCAF_WHY)"; else chk rescue-listen 1 ":2222 is not listening or ss could not run ($SCAF_WHY)"; fi
  fi
}

ROOT_RESULT_IDS_BASE=(sshd-t bootloader baseline-files manifest)
# `gate` side: read the world-readable gate-root result; missing/stale/wrong-phase/failed/incomplete is red.
root_result_checks() { # <phase>
  local phase="$1" f="$LOG_DIR/gate-root.result" content line epoch="" rphase="" end=0 id need=() seen=() kind
  if [ ! -r "$f" ]; then chk root-result 1 "root result $f missing or unreadable: run the root gate block (blocks gate-root --phase $phase)"; return; fi
  if ! content="$(cat "$f" 2>/dev/null)"; then chk root-result 1 "root result unreadable"; return; fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in
      epoch=*) epoch="${line#epoch=}" ;;
      phase=*) rphase="${line#phase=}" ;;
      END) end=1 ;;
      PASS\ * | FAIL\ *)
        kind="${line%% *}"; id="${line#* }"; id="${id%% *}"
        seen+=("$id")
        if [ "$kind" = PASS ]; then chk "root:$id" 0 "root check passed: $id"; else chk "root:$id" 1 "root check failed: ${line#* }"; fi ;;
      *) chk root-result 1 "unrecognised line in the root result: $line"; return ;;
    esac
  done <<<"$content"
  if [ "$end" -ne 1 ]; then chk root-result 1 "root result is truncated (no END line)"; return; fi
  if ! epoch_age_ok "$epoch" "$MAX_ROOT_RESULT_AGE"; then chk root-result 1 "root result stale or malformed (epoch '$epoch', max age ${MAX_ROOT_RESULT_AGE}s): redo the root gate block"; return; fi
  if [ "$rphase" != "$phase" ]; then chk root-result 1 "root result is for phase '$rphase', not '$phase': redo the root gate block with --phase $phase"; return; fi
  need=("${ROOT_RESULT_IDS_BASE[@]}")
  if scaffold_required "$phase"; then need+=(rescue-listen); fi
  for id in "${need[@]}"; do
    if ! in_list "$id" "${seen[@]}"; then chk "root:$id" 1 "root check $id did not run (missing from the root result)"; fi
  done
  chk root-result 0 "root result fresh and for phase $phase"
}

# The non-root checks; also run directly by `run` and `unit` (which execute as root).
user_checks() { # <phase>
  local phase="$1" out f p bad names lnames allow n rc
  # dpkg
  if out="$(ext dpkg-audit "$T_MED" dpkg --audit 2>&1)" && [ -z "$out" ]; then chk dpkg-audit 0 "dpkg --audit empty"
  else chk dpkg-audit 1 "dpkg --audit not clean: $(head -3 <<<"$out" | tr '\n' ' ')"; fi
  if ! out="$(ext dpkg-query "$T_MED" dpkg-query -W -f='${db:Status-Abbrev}|${Package}\n' 2>&1)"; then chk dpkg-half 1 "dpkg-query failed: $out"
  else
    bad="$(printf '%s\n' "$out" | awk -F'|' 'NF>=2 {s=substr($1,2,1); if (s=="F"||s=="H"||s=="U"||s=="W"||s=="t") printf "%s ", $2}')"
    if [ -z "$bad" ]; then chk dpkg-half 0 "no half-configured packages"; else chk dpkg-half 1 "half-installed/configured packages: $bad"; fi
  fi
  # failed units against the allowlist
  if [ ! -r "$BASELINE/failed-ok.txt" ]; then chk failed-units 1 "baseline failed-ok.txt missing"
  elif ! out="$(ext failed-units "$T_SHORT" systemctl --failed --no-legend --plain 2>&1)"; then chk failed-units 1 "systemctl --failed could not run: $out"
  else
    allow="$(cat "$BASELINE/failed-ok.txt")"
    mapfile -t names < <(printf '%s\n' "$out" | sed 's/^[●* ]*//' | awk 'NF {print $1}')
    local nonosup=() osup=()
    for n in "${names[@]}"; do
      if grep -qxF -- "$n" <<<"$allow"; then continue; fi
      case "$n" in osup-*) osup+=("$n") ;; *) nonosup+=("$n") ;; esac
    done
    if [ "${#nonosup[@]}" -eq 0 ]; then chk failed-units 0 "no failed units outside the allowlist"; else chk failed-units 1 "failed units not in failed-ok.txt: ${nonosup[*]}"; fi
    if [ "${#osup[@]}" -eq 0 ]; then chk failed-osup 0 "no failed osup-* units"; else chk failed-osup 1 "failed osup-* units: ${osup[*]}"; fi
  fi
  # sshd config
  if grep -Eq '^[[:space:]]*TrustedUserCAKeys[[:space:]]+' "$F_SSHD_CONFIG" 2>/dev/null && grep -Eq '^[[:space:]]*PasswordAuthentication[[:space:]]+no' "$F_SSHD_CONFIG" 2>/dev/null; then
    chk sshd-config 0 "sshd_config has TrustedUserCAKeys and PasswordAuthentication no"
  else chk sshd-config 1 "$F_SSHD_CONFIG lacks TrustedUserCAKeys or PasswordAuthentication no"; fi
  # fixed baseline
  baseline_compare fstab "$F_FSTAB" base-fstab
  baseline_compare cmdline.txt "$F_CMDLINE" base-cmdline
  baseline_compare dhcpcd.conf "$F_DHCPCD" base-dhcpcd-conf
  baseline_compare wait.conf "$F_WAIT" base-wait-conf
  baseline_compare config.txt "$F_CONFIG" base-config-txt
  if [ ! -r "$BASELINE/kernel8.img.sha256" ]; then chk base-kernel 1 "baseline kernel8.img.sha256 missing"
  elif ! out="$(ext sha256sum "$T_MED" sha256sum "$F_KERNEL" 2>&1)"; then chk base-kernel 1 "cannot hash $F_KERNEL: $out"
  elif [ "$(awk '{print $1}' "$BASELINE/kernel8.img.sha256")" = "${out%% *}" ]; then chk base-kernel 0 "$F_KERNEL hash equals the baseline"
  else chk base-kernel 1 "$F_KERNEL hash differs from the baseline"; fi
  for f in libraspberrypi-packages.txt failed-ok.txt bootloader_version.txt; do
    if [ ! -e "$BASELINE/$f" ]; then chk "base-$f" 1 "baseline file $f missing"; fi
  done
  if [ -d "$D_MODULES" ] && [ -n "$(ls -A "$D_MODULES" 2>/dev/null)" ]; then chk base-modules 0 "$D_MODULES intact"; else chk base-modules 1 "$D_MODULES missing or empty"; fi
  # network + services
  if out="$(ext dpkg-query "$T_MED" dpkg-query -W -f='${db:Status-Abbrev}|${Package}\n' 2>/dev/null)" && grep -Eq '^ii .*\|(dhcpcd5|dhcpcd|dhcpcd-base)$' <<<"$out" && service_enabled dhcpcd.service; then
    chk dhcpcd 0 "dhcpcd (or its renamed package) installed and enabled"
  else chk dhcpcd 1 "dhcpcd (or dhcpcd-base) is not installed and enabled"; fi
  bad=""
  for p in networking.service tailscaled.service; do service_enabled "$p" || bad="$bad $p"; done
  if ! { service_enabled ssh.service || service_enabled ssh.socket; }; then bad="$bad ssh(.service|.socket)"; fi
  if [ -z "$bad" ]; then chk services-enabled 0 "networking, ssh and tailscaled enabled"; else chk services-enabled 1 "not enabled:$bad"; fi
  if out="$(ext tailscale "$T_SHORT" tailscale status 2>&1)" && ! grep -Eqi 'stopped|logged out|needslogin' <<<"$out"; then chk tailscale 0 "tailscale status up (path A)"
  else chk tailscale 1 "tailscale is not up (path A): $(head -1 <<<"$out")"; fi
  if ! out="$(ext ip-link "$T_SHORT" ip -br link 2>&1)"; then chk links 1 "ip -br link failed: $out"
  else
    lnames="$(printf '%s\n' "$out" | awk 'NF {n=$1; sub(/@.*/, "", n); print n}' | sort | tr '\n' ' ')"
    if [[ " $lnames" != *" eth0 "* ]] || [[ " $lnames" != *" wlan0 "* ]] || [[ " $lnames" != *" lo "* ]]; then chk links 1 "interface names changed (eth0, wlan0 and lo must all exist): $lnames"
    else chk links 0 "interface names unchanged (eth0, wlan0, lo present): $lnames"; fi
  fi
  # a leftover osup policy-rc.d (from a dead unit) would silently block every service start
  if [ -e "$F_POLICY_RC" ] && grep -q '^# osup' "$F_POLICY_RC" 2>/dev/null && ! osup_unit_active; then
    chk policy-rc 1 "stale osup policy-rc.d at $F_POLICY_RC and no osup-* unit is active (remove: host-os-upgrade.sh run/unit clears it, or rm it by hand)"
  else chk policy-rc 0 "no stale osup policy-rc.d"; fi
  marker_check pathb "$PATHB_MARKER" "path-B" "run the B check block"
  # scaffold checks (selected by the state file; fail closed)
  if scaffold_required "$phase"; then
    info "scaffold checks required: $SCAF_WHY"
    marker_check rescue-marker "$RESCUE_MARKER" "rescue (:2222)" "run the B check block with --rescue"
    if unit_active sshd-rescue.service; then chk rescue-active 0 "sshd-rescue.service active"; else chk rescue-active 1 "sshd-rescue.service is not active"; fi
    # sshd's pre-auth chroot: without it every sshd (rescue or main) refuses to start or to accept a login
    if [ -d "$PRIVSEP_DIR" ]; then chk privsep-dir 0 "$PRIVSEP_DIR exists"
    else chk privsep-dir 1 "$PRIVSEP_DIR is missing (sshd cannot start or accept logins; the dead-man recreates it within a minute, or: mkdir -p -m 0755 $PRIVSEP_DIR)"; fi
    deadman_check
  else info "scaffold checks not required: $SCAF_WHY"; fi
  # holds, masks, watchdog
  check_holds
  out="$(ext is-enabled "$T_SHORT" systemctl is-enabled rpi-eeprom-update.service 2>/dev/null || true)"
  if [ "$out" = masked ]; then chk eeprom-masked 0 "rpi-eeprom-update.service masked"; else chk eeprom-masked 1 "rpi-eeprom-update.service is '$out', expected masked"; fi
  out="$(ext watchdog "$T_SHORT" systemctl show -p RuntimeWatchdogUSec --value 2>/dev/null || true)"
  # the drop-in is required: the RPi default (40-rpi-enable-watchdog.conf, 1min) exceeds the bcm2835 15s hardware max,
  # so systemd fails to arm it while RuntimeWatchdogUSec still reports 1min
  if [ -r "$F_WATCHDOG" ] && [ -n "$out" ] && [ "$out" != 0 ] && [ "$out" != 0s ]; then chk watchdog 0 "watchdog armed (RuntimeWatchdogUSec=$out)"; else chk watchdog 1 "watchdog not armed (drop-in $F_WATCHDOG, RuntimeWatchdogUSec='$out')"; fi
  # trixie transition
  if [ "$phase" = trixie ]; then
    out="$(ext dpkg-query "$T_SHORT" dpkg-query -W -f='${Version}' openssh-server 2>/dev/null || true)"
    if [ -n "$out" ] && ext compare "$T_SHORT" dpkg --compare-versions "$out" ge "$MIN_OPENSSH" 2>/dev/null; then chk openssh-version 0 "openssh-server $out >= $MIN_OPENSSH"
    else chk openssh-version 1 "openssh-server '$out' is older than $MIN_OPENSSH (bump openssh first)"; fi
    rc=0; usr_merged || rc=$?
    if [ "$rc" -eq 0 ]; then chk usrmerge-links 0 "/bin, /lib, /sbin are symlinks"; else chk usrmerge-links 1 "/bin, /lib or /sbin is not a symlink (usr-merge needed before trixie)"; fi
  fi
}

# live dead-man timer: active, with an ExecStart that lacks --dry-run (a dry-run-only timer is red)
deadman_check() {
  local exec reason
  # a helper stopped after a failed restore is inert: every later tick is a no-op, so the safety net is gone
  if [ -e "$RUN_DIR/deadman.stopped" ]; then
    chk deadman-stopped 1 "the dead-man helper is STOPPED after a failed restore ($RUN_DIR/deadman.stopped): inspect /var/log/osup/deadman.log, fix the cause, remove that file, then re-arm: osup-deadman.sh arm live"
    return
  fi
  # both modes together would double-restart ssh and share counters: only the live timer may run in the real window
  if unit_active "$DEADMAN_DRY_TIMER" && unit_active "$DEADMAN_LIVE_TIMER"; then
    chk deadman 1 "both $DEADMAN_DRY_TIMER and $DEADMAN_LIVE_TIMER are active (disarm dry: osup-deadman.sh disarm dry)"
    return
  fi
  if ! unit_active "$DEADMAN_LIVE_TIMER"; then
    if unit_active "$DEADMAN_DRY_TIMER"; then chk deadman 1 "only the dry-run dead-man timer is active; the live timer $DEADMAN_LIVE_TIMER is not (re-arm needed after a reboot)"
    else chk deadman 1 "dead-man live timer $DEADMAN_LIVE_TIMER is not active (re-arm needed after a reboot)"; fi
    return
  fi
  exec="$(ext show-exec "$T_SHORT" systemctl show -p ExecStart --value "$DEADMAN_LIVE_SERVICE" 2>/dev/null || true)"
  if [ -z "$exec" ]; then chk deadman 1 "cannot read ExecStart of $DEADMAN_LIVE_SERVICE"
  elif [[ "$exec" == *--dry-run* ]]; then chk deadman 1 "$DEADMAN_LIVE_SERVICE ExecStart contains --dry-run"
  else
    chk deadman 0 "live dead-man timer active without --dry-run"
    # an armed helper whose guards are stuck busy would never act: that is a missing net, not a green one
    if reason="$(deadman_guard_problem)"; then chk deadman-guards 1 "dead-man inert: $reason"; else chk deadman-guards 0 "dead-man guards fresh and not stuck busy"; fi
  fi
}

# Print the problem and return 0 when the LIVE helper's guard record says it cannot act (missing or stale record, or busy for more
# than DEADMAN_BUSY_MAX seconds with no osup-* unit among the reasons); return 1 (silent) when the record is fresh and fine.
# Callers only ask while the live timer is active. The record is written by every live tick (osup-deadman.sh record_guards).
deadman_guard_problem() {
  local f="$RUN_DIR/deadman-live.guards" ep st since osup reason t age spell
  t="$(now)"
  if [ ! -r "$f" ]; then printf 'no guard record %s while the live timer is active (no live tick has run yet, or the helper cannot write it): wait one minute and redo the check; if it persists read /var/log/osup/deadman.log' "$f"; return 0; fi
  ep="$(sed -n 's/^epoch=//p' "$f" | head -1)"; st="$(sed -n 's/^state=//p' "$f" | head -1)"; since="$(sed -n 's/^busy_since=//p' "$f" | head -1)"
  osup="$(sed -n 's/^osup_active=//p' "$f" | head -1)"; reason="$(sed -n 's/^reason=//p' "$f" | head -1)"
  if [[ ! "$ep" =~ ^[0-9]+$ ]]; then printf 'the guard record %s is malformed (no epoch)' "$f"; return 0; fi
  age=$(( t - ep ))
  if [ "$age" -gt "$DEADMAN_GUARD_STALE" ]; then printf 'the guard record is %ss old (limit %ss): the live helper has not completed a tick' "$age" "$DEADMAN_GUARD_STALE"; return 0; fi
  case "$st" in
    idle) return 1 ;;
    busy)
      if [[ ! "$since" =~ ^[0-9]+$ ]]; then printf 'the guard record %s is malformed (busy without busy_since)' "$f"; return 0; fi
      spell=$(( t - since ))
      if [ "$osup" != 1 ] && [ "$spell" -gt "$DEADMAN_BUSY_MAX" ]; then
        printf 'the live helper has been blocked by its guards for %ss with no osup-* unit active, so it would NOT act on a fault: %s(cure the cause, e.g. stop unattended-upgrades, install psmisc, fix dpkg --audit)' "$spell" "$reason"; return 0
      fi
      return 1 ;;
    *) printf 'the guard record %s has an unknown state "%s"' "$f" "$st"; return 0 ;;
  esac
}

usr_merged() { local d; for d in bin lib sbin; do [ -L "$ROOT_DIR/$d" ] || return 1; done; }

default_phase() {
  local c
  # shellcheck disable=SC1090
  c="$(. "$F_OS_RELEASE" 2>/dev/null && printf '%s' "${VERSION_CODENAME:-}")" || c=""
  if valid_phase "$c"; then printf '%s' "$c"; return 0; fi
  return 1
}

# ---- gate commands -----------------------------------------------------------------------------------------------------------
parse_phase_flag() { # sets GPHASE from "$@" (--phase P); rest in GREST
  GPHASE=""; GREST=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --phase) [ "$#" -ge 2 ] || { err "missing value for --phase"; return 2; }; GPHASE="$2"; shift 2 ;;
      *) GREST+=("$1"); shift ;;
    esac
  done
  if [ -z "$GPHASE" ]; then
    GPHASE="$(default_phase)" || { err "cannot infer the phase from $F_OS_RELEASE: pass --phase bullseye|bookworm|trixie"; return 2; }
  fi
  valid_phase "$GPHASE" || { err "unknown phase: $GPHASE (bullseye|bookworm|trixie)"; return 2; }
}

gate_summary() { # <label> <phase>
  local ids
  res_print
  section "Summary"
  if res_has_fail; then
    ids="$(res_failed_ids | tr '\n' ' ')"
    warn "$1 RED phase=$2: ${ids}"
    log "gate $1 phase=$2 verdict=RED failed: $ids"
    return 1
  fi
  pass "$1 GREEN phase=$2"
  log "gate $1 phase=$2 verdict=GREEN"
}

cmd_gate() {
  local rc=0
  parse_phase_flag "$@" || return 2
  [ "${#GREST[@]}" -eq 0 ] || { err "unknown argument: ${GREST[0]}"; return 2; }
  res_reset
  section "Go/no-go gate (non-root part) — phase $GPHASE"
  root_result_checks "$GPHASE"
  user_checks "$GPHASE"
  gate_summary gate "$GPHASE" || rc=$?
  return "$rc"
}

cmd_gate_root() {
  local rc=0 out tmp line kind rest id msg
  parse_phase_flag "$@" || return 2
  [ "${#GREST[@]}" -eq 0 ] || { err "unknown argument: ${GREST[0]}"; return 2; }
  need_root gate-root || return 1
  res_reset
  section "Go/no-go gate (root part) — phase $GPHASE"
  root_checks "$GPHASE"
  tmp="$LOG_DIR/gate-root.result.tmp.$$"
  mkdir -p "$LOG_DIR"
  {
    printf 'epoch=%s\nphase=%s\n' "$(now)" "$GPHASE"
    for line in "${RES[@]}"; do
      kind="${line%%|*}"; rest="${line#*|}"; id="${rest%%|*}"; msg="${rest#*|}"
      msg="${msg//$'\n'/ }"
      if [ "$kind" = FAIL ]; then printf 'FAIL %s %s\n' "$id" "$msg"; else printf 'PASS %s %s\n' "$id" "$msg"; fi
    done
    printf 'END\n'
  } >"$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$LOG_DIR/gate-root.result"
  info "wrote $LOG_DIR/gate-root.result"
  gate_summary gate-root "$GPHASE" || rc=$?
  return "$rc"
}

# Gate as `run`/`unit` need it: everything re-evaluated locally as root (root checks direct, the local tailscale check
# stands in for the path-A login). Prints the failed check ids; returns 1 when red.
gate_local() { # <phase>
  local ids
  res_reset
  root_checks "$1"
  user_checks "$1"
  if res_has_fail; then
    res_print >&2
    ids="$(res_failed_ids | tr '\n' ' ')"
    err "gate red: ${ids}"
    log "local gate phase=$1 verdict=RED failed: $ids"
    return 1
  fi
  log "local gate phase=$1 verdict=GREEN"
}

# ---- apt helpers ------------------------------------------------------------------------------------------------------------
PHASE_APT=()
phase_apt_args() {
  case "$1" in
    bullseye | bookworm | trixie) PHASE_APT=(full-upgrade) ;;
    usrmerge) PHASE_APT=(install usrmerge) ;;
    *) return 1 ;;
  esac
}
export_noninteractive() { export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none NEEDRESTART_SUSPEND=1; }
refuse_confnew() { # <args...>
  local a
  for a in "$@"; do
    case "$a" in *force-confnew*) err "refusing --force-confnew (local conffiles always win)"; return 1 ;; esac
  done
}

held_changed_list() { # <sim file> -> the names under apt's "held packages will be changed:" header, sorted, space-joined
  awk '/held packages will be changed:/ {f=1; next} f && /^ / {for (i = 1; i <= NF; i++) print $i; next} {f=0}' "$1" \
    | sort -u | tr '\n' ' ' | sed 's/ $//'
}

# Machine-check a saved `apt-get -s` simulation: denylist, held packages, optionally the disk need. Prints offenders.
sim_check() { # <sim file> <disk 0|1> <label> [<space file: the --assume-no output, needed when disk is 1>]
  local sim="$1" disk="$2" label="$3" space="${4:-}" bad=0 name held_out held inst_dhcp=0 line p
  local remv=() inst=()
  while IFS= read -r line; do
    case "$line" in
      Remv\ * | Purg\ *) read -r _ name _ <<<"$line"; remv+=("$name") ;;
      Inst\ *) read -r _ name _ <<<"$line"; inst+=("$name") ;;
    esac
  done <"$sim"
  in_list dhcpcd-base "${inst[@]}" && inst_dhcp=1
  for name in "${remv[@]}"; do
    case "$name" in
      dhcpcd5 | dhcpcd)
        if [ "$inst_dhcp" -eq 1 ] && [ -e "$F_DHCPCD" ]; then continue; fi
        err "$label: simulation REMOVES $name without 'Inst dhcpcd-base' and a kept $F_DHCPCD"; bad=1 ;;
      dhcpcd*) err "$label: simulation removes denylisted package $name"; bad=1 ;;
      *) for p in "${REMV_DENY[@]}"; do
           if [ "$name" = "$p" ]; then err "$label: simulation removes denylisted package $name"; bad=1; fi
         done ;;
    esac
  done
  if ! held_out="$(ext showhold "$T_SHORT" apt-mark showhold 2>&1)"; then err "$label: apt-mark showhold failed: $held_out"; bad=1
  else
    for held in $held_out; do
      [ "$held" = "$UNHOLD" ] && continue
      if in_list "$held" "${remv[@]}" || in_list "$held" "${inst[@]}"; then err "$label: held package $held is marked for change by the simulation"; bad=1; fi
    done
  fi
  # an --unhold unit simulates with --allow-change-held-packages: apt then lists the held packages it changes, and that
  # list must be exactly $UNHOLD; any other mention (or an unparsable list) stays red
  if grep -qi 'held packages' "$sim"; then
    if [ -z "$UNHOLD" ] || [ "$(held_changed_list "$sim")" != "$UNHOLD" ]; then
      err "$label: the simulation mentions held packages being changed"; bad=1
    fi
  fi
  if [ "$disk" -eq 1 ]; then disk_check "$space" "$label" || bad=1; fi
  [ "$bad" -eq 0 ]
}

to_bytes() { # <number> <B|kB|MB|GB|TB>
  local n="${1//,/}" m
  case "$2" in B) m=1 ;; kB) m=1000 ;; MB) m=1000000 ;; GB) m=1000000000 ;; TB) m=1000000000000 ;; *) return 1 ;; esac
  awk -v n="$n" -v m="$m" 'BEGIN{printf "%.0f", n*m}'
}

# need = the extra disk the install uses + the archives to download (both land on the same filesystem); must stay under 20% of free
# The `apt-get --assume-no <args>` output must be a declined run ("Abort.", rc 1) with the summary line, or a no-op (rc 0, nothing to do).
space_shape_ok() { # <space file> <rc> <label>
  local f="$1" rc="$2" label="$3"
  case "$rc" in
    1)
      if grep -q '^Abort\.' "$f" && grep -Eq '^[0-9]+ upgraded, [0-9]+ newly installed, [0-9]+ to remove' "$f"; then return 0; fi
      err "$label: apt-get --assume-no exited 1 but the output has no 'Abort.' and summary line (unexpected shape, see $f)"; return 1 ;;
    0)
      if grep -Eq '^0 upgraded, 0 newly installed, 0 to remove' "$f"; then return 0; fi
      err "$label: apt-get --assume-no exited 0 but it is not a no-op (unexpected shape, see $f)"; return 1 ;;
    *) err "$label: apt-get --assume-no failed with rc $rc: $(tail -3 "$f" | tr '\n' ' ')"; return 1 ;;
  esac
}

disk_check() { # <space file (apt-get --assume-no output)> <label>
  local sim="$1" line arch_line add=0 arch=0 bytes free
  line="$(grep -E 'additional disk space will be used|disk space will be freed' "$sim" | tail -1 || true)"
  arch_line="$(grep -E '^Need to get ' "$sim" | tail -1 || true)"
  if [ -z "$line" ] && [ -z "$arch_line" ]; then
    if grep -Eq '^0 upgraded, 0 newly installed, 0 to remove' "$sim"; then return 0; fi
    err "$sim: no disk-space line in the simulation and it is not a no-op: cannot parse the disk need"; return 1
  fi
  if [ -n "$line" ] && [[ "$line" != *"will be freed"* ]]; then
    if ! [[ "$line" =~ ([0-9][0-9,]*(\.[0-9]+)?)[[:space:]]*(B|kB|MB|GB|TB)[[:space:]]+of[[:space:]]+additional ]]; then
      err "$sim: cannot parse the disk need from: $line"; return 1
    fi
    add="$(to_bytes "${BASH_REMATCH[1]}" "${BASH_REMATCH[3]}")"
  fi
  if [ -n "$arch_line" ]; then
    if ! [[ "$arch_line" =~ ([0-9][0-9,]*(\.[0-9]+)?)[[:space:]]*(B|kB|MB|GB|TB)[[:space:]]+of[[:space:]]+archives ]]; then
      err "$sim: cannot parse the archive size from: $arch_line"; return 1
    fi
    arch="$(to_bytes "${BASH_REMATCH[1]}" "${BASH_REMATCH[3]}")"
  fi
  bytes=$(( add + arch ))
  free="$(ext df "$T_SHORT" df -P -B1 "$DF_PATH" 2>/dev/null | awk 'NR==2 {print $4}')" || free=""
  if ! [[ "$free" =~ ^[0-9]+$ ]]; then err "$sim: cannot read free space on $DF_PATH"; return 1; fi
  if [ $((bytes * 5)) -lt "$free" ]; then log "disk need $bytes B (install $add + archives $arch) is under 20% of the $free B free on $DF_PATH"; return 0; fi
  err "$sim: disk need $bytes B (install $add + archives $arch) is 20% or more of the $free B free on $DF_PATH"; return 1
}

# ---- sources (prepare) ------------------------------------------------------------------------------------------------------
add_nonfree_firmware() { # <deb line> -> the line with non-free-firmware appended to the components, before any trailing comment
  local line="$1" pre post trimmed sp
  pre="${line%%#*}"; post="${line#"$pre"}"
  if [[ "$pre" =~ [[:space:]]non-free([[:space:]]|$) ]] && [[ "$pre" != *non-free-firmware* ]]; then
    trimmed="${pre%"${pre##*[![:space:]]}"}"
    sp="${pre#"$trimmed"}"
    if [ -n "$post" ]; then printf '%s non-free-firmware%s%s' "$trimmed" "$sp" "$post"; else printf '%s non-free-firmware' "$trimmed"; fi
  else printf '%s' "$line"; fi
}

# <file> <from-codename> <to-suite> <drop-debian 0|1>; sets SRC_BAD. The from-codename is the PREDECESSOR of the hop.
rewrite_list_file() {
  local f="$1" pred="$2" suite="$3" dropdeb="$4" tmp line out re
  tmp="$(mktemp)"
  re='^(deb(-src)?)[[:space:]]+(\[[^]]*\][[:space:]]+)?[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+(.*)$'
  while IFS= read -r line || [ -n "$line" ]; do
    out="$line"
    if [[ "$line" =~ ^[[:space:]]*deb(-src)?[[:space:]] ]]; then
      case "$line" in
        *deb.debian.org* | *security.debian.org* | *ftp.*.debian.org*)
          if [ "$dropdeb" -eq 1 ]; then out="# moved to debian.sources by host-os-upgrade: $line"
          else out="$(add_nonfree_firmware "${line//$pred/$suite}")"; fi ;;
        *postgresql.org*)
          if [[ "$line" =~ $re ]]; then out="${BASH_REMATCH[1]} ${BASH_REMATCH[3]}https://apt.postgresql.org/pub/repos/apt $suite-pgdg ${BASH_REMATCH[4]}"
          else SRC_BAD+=("unparseable pgdg line in $f: $line"); fi ;;
        *raspberrypi.org* | *raspberrypi.com*) out="${line//$pred/$suite}" ;;
        # the plan keeps these three vendors' lines exactly as they are (their repos carry their own suite policy)
        *pkg.cloudflare.com* | *download.docker.com* | *pkgs.tailscale.com*) ;;
        *) if [[ "$line" == *"$pred"* ]]; then SRC_BAD+=("unclassified source mentions $pred in $f: $line"); fi ;;
      esac
    fi
    printf '%s\n' "$out" >>"$tmp"
  done <"$f"
  cat "$tmp" >"$f"
  rm -f "$tmp"
}

write_trixie_debian_sources() {
  local f="$APT_DIR/sources.list.d/debian.sources"
  mkdir -p "$APT_DIR/sources.list.d"
  cat >"$f" <<'EOF'
Types: deb
URIs: http://deb.debian.org/debian
Suites: trixie trixie-updates
Components: main contrib non-free non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: http://deb.debian.org/debian-security
Suites: trixie-security
Components: main contrib non-free non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
}

# Copy the apt sources into <dest>, staged: a failed copy never leaves an empty or partial <dest>.
snapshot_sources() { # <dest dir>
  local dest="$1" tmp="$1.tmp.$$"
  rm -rf "$tmp"
  mkdir -p "$tmp" || return 1
  if [ -e "$APT_DIR/sources.list" ]; then cp -a "$APT_DIR/sources.list" "$tmp/" || { rm -rf "$tmp"; return 1; }; fi
  if [ -d "$APT_DIR/sources.list.d" ]; then cp -a "$APT_DIR/sources.list.d" "$tmp/" || { rm -rf "$tmp"; return 1; }; fi
  mv "$tmp" "$dest" || { rm -rf "$tmp"; return 1; }
}
# Put the apt sources back exactly as <snapshot dir> holds them (also removes files the rewrite added, like debian.sources).
restore_sources_from() { # <snapshot dir>
  local snap="$1"
  [ -d "$snap" ] || return 1
  rm -f "$APT_DIR/sources.list"
  rm -rf "$APT_DIR/sources.list.d"
  if [ -e "$snap/sources.list" ]; then cp -a "$snap/sources.list" "$APT_DIR/" || return 1; fi
  if [ -d "$snap/sources.list.d" ]; then cp -a "$snap/sources.list.d" "$APT_DIR/" || return 1; fi
  return 0
}

rewrite_sources() { # <bookworm|trixie> <predecessor codename>; returns 1 when an unclassified source needs a human
  local suite="$1" pred="$2" f bak dropdeb=0
  SRC_BAD=()
  bak="$STATE_DIR/apt-backup-pre-$suite"
  if [ ! -e "$bak" ]; then
    if snapshot_sources "$bak"; then log "backed up apt sources to $bak"
    else SRC_BAD+=("could not back up the apt sources to $bak"); return 1; fi
  fi
  [ "$suite" = trixie ] && dropdeb=1
  for f in "$APT_DIR/sources.list" "$APT_DIR"/sources.list.d/*.list; do
    [ -f "$f" ] || continue
    rewrite_list_file "$f" "$pred" "$suite" "$dropdeb"
  done
  for f in "$APT_DIR"/sources.list.d/*.sources; do
    [ -f "$f" ] || continue
    if grep -Eq 'download.docker.com|pkgs.tailscale.com|pkg.cloudflare.com' "$f"; then continue; fi
    if grep -q "$pred" "$f"; then SRC_BAD+=("unclassified deb822 source mentions $pred: $f"); fi
  done
  if [ "$suite" = trixie ]; then
    write_trixie_debian_sources
    if [ -f "$APT_DIR/sources.list" ]; then
      if grep -Eq '^[[:space:]]*deb' "$APT_DIR/sources.list"; then SRC_BAD+=("sources.list still has active non-Debian lines"); fi
      mv -f "$APT_DIR/sources.list" "$STATE_DIR/sources.list.pre-trixie"
    fi
  fi
  [ "${#SRC_BAD[@]}" -eq 0 ]
}

src_hash() { # <phase> -> sha256 of the apt sources and the simulation
  local f
  {
    for f in "$APT_DIR/sources.list" "$APT_DIR"/sources.list.d/*; do
      if [ -f "$f" ]; then printf '%s\n' "$f"; cat "$f"; fi
    done
    printf 'SIM\n'
    cat "$LOG_DIR/$1-sim.txt" 2>/dev/null || true
    printf 'SPACE\n'
    cat "$LOG_DIR/$1-space.txt" 2>/dev/null || true
  } | sha256sum | awk '{print $1}'
}

# The codename the host must still report when a phase starts: the hop's PREDECESSOR (usrmerge runs on bookworm).
phase_pred() {
  case "$1" in
    bullseye | bookworm) printf bullseye ;;
    usrmerge | trixie) printf bookworm ;;
    *) return 1 ;;
  esac
}
os_codename() { # VERSION_CODENAME of $F_OS_RELEASE, empty when unreadable
  # shellcheck disable=SC1090
  ( . "$F_OS_RELEASE" 2>/dev/null && printf '%s' "${VERSION_CODENAME:-}" ) || true
}
# prepare/run refuse unless the host is still on the predecessor release and the phase has not already completed (needs state_load first)
# latest *-done record name (usrmerge-done counts; -skipped and scaffold records never do), rc 1 when none
latest_done_rec() {
  local i
  for ((i = ${#STATE_REC[@]} - 1; i >= 0; i--)); do
    case "${STATE_REC[$i]}" in
      bullseye-done | bookworm-done | trixie-done | usrmerge-done) printf '%s' "${STATE_REC[$i]}"; return 0 ;;
    esac
  done
  return 1
}
# RETRY=1 after a successful precheck means: a retry on a partially upgraded host (bookworm|trixie only, VERSION_CODENAME already the target)
RETRY=0
phase_precheck() { # <phase> <prepare|run>
  local phase="$1" what="$2" want have bak latest="" ok=0
  RETRY=0
  want="$(phase_pred "$phase")"; have="$(os_codename)"
  if [ "$have" != "$want" ]; then
    # a failed unit that got past base-files leaves the host reporting the TARGET release: bookworm|trixie accept that as a retry, with every condition proven
    if { [ "$phase" = bookworm ] || [ "$phase" = trixie ]; } && [ "$have" = "$phase" ]; then
      bak="$STATE_DIR/apt-backup-pre-$phase"
      if [ ! -d "$bak" ] || [ -z "$(ls -A "$bak" 2>/dev/null)" ]; then
        err "refusing: $what $phase retry needs the one-time sources backup $bak (missing or empty; found VERSION_CODENAME='$have' but $what $phase needs VERSION_CODENAME=$want without it)"; return 1
      fi
      if has_record "$phase-done"; then err "refusing: $phase-done is already recorded in $STATE_FILE (the phase already ran)"; return 1; fi
      latest="$(latest_done_rec)" || latest=""
      # hop order intact: the latest *-done record is the predecessor's (trixie follows bookworm-done or the usrmerge-done that came after it)
      case "$phase:$latest" in
        bookworm:bullseye-done | trixie:bookworm-done | trixie:usrmerge-done) ok=1 ;;
      esac
      if [ "$ok" -ne 1 ]; then err "refusing: $what $phase retry needs the latest *-done record to be the hop's predecessor (found '${latest:-none}'): hop order is not intact"; return 1; fi
      RETRY=1
      log "retry: $what $phase on a partially upgraded host (VERSION_CODENAME already $phase; backup $bak present)"
      return 0
    fi
    err "refusing: $what $phase needs VERSION_CODENAME=$want in $F_OS_RELEASE (found '${have:-none}')"; return 1
  fi
  if has_record "$phase-done"; then err "refusing: $phase-done is already recorded in $STATE_FILE (the phase already ran)"; return 1; fi
  return 0
}

# prepare puts the apt sources back on ANY non-zero exit (and on TERM/INT/HUP); only a success leaves the new sources live
PREP_SNAP=""; PREP_OK=0
prepare_exit_trap() {
  if [ -n "$PREP_SNAP" ]; then
    if [ "$PREP_OK" -ne 1 ]; then
      if restore_sources_from "$PREP_SNAP"; then log "prepare did not finish: apt sources restored from $PREP_SNAP"
      else log "ERROR prepare did not finish AND restoring the apt sources from $PREP_SNAP failed: run restore-sources by hand"; fi
      rm -f "$STATE_DIR/sources.list.pre-trixie"
    fi
    rm -rf "$PREP_SNAP"
    PREP_SNAP=""
  fi
}

cmd_prepare() {
  local phase="${1:-}" sim out rc=0 e pred space space_rc
  [ "$#" -eq 1 ] && valid_phase_or_usrmerge "$phase" || { err "usage: prepare <bullseye|bookworm|trixie|usrmerge>"; return 2; }
  need_root prepare || return 1
  mkdir -p "$LOG_DIR" "$STATE_DIR"
  state_load
  case "$STATE_STATUS" in unreadable | malformed) err "refusing: state file $STATE_FILE is $STATE_STATUS"; return 1 ;; esac
  phase_precheck "$phase" prepare || return 1
  osup_refuse_if_active prepare || return 1
  sim="$LOG_DIR/$phase-sim.txt"
  rm -f "$STATE_DIR/prepare-$phase"
  export_noninteractive
  case "$phase" in
    bookworm | trixie)
      pred="$(phase_pred "$phase")"
      PREP_SNAP="$STATE_DIR/apt-snap-$phase.$$"
      if ! snapshot_sources "$PREP_SNAP"; then PREP_SNAP=""; err "prepare $phase: could not snapshot the apt sources"; return 1; fi
      trap prepare_exit_trap EXIT
      trap 'exit 143' TERM INT HUP
      # retry: the live sources may already be (partly) the target's, so start from the one-time backup (the predecessor's files)
      # exactly like a first-time prepare; PREP_SNAP (taken above from the live files) is what a red run restores
      if [ "$RETRY" -eq 1 ] && ! restore_sources_from "$STATE_DIR/apt-backup-pre-$phase"; then err "prepare $phase: retry could not restore the sources from the backup"; return 1; fi
      if ! rewrite_sources "$phase" "$pred"; then for e in "${SRC_BAD[@]}"; do err "prepare $phase: $e"; done; return 1; fi
      log "sources written for $phase" ;;
    *) log "prepare $phase: no sources written" ;;
  esac
  if ! out="$(ext apt-update "$T_APT_UPDATE" apt-get update 2>&1)"; then
    err "prepare $phase: apt-get update failed: $(tail -5 <<<"$out" | tr '\n' ' ')"
    log "apt-get update failed: $out"
    return 1
  fi
  if grep -Eq '^(E|Err):' <<<"$out"; then
    err "prepare $phase: apt-get update reported errors: $(grep -E '^(E|Err):' <<<"$out" | head -3 | tr '\n' ' ')"
    return 1
  fi
  phase_apt_args "$phase"
  space="$LOG_DIR/$phase-space.txt"
  rm -f "$space"
  if ! ext apt-sim "$T_MED" apt-get -s "${APT_NI[@]}" "${PHASE_APT[@]}" >"$sim" 2>&1; then
    err "prepare $phase: the simulation failed: $(tail -5 "$sim" | tr '\n' ' ')"
    return 1
  fi
  # apt 2.2's `-s` never prints the disk figures: a second, declined (--assume-no) call prints them
  space_rc=0
  ext apt-space "$T_MED" env LC_ALL=C DEBIAN_FRONTEND=noninteractive apt-get --assume-no "${PHASE_APT[@]}" >"$space" 2>&1 || space_rc=$?
  log "apt-get --assume-no ${PHASE_APT[*]} rc=$space_rc (saved to $space)"
  space_shape_ok "$space" "$space_rc" "prepare $phase" || { err "prepare $phase: RED, no stamp written (see $space)"; return 1; }
  sim_check "$sim" 1 "prepare $phase" "$space" || rc=1
  if [ "$rc" -ne 0 ]; then err "prepare $phase: RED, no stamp written (see $sim)"; return 1; fi
  printf '%s %s\n' "$(now)" "$(src_hash "$phase")" >"$STATE_DIR/prepare-$phase"
  chmod 0644 "$STATE_DIR/prepare-$phase"
  PREP_OK=1
  pass "prepare $phase: simulation clean, stamp written (valid ${MAX_STAMP_AGE}s)"
}

cmd_restore_sources() {
  local phase="${1:-}" bak
  [ "$#" -eq 1 ] && { [ "$phase" = bookworm ] || [ "$phase" = trixie ]; } || { err "usage: restore-sources <bookworm|trixie>"; return 2; }
  need_root restore-sources || return 1
  osup_refuse_if_active restore-sources || return 1
  bak="$STATE_DIR/apt-backup-pre-$phase"
  [ -d "$bak" ] || { err "no apt sources backup for $phase at $bak (prepare $phase never rewrote them)"; return 1; }
  if ! restore_sources_from "$bak"; then err "restoring the apt sources from $bak failed"; return 1; fi
  rm -f "$STATE_DIR/prepare-$phase" "$STATE_DIR/sources.list.pre-trixie"
  log "apt sources restored from $bak; the prepare-$phase stamp is gone"
  pass "apt sources restored from $bak (run apt-get update before any apt use; the $phase stamp was removed)"
}

stamp_check() { # <phase> -> 0 when fresh and matching
  local phase="$1" f="$STATE_DIR/prepare-$1" epoch hash
  if [ ! -r "$f" ]; then err "no prepare stamp for $phase: run 'prepare $phase' first"; return 1; fi
  read -r epoch hash <"$f" || true
  if ! [[ "$epoch" =~ ^[0-9]+$ ]] || ! epoch_age_ok "$epoch" "$MAX_STAMP_AGE"; then err "stale stamp: re-run 'prepare $phase' (older than ${MAX_STAMP_AGE}s)"; return 1; fi
  if [ "$hash" != "$(src_hash "$phase")" ]; then err "stamp no longer matches the sources or simulation on disk: re-run 'prepare $phase'"; return 1; fi
}

# ---- detached units -----------------------------------------------------------------------------------------------------------
osup_active_names() { # names of the active osup-* phase/ad-hoc units (the dead-man timer's own units are not upgrade units)
  local out n u found=()
  # fail closed: a failed listing counts as busy (the caller sees the marker name), never as "nothing is running"
  if ! out="$(ext list-units "$T_SHORT" systemctl list-units 'osup-*.service' --all --no-legend --plain 2>/dev/null)"; then
    printf '(unit-listing-failed) '
    return 0
  fi
  while read -r n _ u _; do
    n="${n#●}"
    case "$n" in osup-deadman*) continue ;; osup-*) ;; *) continue ;; esac
    case "$u" in active | activating | deactivating | reloading) found+=("$n") ;; esac
  done <<<"$out"
  for n in osup-bullseye.service osup-bookworm.service osup-trixie.service osup-usrmerge.service; do
    if unit_active "$n" && ! in_list "$n" "${found[@]}"; then found+=("$n"); fi
  done
  [ "${#found[@]}" -eq 0 ] || printf '%s ' "${found[@]}"
}
osup_unit_active() { [ -n "$(osup_active_names)" ]; }
osup_refuse_if_active() { # <what>
  local names
  names="$(osup_active_names)"
  if [ -n "$names" ]; then err "refusing $1: osup unit(s) active: $names(wait for them: status)"; return 1; fi
}

# Shared busy check for the actions that touch ssh/network config or rebuild the rescue sshd (netbackup, rescue build): refuses while an
# osup-* unit is active or any dpkg/apt activity is seen. Every unknown (failed listing, no fuser, missing lock file, failing pgrep or
# dpkg --audit) counts as busy. The same detectors live in osup-deadman.sh (two separately installed scripts, so duplicated on purpose).
PKG_PROCS='dpkg|apt|apt-get|aptitude|aptd|unattended-upgr|packagekitd|dpkg-reconfigur|dpkg-preconfigu|apt.systemd.dai|ucf'
DPKG_DIR="${OSUP_DPKG_DIR:-/var/lib/dpkg}"
# Filters `pgrep -a` lines and drops unattended-upgrades.service's `unattended-upgrade-shutdown --wait-for-signal` waiter (same
# truncated name `unattended-upgr`, runs for the whole uptime once `finish` unmasks it, installs nothing itself); every other line
# is kept, including one without a command line (fail closed). Same function as in osup-deadman.sh.
drop_uu_waiter() {
  local pid prog arg1
  while read -r pid prog arg1 _; do
    [ -n "$pid" ] || continue
    if [ "${prog##*/}" = unattended-upgrade-shutdown ] || [ "${arg1##*/}" = unattended-upgrade-shutdown ]; then continue; fi
    printf '%s\n' "$pid ${prog##*/}${arg1:+ ${arg1##*/}}"
  done
}
busy_reason() { # prints the reasons and returns 0 when busy or unknown; returns 1 when idle
  local why=() names out rc f lock_files=0
  names="$(osup_active_names)"
  [ -z "$names" ] || why+=("osup unit(s) active: $names")
  rc=0
  out="$(ext pgrep "$T_SHORT" pgrep -x -a "$PKG_PROCS" 2>/dev/null)" || rc=$?
  if [ "$rc" -eq 0 ]; then out="$(drop_uu_waiter <<<"$out")"; [ -n "$out" ] || rc=1; fi
  case "$rc" in
    0) why+=("a dpkg/apt process is running: $(tr '\n' ' ' <<<"$out")") ;;
    1) ;;
    *) why+=("could not determine whether dpkg/apt is running (pgrep rc $rc)") ;;
  esac
  if ! have fuser; then why+=("fuser is not installed: cannot tell whether the dpkg lock is held")
  else
    for f in "$DPKG_DIR/lock-frontend" "$DPKG_DIR/lock"; do
      [ -e "$f" ] || continue
      lock_files=1
      rc=0
      ext fuser "$T_SHORT" fuser "$f" >/dev/null 2>&1 || rc=$?
      case "$rc" in 0) why+=("$f is held open by a process") ;; 1) ;; *) why+=("fuser $f failed (rc $rc)") ;; esac
    done
    [ "$lock_files" -eq 1 ] || why+=("no dpkg lock file under $DPKG_DIR")
  fi
  rc=0
  out="$(ext dpkg-audit "$T_SHORT" dpkg --audit 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then why+=("dpkg --audit failed (rc $rc)")
  elif [ -n "${out//[[:space:]]/}" ]; then why+=("dpkg --audit is not clean: $(head -3 <<<"$out" | tr '\n' ' ')"); fi
  [ "${#why[@]}" -gt 0 ] || return 1
  printf '%s' "$(join_by '; ' "${why[@]}")"
}
refuse_if_busy() { # <what>: refuse (rc 1) while busy_reason says busy or unknown
  local why
  if why="$(busy_reason)"; then err "refusing $1: $why"; return 1; fi
}

# policy-rc.d: exit 101 makes every maintainer script's invoke-rc.d a no-op, so no package scriptlet starts, stops or restarts a
# service while a unit runs. Only a file carrying our "# osup" marker is ever replaced or removed.
policy_install() {
  if [ -e "$F_POLICY_RC" ]; then
    if grep -q '^# osup' "$F_POLICY_RC" 2>/dev/null; then log "policy-rc.d (osup) already present: kept"; return 0; fi
    log "ERROR a foreign $F_POLICY_RC exists: refusing to replace it (the unit would not be protected)"
    return 1
  fi
  mkdir -p "$(dirname "$F_POLICY_RC")" || return 1
  printf '#!/bin/sh\n# osup: installed by host-os-upgrade.sh for the length of one upgrade unit; removed when it ends\nexit 101\n' >"$F_POLICY_RC" || return 1
  chmod 0755 "$F_POLICY_RC" || return 1
  log "installed $F_POLICY_RC (exit 101): maintainer scripts cannot start, stop or restart services"
}
policy_remove() {
  if [ -e "$F_POLICY_RC" ] && grep -q '^# osup' "$F_POLICY_RC" 2>/dev/null; then
    if rm -f "$F_POLICY_RC"; then log "removed $F_POLICY_RC"; else log "ERROR could not remove $F_POLICY_RC: remove it by hand"; fi
  fi
}
policy_clear_stale() { # called at run/unit start, after the "no unit is active" refusal
  if [ -e "$F_POLICY_RC" ] && grep -q '^# osup' "$F_POLICY_RC" 2>/dev/null; then
    if rm -f "$F_POLICY_RC"; then log "removed a STALE osup policy-rc.d ($F_POLICY_RC): no osup-* unit was active"
    else err "could not remove the stale osup policy-rc.d $F_POLICY_RC"; return 1; fi
  fi
  return 0
}
preseed_debconf() { # no libc6 restart question can block or restart anything
  local sel
  sel=$'libc6 glibc/restart-services string\nlibc6:arm64 libraries/restart-without-asking boolean false\nlibc6 libraries/restart-without-asking boolean false'
  if ! ext debconf "$T_SHORT" debconf-set-selections <<<"$sel"; then log "ERROR debconf-set-selections failed"; return 1; fi
  log "debconf preseeded: glibc/restart-services empty, libraries/restart-without-asking false"
}

launch_unit() { # <unit name> <kind> <label/phase> [extra args...]
  local unit="$1"; shift
  local log_file="$LOG_DIR/$unit.log" rc=0 t0
  mkdir -p "$LOG_DIR" "$RUN_DIR"
  ext reset-failed "$T_SHORT" systemctl reset-failed "$unit.service" >/dev/null 2>&1 || true
  t0="$(date +%s)"
  log "launching detached unit $unit (log $log_file)"
  ext systemd-run "$T_SHORT" systemd-run --unit="$unit" "--description=host-os-upgrade $unit" \
    --setenv=DEBIAN_FRONTEND=noninteractive --setenv=APT_LISTCHANGES_FRONTEND=none --setenv=LC_ALL=C --setenv=NEEDRESTART_SUSPEND=1 \
    --property=OOMScoreAdjust=-900 \
    "--property=StandardOutput=append:$log_file" "--property=StandardError=append:$log_file" \
    -- "$INSTALLED" _unit "$unit" "$@" || rc=$?
  log "systemd-run $unit rc=$rc duration=$(( $(date +%s) - t0 ))s"
  if [ "$rc" -ne 0 ]; then err "systemd-run failed to start $unit (rc $rc)"; return 1; fi
  pass "started detached unit $unit; log $log_file; poll with: status"
}

cmd_run() {
  local phase="${1:-}" gp latest_boot
  [ "$#" -eq 1 ] && valid_phase_or_usrmerge "$phase" || { err "usage: run <bullseye|bookworm|trixie|usrmerge>"; return 2; }
  need_root run || return 1
  need_installed run || return 1
  gp="$phase"; [ "$phase" = usrmerge ] && gp=bookworm
  osup_refuse_if_active run || return 1
  policy_clear_stale || return 1
  state_load
  if [ "$STATE_STATUS" != ok ]; then err "refusing: state file $STATE_FILE is $STATE_STATUS"; return 1; fi
  phase_precheck "$phase" run || return 1
  case "$phase" in
    bookworm) has_record bullseye-done || { err "refusing: run bookworm requires bullseye-done in $STATE_FILE"; return 1; } ;;
    usrmerge) has_record bookworm-done || { err "refusing: run usrmerge requires bookworm-done in $STATE_FILE"; return 1; } ;;
    trixie)
      has_record bookworm-done || { err "refusing: run trixie requires bookworm-done in $STATE_FILE"; return 1; }
      if ! has_record usrmerge-done && ! has_record usrmerge-skipped; then err "refusing: run trixie requires usrmerge-done or usrmerge-skipped"; return 1; fi
      usr_merged || { err "refusing: /bin, /lib and /sbin must be symlinks before trixie"; return 1; } ;;
  esac
  gate_local "$gp" || { err "gate red: cure the named checks (stale marker: redo the B check block and the root gate block); run refused"; return 1; }
  if [ "$phase" = usrmerge ] && usr_merged; then
    log "usrmerge skipped: /bin, /lib, /sbin are already symlinks ($(ls -ld "$ROOT_DIR/bin" "$ROOT_DIR/lib" "$ROOT_DIR/sbin" 2>/dev/null | awk '{print $9 $10 $11}' | tr '\n' ' '))"
    append_record usrmerge-skipped
    pass "usrmerge not needed (already merged): wrote usrmerge-skipped"
    return 0
  fi
  if [ "$phase" != bullseye ]; then
    if ! latest_boot="$(latest_done_boot)"; then err "refusing: no *-done record to compare the boot id against"; return 1; fi
    if [ "$latest_boot" = "$(boot_id)" ]; then err "refusing: no reboot since the latest *-done record (boot id unchanged)"; return 1; fi
  fi
  stamp_check "$phase" || return 1
  launch_unit "osup-$phase" phase "$phase" || return 1
  rm -f "$STATE_DIR/prepare-$phase"
  log "stamp prepare-$phase consumed"
}

adhoc_repair_form() { # <apt args...> -> 0 for exactly -f install
  [ "$(join_by ' ' "$@")" = "-f install" ]
}

# The ONLY apt-get argument shapes an ad-hoc unit accepts (allowlist; everything else is refused):
#   install [--reinstall|--only-upgrade] <pkg>[=<ver>]...      -f install      purge <pkg>...
# a trailing "-" on a name is apt's REMOVE syntax ("install foo-"), so a name and a version never end in "-"
APT_PKG_RE='^[a-z0-9]([a-z0-9.+-]*[a-z0-9.+])?(:[a-z0-9-]*[a-z0-9])?(=[A-Za-z0-9]([A-Za-z0-9.+~:-]*[A-Za-z0-9.+~])?)?$'
# purge takes bare names only: no version, no trailing "+" (apt's INSTALL syntax inside a remove)
APT_PURGE_RE='^[a-z0-9]([a-z0-9.+-]*[a-z0-9.])?(:[a-z0-9-]*[a-z0-9])?$'
purge_protected() { # <pkg> -> 0 when a reviewed purge list may never name it (Step 11 exclusions + REMV_DENY)
  case "${1%%:*}" in
    raspberrypi-kernel* | raspberrypi-bootloader* | libraspberrypi* | rpi-eeprom* | linux-image* | dhcpcd* \
      | nginx* | libnginx-mod-* | initramfs-tools* | firmware-* | openssh-* | tailscale* | docker-* | containerd* \
      | postgresql-* | cloudflared*) return 0 ;;
  esac
  in_list "${1%%:*}" "${REMV_DENY[@]}"
}
apt_args_allowed() { # <apt args...>
  local a
  adhoc_repair_form "$@" && return 0
  if [ "$#" -ge 2 ] && [ "$1" = purge ]; then
    shift
    for a in "$@"; do
      [[ "$a" =~ $APT_PURGE_RE ]] || return 1
      case "$a" in install | reinstall | remove | purge | autoremove | upgrade | full-upgrade | dist-upgrade) return 1 ;; esac
      if purge_protected "$a"; then err "refusing purge of protected package $a"; return 1; fi
    done
    return 0
  fi
  [ "$#" -ge 2 ] && [ "$1" = install ] || return 1
  shift
  if [ "$1" = --reinstall ] || [ "$1" = --only-upgrade ]; then shift; fi
  [ "$#" -ge 1 ] || return 1
  for a in "$@"; do
    [[ "$a" =~ $APT_PKG_RE ]] || return 1
    case "$a" in *.deb | *.deb=*) return 1 ;; esac
  done
}

cmd_unit() {
  local name="" phase="" repair=0 dpkgcfg=0 apt_args=() tmp sim held_ok=()
  [ "$#" -ge 1 ] || { err "usage: unit <name> --phase P [--repair|--unhold PKG] -- <apt-get args> | --dpkg-configure"; return 2; }
  name="$1"; shift
  [[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || { err "bad unit name: $name"; return 2; }
  if valid_phase_or_usrmerge "$name" || [[ "$name" == deadman* ]]; then err "unit name $name is reserved"; return 2; fi
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --phase) [ "$#" -ge 2 ] || { err "missing value for --phase"; return 2; }; phase="$2"; shift 2 ;;
      --repair) repair=1; shift ;;
      --unhold) [ "$#" -ge 2 ] || { err "missing value for --unhold"; return 2; }; UNHOLD="$2"; shift 2
                [[ "$UNHOLD" =~ ^[a-z0-9][a-z0-9.+-]*$ ]] || { err "bad package name for --unhold: $UNHOLD"; return 2; } ;;
      --dpkg-configure) dpkgcfg=1; shift ;;
      --) shift; apt_args=("$@"); break ;;
      *) err "unknown argument: $1"; return 2 ;;
    esac
  done
  valid_phase "$phase" || { err "unit needs --phase bullseye|bookworm|trixie"; return 2; }
  if [ "$dpkgcfg" -eq 1 ] && [ "${#apt_args[@]}" -gt 0 ]; then err "--dpkg-configure takes no apt arguments"; return 2; fi
  if [ "$dpkgcfg" -eq 0 ] && [ "${#apt_args[@]}" -eq 0 ]; then err "give apt-get arguments after -- or --dpkg-configure"; return 2; fi
  if [ "$repair" -eq 1 ] && [ -n "$UNHOLD" ]; then err "--repair and --unhold cannot be combined"; return 2; fi
  need_root unit || return 1
  need_installed unit || return 1
  osup_refuse_if_active unit || return 1
  policy_clear_stale || return 1
  if [ "$dpkgcfg" -eq 0 ]; then
    refuse_confnew "${apt_args[@]}" || return 1
    if ! apt_args_allowed "${apt_args[@]}"; then
      err "refusing apt arguments '${apt_args[*]}': a unit accepts only 'install [--reinstall|--only-upgrade] <pkg>[=<ver>]...', 'purge <pkg>...' or '-f install' (or --dpkg-configure)"
      return 1
    fi
  fi
  if [ -n "$UNHOLD" ]; then
    in_list "$UNHOLD" "${DOCKER_FAMILY[@]}" || { err "refusing --unhold $UNHOLD: only the docker family may be unheld (${DOCKER_FAMILY[*]})"; return 1; }
    if [ "$dpkgcfg" -eq 1 ] || [ "${#apt_args[@]}" -ne 2 ] || [ "${apt_args[0]}" != install ] || [[ "${apt_args[1]}" != "$UNHOLD="* ]]; then
      err "refusing --unhold $UNHOLD: the apt arguments must be exactly 'install $UNHOLD=<version>'"; return 1
    fi
  fi
  if [ "$repair" -eq 1 ]; then
    if [ "$dpkgcfg" -eq 0 ] && ! adhoc_repair_form "${apt_args[@]}"; then err "--repair is allowed only for 'apt-get -f install' and --dpkg-configure"; return 1; fi
    IGNORE=" dpkg-audit dpkg-half failed-osup deadman deadman-guards "
  fi
  gate_local "$phase" || { err "unit refused: gate red for phase $phase"; return 1; }
  if [ "$dpkgcfg" -eq 0 ]; then
    export_noninteractive
    sim="$(mktemp)"
    # the unit unholds $UNHOLD only inside its body, so this pre-launch simulation still sees it held; -s changes nothing,
    # and sim_check accepts the held-change list only when it is exactly $UNHOLD
    if [ -n "$UNHOLD" ]; then held_ok=(--allow-change-held-packages); fi
    if ! ext apt-sim "$T_MED" apt-get -s "${APT_NI[@]}" "${held_ok[@]}" "${apt_args[@]}" >"$sim" 2>&1; then
      err "unit $name: the simulation failed: $(tail -5 "$sim" | tr '\n' ' ')"; rm -f "$sim"; return 1
    fi
    tmp=0; sim_check "$sim" 0 "unit $name" || tmp=1
    rm -f "$sim"
    [ "$tmp" -eq 0 ] || { err "unit $name refused by the simulation checks"; return 1; }
  fi
  if [ "$dpkgcfg" -eq 1 ]; then launch_unit "osup-$name" dpkg "$phase"
  elif [ -n "$UNHOLD" ]; then launch_unit "osup-$name" adhoc "$phase" --unhold "$UNHOLD" -- "${apt_args[@]}"
  else launch_unit "osup-$name" adhoc "$phase" -- "${apt_args[@]}"; fi
}

# The body that runs INSIDE the detached systemd unit (internal): _unit <unit> phase <P> | adhoc <P> [--unhold PKG] -- args | dpkg <P>
cmd__unit() {
  local unit="$1" kind="$2" phase="$3" rc=0 args=()
  shift 3
  U_UNHOLD=""; U_REHELD=0; U_LOOPPID=""
  if [ "${1:-}" = --unhold ]; then U_UNHOLD="$2"; shift 2; fi
  if [ "${1:-}" = -- ]; then shift; args=("$@"); fi
  local unhold="$U_UNHOLD"
  UNHOLD="$unhold"
  export_noninteractive
  mkdir -p "$RUN_DIR"
  touch "$OK_MARKER"
  # The marker loop touches /run/osup/ok and warns hourly (after STILL_AFTER) that the unit is still running.
  # fds closed so a lingering sleep never holds the unit's log/pipe open after the loop is killed.
  (
    t0="$(date +%s)"; next="$STILL_AFTER"
    while :; do
      sleep "$OK_INTERVAL"
      touch "$OK_MARKER"
      el=$(( $(date +%s) - t0 ))
      if [ "$el" -ge "$next" ]; then
        log "WARNING unit $unit still running after $(( el / 3600 ))h (${el}s)" 2>>"$LOG_DIR/$unit.log"
        next=$(( next + STILL_EVERY ))
      fi
    done
  ) </dev/null >/dev/null 2>&1 &
  U_LOOPPID=$!
  # any exit (also a kill of the unit) re-holds, removes our policy-rc.d and stops the marker loop
  trap 'unit_cleanup' EXIT
  trap 'unit_cleanup; exit 143' TERM INT HUP
  phase_start "$unit"
  log "unit $unit kind=$kind phase=$phase env: DEBIAN_FRONTEND=$DEBIAN_FRONTEND APT_LISTCHANGES_FRONTEND=$APT_LISTCHANGES_FRONTEND NEEDRESTART_SUSPEND=$NEEDRESTART_SUSPEND"
  # before ANY apt/dpkg call: no maintainer script may start, stop or restart a service, and no libc6 restart question appears
  policy_install || rc=1
  if [ "$rc" -eq 0 ]; then preseed_debconf || rc=1; fi
  if [ "$rc" -eq 0 ]; then
    case "$kind" in
      phase)
        if ! phase_apt_args "$phase"; then log "ERROR unknown phase '$phase': apt NOT run"; rc=1; fi
        if [ "$rc" -eq 0 ]; then unit_resim 0 "unit $unit re-simulation" "${PHASE_APT[@]}" || rc=1; fi
        if [ "$rc" -eq 0 ]; then run_step "apt-get ${PHASE_APT[*]}" apt-get "${APT_NI[@]}" "${PHASE_APT[@]}" || rc=$?; fi ;;
      adhoc)
        if [ -n "$unhold" ]; then ext unhold "$T_SHORT" apt-mark unhold "$unhold" || { log "apt-mark unhold $unhold failed"; rc=1; }; fi
        if [ "$rc" -eq 0 ]; then unit_resim 0 "unit $unit re-simulation" "${args[@]}" || rc=1; fi
        if [ "$rc" -eq 0 ]; then run_step "apt-get ${args[*]}" apt-get "${APT_NI[@]}" "${args[@]}" || rc=$?; fi
        unit_cleanup ;;
      dpkg) run_step "dpkg --configure -a" dpkg --configure -a || rc=$? ;;
      *) log "unknown unit kind $kind"; rc=2 ;;
    esac
  fi
  if [ "$rc" -ne 0 ]; then log "ERROR unit $unit step failed rc=$rc (apt/dpkg error text is above in $LOG_DIR/$unit.log)"; fi
  unit_cleanup
  if [ "$rc" -eq 0 ] && [ "$kind" = phase ]; then append_record "$phase-done"; fi
  phase_end "$rc"
  return "$rc"
}
U_UNHOLD=""; U_REHELD=0; U_LOOPPID=""
unit_cleanup() { # re-hold (also when the install failed), remove our policy-rc.d, stop the /run/osup/ok loop; idempotent
  if [ -n "$U_UNHOLD" ] && [ "$U_REHELD" -eq 0 ]; then
    U_REHELD=1
    ext rehold "$T_SHORT" apt-mark hold "$U_UNHOLD" || log "RE-HOLD FAILED for $U_UNHOLD: hold it by hand"
    log "re-held $U_UNHOLD"
  fi
  policy_remove
  if [ -n "$U_LOOPPID" ]; then kill "$U_LOOPPID" 2>/dev/null || true; U_LOOPPID=""; fi
}

# Re-run the simulation INSIDE the unit, right before the real apt call: the world can change between launch and start.
unit_resim() { # <disk 0|1> <label> <apt args...>
  local disk="$1" label="$2" sim rc=0
  shift 2
  sim="$(mktemp)"
  if ! ext apt-sim "$T_MED" apt-get -s "${APT_NI[@]}" "$@" >"$sim" 2>&1; then
    log "ERROR $label: the simulation failed, apt NOT run: $(tail -5 "$sim" | tr '\n' ' ')"
    rm -f "$sim"; return 1
  fi
  sim_check "$sim" "$disk" "$label" || rc=1
  rm -f "$sim"
  if [ "$rc" -ne 0 ]; then log "ERROR $label: refused by the simulation checks, apt NOT run"; return 1; fi
  log "$label: clean"
}

# The real apt/dpkg call has NO timeout (a legitimate upgrade can run for hours; killing it would leave dpkg half-configured).
run_step() { # <label> <cmd...>
  local label="$1" t0 rc=0
  shift
  t0="$(date +%s)"
  log "step=$label start"
  "$@" || rc=$?
  log "step=$label end rc=$rc duration=$(( $(date +%s) - t0 ))s"
  return "$rc"
}

# ---- status / finish --------------------------------------------------------------------------------------------------------
cmd_status() {
  local u line age mt latest lb st
  section "host-os-upgrade status"
  section "osup units"
  for u in osup-bullseye osup-bookworm osup-trixie osup-usrmerge; do
    st="$(ext is-active "$T_SHORT" systemctl is-active "$u.service" 2>/dev/null || true)"
    printf '  %-16s %s\n' "$u" "${st:-unknown}"
  done
  ext list-units "$T_SHORT" systemctl list-units 'osup-*' --all --no-legend --plain 2>/dev/null | sed 's/^/  /' || true
  section "latest unit log (tail)"
  line="$(ls -t "$LOG_DIR"/osup-*.log 2>/dev/null | head -1 || true)"
  if [ -n "$line" ]; then
    mt="$(stat -c %Y "$line" 2>/dev/null || echo 0)"
    info "$line (last written $(( $(now) - mt ))s ago)"
    tail -15 "$line" | sed 's/^/    /'
  else info "no unit log yet"; fi
  if [ -e "$F_POLICY_RC" ] && grep -q '^# osup' "$F_POLICY_RC" 2>/dev/null; then
    if osup_unit_active; then info "osup policy-rc.d present (a unit is running)"
    else warn "STALE osup policy-rc.d at $F_POLICY_RC and no osup-* unit is active: run/unit removes it, or rm it by hand (services will not start while it exists)"; fi
  fi
  section "dpkg --audit"
  ext dpkg-audit "$T_MED" dpkg --audit 2>&1 | sed 's/^/  /' || true
  section "state records ($STATE_FILE)"
  state_load
  info "state file: $STATE_STATUS"
  local i
  for ((i = 0; i < ${#STATE_REC[@]}; i++)); do printf '  %s epoch=%s boot=%s\n' "${STATE_REC[$i]}" "${STATE_EPOCH[$i]}" "${STATE_BOOT[$i]}"; done
  section "/run/osup/ok marker"
  if [ -e "$OK_MARKER" ]; then
    mt="$(stat -c %Y "$OK_MARKER" 2>/dev/null || echo 0)"; age=$(( $(now) - mt ))
    if unit_active osup-bullseye.service || unit_active osup-bookworm.service || unit_active osup-trixie.service || unit_active osup-usrmerge.service; then info "marker age ${age}s with a unit active"
    else warn "STALE marker: $OK_MARKER is ${age}s old and no osup phase unit is active (informational; the gate never reads it)"; fi
  else info "no marker"; fi
  section "dead-man helper"
  if [ -e "$RUN_DIR/deadman.stopped" ]; then
    warn "the dead-man helper is STOPPED after a failed restore ($RUN_DIR/deadman.stopped: $(head -1 "$RUN_DIR/deadman.stopped" 2>/dev/null || echo unreadable)): inspect /var/log/osup/deadman.log, remove that file, then re-arm (osup-deadman.sh arm live); the gate is red until then"
  else info "dead-man helper not stopped"; fi
  if unit_active "$DEADMAN_DRY_TIMER" && unit_active "$DEADMAN_LIVE_TIMER"; then
    warn "both $DEADMAN_DRY_TIMER and $DEADMAN_LIVE_TIMER are active: disarm the dry one (osup-deadman.sh disarm dry)"
  fi
  if unit_active "$DEADMAN_LIVE_TIMER"; then
    if reason="$(deadman_guard_problem)"; then warn "dead-man inert: $reason (the gate is red until this clears)"; else info "dead-man guards fresh and not stuck busy"; fi
  fi
  if [ ! -d "$PRIVSEP_DIR" ]; then warn "$PRIVSEP_DIR is missing: sshd cannot start or accept logins (the live dead-man recreates it each minute; rescue build installs a tmpfiles.d entry)"; fi
  if [ "$STATE_STATUS" = ok ]; then
    if lb="$(latest_done_boot)" && [ "$lb" != "$(boot_id)" ]; then
      latest="$(latest_scaffold)"
      if ! unit_active "$DEADMAN_LIVE_TIMER"; then
        warn "the host rebooted since the latest *-done record and $DEADMAN_LIVE_TIMER is not active: do the DEAD-MAN RE-ARM now (reinstall osup-deadman.sh, dry-run tick, then the live timer); the gate is red until then (scaffold: $latest)"
      fi
    fi
  fi
  return 0
}

cmd_finish() {
  local u f
  need_root finish || return 1
  for u in unattended-upgrades.service packagekit.service; do
    ext unmask "$T_SHORT" systemctl unmask "$u" >/dev/null 2>&1 && pass "unmasked $u" || warn "could not unmask $u"
  done
  for u in apt-daily.timer apt-daily-upgrade.timer; do
    ext unmask "$T_SHORT" systemctl unmask "$u" >/dev/null 2>&1 || warn "could not unmask $u"
    ext enable "$T_SHORT" systemctl enable --now "$u" >/dev/null 2>&1 && pass "re-enabled $u" || warn "could not re-enable $u"
  done
  info "rpi-eeprom-update.service stays masked and the hold list stays (kernel/EEPROM follow-ups)"
  section ".dpkg-* leftover conffiles"
  f="$(find "${OSUP_LEFTOVER_ROOT:-/etc}" \( -name '*.dpkg-dist' -o -name '*.dpkg-old' -o -name '*.dpkg-new' -o -name '*.dpkg-bak' -o -name '*.ucf-dist' \) 2>/dev/null | sort || true)"
  if [ -n "$f" ]; then printf '%s\n' "$f" | sed 's/^/  /'; else pass "none"; fi
}

# ---- scaffold / nginx-holds ---------------------------------------------------------------------------------------------------
cmd_scaffold() {
  local what="${1:-}" exec_start rc
  [ "$#" -eq 1 ] && { [ "$what" = arm ] || [ "$what" = remove ]; } || { err "usage: scaffold arm|remove"; return 2; }
  need_root scaffold || return 1
  state_load
  if [ "$STATE_STATUS" != ok ]; then err "refusing: state file $STATE_FILE is $STATE_STATUS"; return 1; fi
  case "$what" in
    arm)
      local bad=0
      unit_active sshd-rescue.service || { err "refusing: sshd-rescue.service is not active"; bad=1; }
      rc=0; port_listening 2222 || rc=$?
      [ "$rc" -eq 0 ] || { err "refusing: :2222 is not listening"; bad=1; }
      if ! unit_active "$DEADMAN_LIVE_TIMER"; then err "refusing: the live dead-man timer $DEADMAN_LIVE_TIMER is not active (a dry-run-only timer does not count)"; bad=1
      else
        exec_start="$(ext show-exec "$T_SHORT" systemctl show -p ExecStart --value "$DEADMAN_LIVE_SERVICE" 2>/dev/null || true)"
        if [ -z "$exec_start" ] || [[ "$exec_start" == *--dry-run* ]]; then err "refusing: $DEADMAN_LIVE_SERVICE has no ExecStart or runs with --dry-run"; bad=1; fi
      fi
      if [ -e "$RUN_DIR/deadman.stopped" ]; then err "refusing: the dead-man helper is STOPPED ($RUN_DIR/deadman.stopped): inspect the log, remove that file, re-arm"; bad=1; fi
      if unit_active "$DEADMAN_DRY_TIMER"; then err "refusing: $DEADMAN_DRY_TIMER is still active (disarm dry first)"; bad=1; fi
      [ -d "$PRIVSEP_DIR" ] || { err "refusing: $PRIVSEP_DIR does not exist"; bad=1; }
      [ "$bad" -eq 0 ] || return 1
      append_record scaffold-armed
      pass "scaffold armed" ;;
    remove)
      if [ "$(latest_scaffold)" != armed ]; then err "refusing: the latest scaffold record is not scaffold-armed"; return 1; fi
      if unit_active sshd-rescue.service; then warn "sshd-rescue.service is still active: remove the scaffold units/files per Step 11"; fi
      append_record scaffold-removed
      pass "scaffold removal recorded; blocks gate-root now emits the no-install form" ;;
  esac
}

cmd_nginx_holds() {
  local out pkgs=() p held f
  [ "$#" -eq 0 ] || { err "nginx-holds takes no arguments"; return 2; }
  need_root nginx-holds || return 1
  if ! out="$(ext dpkg-query "$T_MED" dpkg-query -W -f='${db:Status-Abbrev}|${Package}\n' 2>&1)"; then err "dpkg-query failed: $out"; return 1; fi
  mapfile -t pkgs < <(printf '%s\n' "$out" | awk -F'|' '$1 ~ /^[hi]i/ && ($2 == "nginx" || $2 ~ /^nginx-/ || $2 ~ /^libnginx-mod-/) {print $2}' | sort -u)
  if [ "${#pkgs[@]}" -eq 0 ]; then err "no installed nginx family package found: nothing to hold"; return 1; fi
  ext hold "$T_SHORT" apt-mark hold "${pkgs[@]}" >/dev/null || { err "apt-mark hold failed"; return 1; }
  held="$(ext showhold "$T_SHORT" apt-mark showhold 2>&1)" || { err "apt-mark showhold failed"; return 1; }
  for p in "${pkgs[@]}"; do
    grep -qxF -- "$p" <<<"$held" || { err "$p is not held after apt-mark hold"; return 1; }
  done
  mkdir -p "$BASELINE"
  f="$BASELINE/nginx-holds.txt"
  rm -f "$f"
  printf '%s\n' "${pkgs[@]}" >"$f"
  chmod 0444 "$f"
  pass "held ${#pkgs[@]} nginx packages and recorded them in $f: ${pkgs[*]}"
}

# ---- netbackup: the network + ssh config the dead-man helper restores -----------------------------------------------------------
# Layout (mirrors /etc, which is what osup-deadman.sh restores from): $NETBACKUP_DIR/etc/<item> or etc/<item>.ABSENT, MANIFEST.sha256.
NETBACKUP_ITEMS=(dhcpcd.conf network systemd/system/dhcpcd.service.d wpa_supplicant NetworkManager ssh)

# <stage>: `sshd -t -f` on a scratch copy of the staged etc/ssh with every /etc/ssh path rewritten (host keys included). 0 ok, 1 not ok.
netbackup_validate_ssh() {
  local stage="$1" scratch cfg f rc=0 msg
  if [ ! -d "$stage/etc/ssh" ]; then err "netbackup: the staged copy has no etc/ssh (is $NET_ETC/ssh missing?): refusing to rotate it in"; return 1; fi
  if ! scratch="$(mktemp -d "${TMPDIR:-/tmp}/osup-netbackup.XXXXXX")"; then err "netbackup: cannot create a scratch dir for the sshd -t check"; return 1; fi
  if ! mkdir "$scratch/ssh" || ! cp -a "$stage/etc/ssh/." "$scratch/ssh/"; then err "netbackup: cannot copy the staged etc/ssh to a scratch dir"; rm -rf "$scratch"; return 1; fi
  cfg="$scratch/ssh/sshd_config"
  if [ ! -f "$cfg" ]; then err "netbackup: the staged etc/ssh has no sshd_config"; rm -rf "$scratch"; return 1; fi
  for f in "$cfg" "$scratch"/ssh/sshd_config.d/*.conf; do
    [ -f "$f" ] || continue
    if ! sed -i "s#/etc/ssh#$scratch/ssh#g" "$f"; then err "netbackup: rewriting the paths in $f failed"; rm -rf "$scratch"; return 1; fi
  done
  if ! grep -Eqi '^[[:space:]]*HostKey[[:space:]]' "$cfg"; then
    for f in "$scratch"/ssh/ssh_host_*_key; do
      [ -f "$f" ] || continue
      printf 'HostKey %s\n' "$f" >>"$cfg"
    done
  fi
  if [ ! -d "$PRIVSEP_DIR" ] && ! mkdir -m 0755 "$PRIVSEP_DIR"; then err "netbackup: $PRIVSEP_DIR is missing and cannot be created (sshd -t needs it)"; rm -rf "$scratch"; return 1; fi
  msg="$(ext sshd-t "$T_SHORT" "$SYSTEM_SSHD" -t -f "$cfg" 2>&1)" || rc=$?
  rm -rf "$scratch"
  if [ "$rc" -ne 0 ]; then err "netbackup: the copied ssh config fails sshd -t (rc $rc): $(head -2 <<<"$msg" | tr '\n' ' '); the existing backup is untouched"; return 1; fi
  return 0
}

cmd_netbackup() {
  local stage item src rc=0 parent n=0 absent=0 aside
  [ "$#" -eq 0 ] || { err "netbackup takes no arguments"; return 2; }
  need_root netbackup || return 1
  # a copy taken mid-upgrade (a half-written sshd_config, a conffile being replaced) would become the "known good" the dead-man restores
  refuse_if_busy netbackup || return 1
  parent="$(dirname "$NETBACKUP_DIR")"
  stage="$NETBACKUP_DIR.new.$$"
  mkdir -p "$parent" || { err "cannot create $parent"; return 1; }
  rm -rf "$stage"
  if ! ( umask 077; mkdir -p "$stage/etc" ); then err "cannot create the staging dir $stage"; return 1; fi
  if ! chmod 0700 "$stage" "$stage/etc"; then err "netbackup: chmod of the staging dir failed"; rm -rf "$stage"; return 1; fi
  for item in "${NETBACKUP_ITEMS[@]}"; do
    src="$NET_ETC/$item"
    if ! mkdir -p "$(dirname "$stage/etc/$item")"; then err "netbackup: cannot create the parent of $item in the stage"; rm -rf "$stage"; return 1; fi
    if [ -e "$src" ] || [ -L "$src" ]; then
      if ! cp -a "$src" "$stage/etc/$item"; then err "netbackup: copying $src failed"; rm -rf "$stage"; return 1; fi
      n=$((n + 1))
    else
      printf 'absent when backed up %s\n' "$(utc)" >"$stage/etc/$item.ABSENT"
      absent=$((absent + 1))
      info "$src is absent: recorded $item.ABSENT"
    fi
  done
  if ! ( cd "$stage" && find . -type f ! -name MANIFEST.sha256 -printf '%P\n' | LC_ALL=C sort | xargs -r -d '\n' sha256sum >MANIFEST.sha256 ); then
    err "netbackup: writing the sha256 manifest failed"; rm -rf "$stage"; return 1
  fi
  if [ ! -s "$stage/MANIFEST.sha256" ]; then err "netbackup: the manifest is empty"; rm -rf "$stage"; return 1; fi
  (cd "$stage" && ext manifest "$T_MED" sha256sum -c --status MANIFEST.sha256) || rc=$?
  if [ "$rc" -ne 0 ]; then err "netbackup: the staged copy does not verify against its manifest (rc $rc)"; rm -rf "$stage"; return 1; fi
  # the copied ssh config must itself pass `sshd -t` (a scratch copy with the paths rewritten): never rotate a broken one in as "good"
  if ! netbackup_validate_ssh "$stage"; then rm -rf "$stage"; return 1; fi
  # swap: the live copy moves aside, the validated stage goes in, and ONLY THEN is the old copy promoted to .prev
  aside="$NETBACKUP_DIR.old.$$"
  rm -rf "$aside"
  if [ -e "$NETBACKUP_DIR" ]; then
    if ! mv "$NETBACKUP_DIR" "$aside"; then err "netbackup: could not move the old copy aside"; rm -rf "$stage"; return 1; fi
  fi
  if ! mv "$stage" "$NETBACKUP_DIR"; then
    err "netbackup: could not rename the staged copy into place"
    if [ -e "$aside" ] && ! mv "$aside" "$NETBACKUP_DIR"; then err "netbackup: ALSO could not put the old copy back: it is at $aside"; fi
    rm -rf "$stage"; return 1
  fi
  if [ -e "$aside" ]; then
    rm -rf "$NETBACKUP_DIR.prev"
    if ! mv "$aside" "$NETBACKUP_DIR.prev"; then err "netbackup: the new copy is in place but the old one could not be kept as $NETBACKUP_DIR.prev (it is at $aside)"; return 1; fi
  fi
  # the very first copy is also kept for good as network.orig; later runs never touch it
  if [ ! -e "$NETBACKUP_DIR.orig" ]; then
    if ! cp -a "$NETBACKUP_DIR" "$NETBACKUP_DIR.orig"; then err "netbackup: could not write the never-rotated $NETBACKUP_DIR.orig"; rm -rf "$NETBACKUP_DIR.orig"; return 1; fi
    log "netbackup: first copy also kept as $NETBACKUP_DIR.orig (never rotated)"
  fi
  log "netbackup: $n items copied, $absent recorded absent, manifest $(wc -l <"$NETBACKUP_DIR/MANIFEST.sha256") files, into $NETBACKUP_DIR (previous kept as $NETBACKUP_DIR.prev)"
  pass "netbackup: $n items copied, $absent absent, manifest written ($NETBACKUP_DIR, root 0700)"
}

# ---- rescue sshd: /opt/osup-rescue bundle + sshd-rescue.service on :2222 --------------------------------------------------------------
sshd_version_of() { # <cmd...> -> "8.4p1" (sshd -V prints the banner on stderr and exits non-zero on old builds)
  local out
  out="$(ext sshd-V "$T_SHORT" "$@" -V 2>&1 || true)"
  grep -oE 'OpenSSH_[0-9]+\.[0-9]+(p[0-9]+)?' <<<"$out" | head -1 | sed 's/^OpenSSH_//'
}
version_ge_98() { # <8.4p1> -> 0 when major.minor >= 9.8
  local v="$1" major minor
  [[ "$v" =~ ^([0-9]+)\.([0-9]+) ]] || return 1
  major="${BASH_REMATCH[1]}"; minor="${BASH_REMATCH[2]}"
  [ $((major * 100 + minor)) -ge 908 ]
}
rescue_loader() { # <bundle dir> -> path of the bundled dynamic loader
  local l
  for l in "$1"/lib/ld-linux* "$1"/lib/ld-*.so*; do [ -f "$l" ] && { printf '%s' "$l"; return 0; }; done
  return 1
}
rescue_mode() { tr -d '[:space:]' <"$RESCUE_DIR/MODE" 2>/dev/null || true; }

# The rescue sshd_config. <keys dir> <mode> <ca basename> <hostkey basenames...>; principals policy lines come from R_POLICY (array).
render_rescue_config() {
  local keys="$1" mode="$2" ca="$3" k line
  shift 3
  printf '# osup rescue sshd (host-os-upgrade.sh rescue build, mode %s): a second sshd on :2222, key and CA only, not a path of record\n' "$mode"
  printf 'Port 2222\nUsePAM no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n'
  for k in "$@"; do printf 'HostKey %s/%s\n' "$keys" "$k"; done
  printf 'TrustedUserCAKeys %s/%s\n' "$keys" "$ca"
  for line in "${R_POLICY[@]}"; do printf '%s\n' "$line"; done
  printf 'AuthorizedKeysFile .ssh/authorized_keys\nPidFile /run/sshd-rescue.pid\nAllowUsers %s\n' "$RESCUE_USER"
  printf '# no Subsystem line on purpose: the rescue sshd offers no sftp\n'
}

# ldd <binary> and copy every listed library plus the dynamic loader into <stage>/lib; sets R_LOADER_SRC and R_LIBC_DIR.
R_LOADER_SRC=""; R_LIBC_DIR=""
rescue_copy_libs() { # <binary> <stage>
  local bin="$1" stage="$2" out line dep path base
  R_LOADER_SRC=""; R_LIBC_DIR=""
  if ! out="$(ext ldd "$T_SHORT" ldd "$bin" 2>&1)"; then err "ldd $bin failed: $out"; return 1; fi
  if grep -q 'not found' <<<"$out"; then err "ldd $bin reports a missing library: $(grep 'not found' <<<"$out" | head -2 | tr '\n' ' ')"; return 1; fi
  while IFS= read -r line; do
    line="${line#"${line%%[![:space:]]*}"}"
    path=""
    case "$line" in
      linux-vdso* | "") continue ;;
      *"=>"*) dep="${line#*=> }"; path="${dep%% *}" ;;
      /*) path="${line%% *}"; R_LOADER_SRC="$path" ;;
      *) continue ;;
    esac
    [ -n "$path" ] && [ "${path#/}" != "$path" ] || continue
    base="$(basename "$path")"
    [[ "$base" == libc.so.* ]] && R_LIBC_DIR="$(dirname "$path")"
    cp -L "$path" "$stage/lib/$base" || { err "cannot copy library $path"; return 1; }
  done <<<"$out"
  if [ -z "$R_LOADER_SRC" ]; then err "ldd output for $bin names no dynamic loader"; return 1; fi
  chmod 0755 "$stage/lib/$(basename "$R_LOADER_SRC")" || { err "chmod of the bundled loader failed"; return 1; }
}

R_POLICY=()
# Build <stage> from the RUNNING release. Sets R_KEYS (host key basenames), R_CA, R_POLICY.
rescue_fill_stage() { # <stage> <mode bundled|system>
  local stage="$1" mode="$2" line dep path base ca_src ca_val libc_dir nss="" loader_src="" key mkdir_src
  R_KEYS=(); R_CA=""; R_POLICY=()
  mkdir -p "$stage/keys" "$stage/etc" || return 1
  chmod 0755 "$stage" || { err "chmod of $stage failed"; return 1; }
  chmod 0700 "$stage/keys" || { err "chmod of $stage/keys failed"; return 1; }
  if [ "$mode" = bundled ]; then
    mkdir -p "$stage/bin" "$stage/lib" || return 1
    cp -L "$SYSTEM_SSHD" "$stage/bin/sshd" || { err "cannot copy $SYSTEM_SSHD"; return 1; }
    chmod 0755 "$stage/bin/sshd" || { err "chmod of the bundled sshd failed"; return 1; }
    rescue_copy_libs "$SYSTEM_SSHD" "$stage" || return 1
    # the unit's ExecStartPre creates /run/sshd with the BUNDLED mkdir, so the rescue sshd never depends on the system libraries
    mkdir_src="${OSUP_MKDIR_BIN:-$(command -v mkdir || true)}"
    if [ -z "$mkdir_src" ] || [ ! -x "$mkdir_src" ]; then err "cannot find a mkdir binary to bundle"; return 1; fi
    cp -L "$mkdir_src" "$stage/bin/mkdir" || { err "cannot copy $mkdir_src"; return 1; }
    chmod 0755 "$stage/bin/mkdir" || { err "chmod of the bundled mkdir failed"; return 1; }
    rescue_copy_libs "$mkdir_src" "$stage" || return 1
    libc_dir="$R_LIBC_DIR"; loader_src="$R_LOADER_SRC"
    # dlopen()ed libraries ldd never lists: libgcc_s (thread cancellation / backtrace), the NSS modules and the resolver
    for dep in "${libc_dir:-}" "$(dirname "$loader_src")"; do
      [ -n "$dep" ] || continue
      [ -f "$stage/lib/libgcc_s.so.1" ] || { [ -f "$dep/libgcc_s.so.1" ] && cp -L "$dep/libgcc_s.so.1" "$stage/lib/libgcc_s.so.1"; } || true
      [ -f "$stage/lib/libresolv.so.2" ] || { [ -f "$dep/libresolv.so.2" ] && cp -L "$dep/libresolv.so.2" "$stage/lib/libresolv.so.2"; } || true
      for nss in "$dep"/libnss_*.so.2; do
        [ -f "$nss" ] || continue
        [ -f "$stage/lib/$(basename "$nss")" ] || cp -L "$nss" "$stage/lib/$(basename "$nss")" || { err "cannot copy $nss"; return 1; }
        # an NSS module's own dependencies must be bundled too, or after a libc swap they resolve to the new system libraries
        # (best effort: only libnss_files is required, so a module whose ldd fails is warned about and still copied)
        rescue_copy_libs "$nss" "$stage" || warn "could not bundle the dependencies of $(basename "$nss") (the module may be skipped by the bundled loader)"
      done
    done
    if [ ! -f "$stage/lib/libnss_files.so.2" ]; then err "libnss_files.so.2 not found next to libc or the loader"; return 1; fi
    if [ ! -f "$stage/lib/libgcc_s.so.1" ]; then err "libgcc_s.so.1 not found next to libc or the loader (a dlopen()ed dependency of libc)"; return 1; fi
    [ -f "$stage/lib/libresolv.so.2" ] || warn "libresolv.so.2 not found next to libc: the bundle has no resolver library"
  fi
  # host keys (private only, 0600)
  for key in "$NET_ETC"/ssh/ssh_host_*_key; do
    [ -f "$key" ] || continue
    base="$(basename "$key")"
    cp -L "$key" "$stage/keys/$base" || { err "cannot copy $key"; return 1; }
    chmod 0600 "$stage/keys/$base" || { err "chmod of the staged host key $base failed"; return 1; }
    R_KEYS+=("$base")
  done
  if [ "${#R_KEYS[@]}" -eq 0 ]; then err "no $NET_ETC/ssh/ssh_host_*_key found: the rescue sshd would have no host key"; return 1; fi
  # the CA + principals policy of the main config (top-level lines only: stop at the first Match)
  ca_val="$(awk 'tolower($1)=="match" {exit} tolower($1)=="trustedusercakeys" {print $2; exit}' "$F_SSHD_CONFIG" 2>/dev/null || true)"
  if [ -z "$ca_val" ]; then err "no top-level TrustedUserCAKeys in $F_SSHD_CONFIG (an Include is not followed): refusing, the rescue sshd would accept no certificate"; return 1; fi
  ca_src="$ca_val"
  [ "${ca_src#/}" = "$ca_src" ] && ca_src="$(dirname "$F_SSHD_CONFIG")/$ca_src"
  if [ ! -f "$ca_src" ]; then err "TrustedUserCAKeys file $ca_src does not exist"; return 1; fi
  R_CA="$(basename "$ca_src")"
  cp -L "$ca_src" "$stage/keys/$R_CA" || { err "cannot copy $ca_src"; return 1; }
  chmod 0644 "$stage/keys/$R_CA" || { err "chmod of the staged CA failed"; return 1; }
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$(tr 'A-Z' 'a-z' <<<"${line%%[[:space:]]*}")" in
      authorizedprincipalsfile)
        path="$(awk '{print $2}' <<<"$line")"
        if [ -f "$path" ]; then
          base="principals-$(basename "$path")"
          cp -L "$path" "$stage/keys/$base" || { err "cannot copy $path"; return 1; }
          chmod 0644 "$stage/keys/$base" || { err "chmod of the staged principals file failed"; return 1; }
          R_POLICY+=("AuthorizedPrincipalsFile @KEYS@/$base")
        else
          warn "AuthorizedPrincipalsFile '$path' is not a plain file (tokens or a directory): kept as it is, so it lives outside the bundle"
          R_POLICY+=("$line")
        fi ;;
      authorizedprincipalscommand | authorizedprincipalscommanduser)
        warn "main config uses '${line%%[[:space:]]*}': kept as it is, so it lives outside the bundle"
        R_POLICY+=("$line") ;;
    esac
  done < <(awk 'tolower($1)=="match" {exit} tolower($1) ~ /^authorizedprincipals(file|command|commanduser)$/ {print}' "$F_SSHD_CONFIG" 2>/dev/null || true)
  echo "$mode" >"$stage/MODE" || { err "cannot write $stage/MODE"; return 1; }
  chmod 0644 "$stage/MODE" || { err "chmod of $stage/MODE failed"; return 1; }
}

# Write the generated config for <keys dir>; @KEYS@ in the policy lines is replaced by the keys dir.
rescue_write_config() { # <dest file> <keys dir> <mode>
  local dest="$1" keys="$2" mode="$3" tmp="$1.tmp.$$"
  { render_rescue_config "$keys" "$mode" "$R_CA" "${R_KEYS[@]}"; } | sed "s#@KEYS@#$keys#g" >"$tmp" || { rm -f "$tmp"; return 1; }
  if ! chmod 0644 "$tmp"; then rm -f "$tmp"; return 1; fi
  mv -f "$tmp" "$dest"
}

# Validate: sshd -t -f <config> with the bundle's own loader/libraries (bundled) or the system sshd (system).
rescue_validate() { # <bundle dir> <mode> <config>
  local dir="$1" mode="$2" cfg="$3" out loader rc=0
  mkdir -p "$PRIVSEP_DIR" 2>/dev/null || true
  if [ "$mode" = bundled ]; then
    loader="$(rescue_loader "$dir")" || { err "no bundled loader under $dir/lib"; return 1; }
    out="$(ext sshd-t "$T_SHORT" "$loader" --inhibit-cache --library-path "$dir/lib" "$dir/bin/sshd" -t -f "$cfg" 2>&1)" || rc=$?
  else
    out="$(ext sshd-t "$T_SHORT" "$SYSTEM_SSHD" -t -f "$cfg" 2>&1)" || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then err "rescue sshd -t -f $cfg failed (rc $rc): $(head -3 <<<"$out" | tr '\n' ' ')"; return 1; fi
}

rescue_unit_text() { # <mode>
  local exec_start exec_pre loader
  if [ "$1" = bundled ]; then
    loader="$RESCUE_DIR/lib/$(basename "$(rescue_loader "$RESCUE_DIR")")"
    exec_pre="$loader --inhibit-cache --library-path $RESCUE_DIR/lib $RESCUE_DIR/bin/mkdir -p -m 0755 $PRIVSEP_DIR"
    exec_start="$loader --inhibit-cache --library-path $RESCUE_DIR/lib $RESCUE_DIR/bin/sshd -D -r -f $RESCUE_CONFIG"
  else
    exec_pre="/bin/mkdir -p -m 0755 $PRIVSEP_DIR"
    exec_start="$SYSTEM_SSHD -D -f $RESCUE_CONFIG"
  fi
  # RuntimeDirectory=sshd is deliberately NOT used: systemd removes it when the unit stops, and /run/sshd is shared with the main sshd
  # (a rescue restart used to delete it, after which no sshd could start or accept a login). ExecStartPre only ever CREATES it.
  # KillMode=process: stopping or restarting this unit kills only the master sshd, never the established rescue sessions (children).
  cat <<EOF
[Unit]
Description=osup rescue sshd on :2222 (upgrade safety net, mode $1)
After=network.target

[Service]
Type=simple
KillMode=process
ExecStartPre=$exec_pre
ExecStart=$exec_start
Restart=on-failure
RestartSec=5
OOMScoreAdjust=-900

[Install]
WantedBy=multi-user.target
EOF
}

# Put the previous bundle/config/unit back after a failed build and (when there was one) restart only the rescue unit on it.
rescue_config_inside() { [[ "$RESCUE_CONFIG" == "$RESCUE_DIR"/* ]]; }
# <had previous 0|1> <touched systemd 0|1>: when systemd was never told about the new unit (the failure came before the unit file was
# written), the running rescue sshd still runs the old bundle, so the files are put back and nothing is reloaded or restarted.
rescue_rollback() {
  local had="$1" touched="${2:-1}"
  rm -rf "$RESCUE_DIR"
  if [ "$had" -eq 1 ]; then
    if [ -e "$RESCUE_DIR.prev" ] && ! mv "$RESCUE_DIR.prev" "$RESCUE_DIR"; then log "ERROR rollback: cannot move $RESCUE_DIR.prev back to $RESCUE_DIR"; fi
    if ! rescue_config_inside && [ -e "$RESCUE_CONFIG.prev" ] && ! mv -f "$RESCUE_CONFIG.prev" "$RESCUE_CONFIG"; then log "ERROR rollback: cannot restore $RESCUE_CONFIG"; fi
    if [ -e "$RESCUE_UNIT_FILE.prev" ] && ! mv -f "$RESCUE_UNIT_FILE.prev" "$RESCUE_UNIT_FILE"; then log "ERROR rollback: cannot restore $RESCUE_UNIT_FILE"; fi
    if [ "$touched" -eq 1 ]; then
      ext daemon-reload "$T_SHORT" systemctl daemon-reload || log "ERROR rollback: daemon-reload failed"
      ext restart-rescue "$T_MED" systemctl restart "$RESCUE_UNIT" || log "ERROR rollback: restarting $RESCUE_UNIT on the previous bundle failed"
    fi
    log "rescue build rolled back: previous bundle, config and unit restored (systemd touched: $touched)"
  else
    if ! rescue_config_inside; then rm -f "$RESCUE_CONFIG"; fi
    rm -f "$RESCUE_UNIT_FILE" "$TMPFILES_CONF"
    if [ "$touched" -eq 1 ]; then
      ext stop-rescue "$T_MED" systemctl stop "$RESCUE_UNIT" || log "ERROR rollback: stopping $RESCUE_UNIT failed"
      ext disable-rescue "$T_SHORT" systemctl disable "$RESCUE_UNIT" >/dev/null 2>&1 || log "ERROR rollback: disabling $RESCUE_UNIT failed"
      ext daemon-reload "$T_SHORT" systemctl daemon-reload || log "ERROR rollback: daemon-reload failed"
    fi
    log "rescue build rolled back: there was no previous bundle, the new files were removed (systemd touched: $touched)"
  fi
}

# /run is a tmpfs: this entry recreates /run/sshd at every boot (the rescue unit's ExecStartPre and the dead-man also create it).
rescue_write_tmpfiles() {
  local tmp="$TMPFILES_CONF.tmp.$$"
  if ! mkdir -p "$(dirname "$TMPFILES_CONF")"; then err "cannot create $(dirname "$TMPFILES_CONF")"; return 1; fi
  if ! printf '# osup rescue build: sshd needs its privilege-separation directory; removed in Step 11\nd %s 0755 root root -\n' "$PRIVSEP_DIR" >"$tmp"; then rm -f "$tmp"; err "cannot write $tmp"; return 1; fi
  if ! chmod 0644 "$tmp" || ! mv -f "$tmp" "$TMPFILES_CONF"; then rm -f "$tmp"; err "cannot install $TMPFILES_CONF"; return 1; fi
}

rescue_build() {
  local ver mode stage had=0 w i listening=0 rc st out
  need_root "rescue build" || return 1
  # no cgroup refusal (removed in pass 2): the unit has KillMode=process, so the restart kills only the master sshd and a build run from a
  # :2222 session survives, which matters when :2222 is the last working path after a libc swap
  refuse_if_busy "rescue build" || return 1
  # UsePAM no rejects locked accounts: refuse before touching anything
  out="$(ext passwd-S "$T_SHORT" passwd -S "$RESCUE_USER" 2>&1)" || { err "cannot read the account status of $RESCUE_USER (passwd -S): $out"; return 1; }
  st="$(awk '{print $2}' <<<"$out")"
  case "$st" in P | NP) ;; *) err "account $RESCUE_USER is not usable by a UsePAM-no sshd (passwd -S status '$st': $out): refusing"; return 1 ;; esac
  [ -x "$SYSTEM_SSHD" ] || { err "$SYSTEM_SSHD is not executable"; return 1; }
  ver="$(sshd_version_of "$SYSTEM_SSHD")"
  [ -n "$ver" ] || { err "cannot read the running sshd version from '$SYSTEM_SSHD -V'"; return 1; }
  if version_ge_98 "$ver"; then
    mode=system
    warn "LOUD WARNING: the running sshd is OpenSSH $ver (>= 9.8: sshd-session split). The bundled -r (no re-exec) form does not exist there."
    warn "SYSTEM MODE: the rescue sshd uses the SYSTEM sshd and libraries. It does NOT survive a libc/libssl swap; it is a weaker net on this release."
  else
    mode=bundled
    info "running sshd is OpenSSH $ver (< 9.8): bundled mode (copied sshd + libraries + loader, -r)"
  fi
  stage="$RESCUE_DIR.new.$$"
  rm -rf "$stage"
  if ! rescue_fill_stage "$stage" "$mode"; then rm -rf "$stage"; return 1; fi
  # validate the STAGED bundle with a config that points at the staging dir; nothing live has been touched yet
  rescue_write_config "$stage/etc/sshd_rescue_config.check" "$stage/keys" "$mode" || { err "cannot render the staging config"; rm -rf "$stage"; return 1; }
  if ! rescue_validate "$stage" "$mode" "$stage/etc/sshd_rescue_config.check"; then err "staged bundle failed validation: the previous bundle (if any) is untouched"; rm -rf "$stage"; return 1; fi
  rm -rf "${stage:?}/etc"
  # swap in (keep the previous as .prev), then write the real config + unit and validate again in place
  rm -rf "$RESCUE_DIR.prev" "$RESCUE_CONFIG.prev" "$RESCUE_UNIT_FILE.prev"
  if [ -e "$RESCUE_DIR" ]; then
    had=1
    mv "$RESCUE_DIR" "$RESCUE_DIR.prev" || { err "cannot move the old bundle aside"; rm -rf "$stage"; return 1; }
    if ! rescue_config_inside && [ -e "$RESCUE_CONFIG" ] && ! cp -a "$RESCUE_CONFIG" "$RESCUE_CONFIG.prev"; then err "cannot keep $RESCUE_CONFIG as .prev"; rm -rf "$stage"; rescue_rollback "$had" 0; return 1; fi
    if [ -e "$RESCUE_UNIT_FILE" ] && ! cp -a "$RESCUE_UNIT_FILE" "$RESCUE_UNIT_FILE.prev"; then err "cannot keep $RESCUE_UNIT_FILE as .prev"; rm -rf "$stage"; rescue_rollback "$had" 0; return 1; fi
  fi
  if ! mkdir -p "$(dirname "$RESCUE_DIR")"; then err "cannot create $(dirname "$RESCUE_DIR")"; rm -rf "$stage"; rescue_rollback "$had" 0; return 1; fi
  if ! mv "$stage" "$RESCUE_DIR"; then err "cannot rename the staged bundle into $RESCUE_DIR"; rm -rf "$stage"; rescue_rollback "$had" 0; return 1; fi
  if ! rescue_write_config "$RESCUE_CONFIG" "$RESCUE_DIR/keys" "$mode"; then err "cannot write $RESCUE_CONFIG"; rescue_rollback "$had" 0; return 1; fi
  if ! rescue_validate "$RESCUE_DIR" "$mode" "$RESCUE_CONFIG"; then err "the installed bundle failed validation: rolling back"; rescue_rollback "$had" 0; return 1; fi
  if ! rescue_write_tmpfiles; then rescue_rollback "$had" 0; return 1; fi
  if ! rescue_unit_text "$mode" >"$RESCUE_UNIT_FILE.tmp.$$" || ! chmod 0644 "$RESCUE_UNIT_FILE.tmp.$$" || ! mv -f "$RESCUE_UNIT_FILE.tmp.$$" "$RESCUE_UNIT_FILE"; then
    rm -f "$RESCUE_UNIT_FILE.tmp.$$"; err "cannot write $RESCUE_UNIT_FILE"; rescue_rollback "$had" 0; return 1
  fi
  # only the rescue unit is ever reloaded/enabled/restarted here
  rc=0
  ext daemon-reload "$T_SHORT" systemctl daemon-reload || rc=$?
  [ "$rc" -eq 0 ] && { ext enable-rescue "$T_SHORT" systemctl enable "$RESCUE_UNIT" >/dev/null 2>&1 || rc=$?; }
  [ "$rc" -eq 0 ] && { ext restart-rescue "$T_MED" systemctl restart "$RESCUE_UNIT" || rc=$?; }
  if [ "$rc" -ne 0 ]; then err "systemctl daemon-reload/enable/restart of $RESCUE_UNIT failed (rc $rc): rolling back"; rescue_rollback "$had" 1; return 1; fi
  w="$RESCUE_WAIT"
  for ((i = 0; i < w; i++)); do
    if port_listening 2222; then listening=1; break; fi
    sleep 1
  done
  [ "$listening" -eq 1 ] || { port_listening 2222 && listening=1; }
  if [ "$listening" -ne 1 ]; then err ":2222 is not listening ${w}s after the restart of $RESCUE_UNIT: rolling back"; rescue_rollback "$had" 1; return 1; fi
  rm -rf "$RESCUE_DIR.prev" "$RESCUE_CONFIG.prev" "$RESCUE_UNIT_FILE.prev"
  # the config used to live in /etc/ssh (restored by the dead-man): a leftover there is dead weight and a stale-path trap
  if [ -e "$LEGACY_RESCUE_CONFIG" ] || [ -L "$LEGACY_RESCUE_CONFIG" ]; then
    if rm -f "$LEGACY_RESCUE_CONFIG"; then log "removed the leftover $LEGACY_RESCUE_CONFIG (the config now lives at $RESCUE_CONFIG)"
    else warn "could not remove the leftover $LEGACY_RESCUE_CONFIG"; fi
  fi
  log "rescue build ok: mode=$mode sshd=$ver bundle=$RESCUE_DIR"
  pass "rescue sshd built from OpenSSH $ver in $mode mode; $RESCUE_UNIT enabled, restarted and :2222 listening"
}

rescue_status() {
  local mode unit_active_s unit_enabled_s bundle_v sys_v loader rc=0
  section "rescue sshd status"
  mode="$(rescue_mode)"
  if [ -z "$mode" ]; then warn "no bundle: $RESCUE_DIR/MODE missing (run: rescue build)"; mode=none; else info "mode: $mode ($RESCUE_DIR/MODE)"; fi
  unit_active_s="$(ext is-active "$T_SHORT" systemctl is-active "$RESCUE_UNIT" 2>/dev/null || true)"
  unit_enabled_s="$(ext is-enabled "$T_SHORT" systemctl is-enabled "$RESCUE_UNIT" 2>/dev/null || true)"
  if [ "$unit_active_s" = active ]; then pass "$RESCUE_UNIT is active"; else warn "$RESCUE_UNIT is '${unit_active_s:-unknown}'"; fi
  case "$unit_enabled_s" in enabled | enabled-runtime) pass "$RESCUE_UNIT is enabled" ;; *) warn "$RESCUE_UNIT is '${unit_enabled_s:-unknown}' (not enabled: it will not survive a reboot)" ;; esac
  port_listening 2222 || rc=$?
  case "$rc" in 0) pass ":2222 is listening" ;; 1) warn ":2222 is NOT listening" ;; *) warn "could not run ss to check :2222" ;; esac
  sys_v="$(sshd_version_of "$SYSTEM_SSHD")"
  info "system sshd version: ${sys_v:-unknown}"
  case "$mode" in
    bundled)
      if loader="$(rescue_loader "$RESCUE_DIR")" && [ -x "$RESCUE_DIR/bin/sshd" ]; then
        bundle_v="$(sshd_version_of "$loader" --inhibit-cache --library-path "$RESCUE_DIR/lib" "$RESCUE_DIR/bin/sshd")"
        info "bundled sshd version: ${bundle_v:-unknown}"
        if [ -n "$bundle_v" ] && [ "$bundle_v" = "$sys_v" ]; then pass "bundle matches the running release"; else warn "bundle ($bundle_v) differs from the system sshd ($sys_v): run rescue build"; fi
      else warn "bundle is incomplete (no loader or bin/sshd under $RESCUE_DIR)"; fi ;;
    system) info "system mode: the rescue sshd runs the system sshd ($sys_v); there is no bundled copy to compare" ;;
  esac
}

cmd_rescue() {
  local what="${1:-}"
  [ "$#" -eq 1 ] && { [ "$what" = build ] || [ "$what" = status ]; } || { err "usage: rescue build|status"; return 2; }
  case "$what" in
    build) rescue_build ;;
    status) rescue_status ;;
  esac
}

# ---- operator blocks (text only) ----------------------------------------------------------------------------------------------
PIP="192.0.2.7"
LOGIN_OPTS="-n -o BatchMode=yes -o ProxyCommand=none -o ServerAliveInterval=30 -i ~/.ssh/id_pdxrpi_ed25519 -o IdentitiesOnly=yes"

# Each block runs under `bash -s` on the LAN machine (no stdin use: ssh -n, BatchMode) and is one copyable paste.
# The epoch is computed by the REMOTE command, so a marker is written only after the login succeeded.
block_bcheck() { # <rescue 0|1>
  printf '# B check: a NEW plain-OpenSSH login over path B; the Pi writes the marker only after the login succeeds\n'
  printf 'ssh %s gowner@%s '"'"'umask 022; date +%%s > ~/.osup-pathb.new && mv -f ~/.osup-pathb.new ~/.osup-pathb && chmod 0644 ~/.osup-pathb && echo B-check-ok'"'"'' "$LOGIN_OPTS" "$PIP"
  if [ "$1" -eq 1 ]; then
    printf ' \\\n  && ssh %s -o StrictHostKeyChecking=accept-new -p 2222 gowner@%s '"'"'umask 022; date +%%s > ~/.osup-rescue.new && mv -f ~/.osup-rescue.new ~/.osup-rescue && chmod 0644 ~/.osup-rescue && echo rescue-check-ok'"'"'' "$LOGIN_OPTS" "$PIP"
  fi
  printf '\n'
}
block_probe() { # <rescue 0|1>
  printf '# probe: every 30 s for 10 minutes (20 rounds), TCP connect to %s:22' "$PIP"
  [ "$1" -eq 1 ] && printf ' and :2222'
  printf '\nfor i in $(seq 1 20); do\n'
  printf '  for p in 22'
  [ "$1" -eq 1 ] && printf ' 2222'
  printf '; do\n'
  # shellcheck disable=SC2016
  printf '    if timeout 5 bash -c "exec 3<>/dev/tcp/%s/$p" 2>/dev/null; then echo "$(date -u +%%FT%%TZ) round $i :$p OPEN"; else echo "$(date -u +%%FT%%TZ) round $i :$p CLOSED"; fi\n' "$PIP"
  printf '  done\n  sleep 30\ndone\n'
}
block_gate_root() { # <phase> <install 0|1>
  local script=".claude/scripts/host-os-upgrade.sh"
  if [ "$2" -eq 1 ]; then
    printf '# root gate (fallback user-run form; Claude normally runs this itself over path A with sudo -n): installs the script, then runs gate-root\n'
    printf 'scp %s gowner@%s:/tmp/host-os-upgrade.sh \\\n  && ssh -t gowner@%s '"'"'sudo install -m 0755 -o root -g root /tmp/host-os-upgrade.sh /usr/local/sbin/host-os-upgrade.sh && rm -f /tmp/host-os-upgrade.sh && sudo /usr/local/sbin/host-os-upgrade.sh gate-root --phase %s'"'"'\n' "$script" "$PIP" "$PIP" "$1"
  else
    printf '# root gate, scp-and-run form (the scaffold was removed: nothing is installed to a system path)\n'
    printf 'scp %s gowner@%s:/tmp/osup-gate-root.sh \\\n  && ssh -t gowner@%s '"'"'sudo bash /tmp/osup-gate-root.sh gate-root --phase %s; rc=$?; rm -f /tmp/osup-gate-root.sh; exit $rc'"'"'\n' "$script" "$PIP" "$PIP" "$1"
  fi
}

cmd_blocks() {
  local which="${1:-}" rescue=0 noinstall=0 phase=""
  [ "$#" -ge 1 ] || { err "usage: blocks b-check [--rescue] | blocks gate-root --phase P [--no-install] | blocks probe [--rescue]"; return 2; }
  shift
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --rescue) rescue=1; shift ;;
      --no-install) noinstall=1; shift ;;
      --phase) [ "$#" -ge 2 ] || { err "missing value for --phase"; return 2; }; phase="$2"; shift 2 ;;
      *) err "unknown argument: $1"; return 2 ;;
    esac
  done
  case "$which" in
    b-check) block_bcheck "$rescue" ;;
    probe) block_probe "$rescue" ;;
    gate-root)
      valid_phase "$phase" || { err "blocks gate-root needs --phase bullseye|bookworm|trixie"; return 2; }
      state_load
      if [ "$STATE_STATUS" = ok ] && [ "$(latest_scaffold)" = removed ]; then noinstall=1; fi
      if [ "$noinstall" -eq 1 ]; then block_gate_root "$phase" 0; else block_gate_root "$phase" 1; fi ;;
    *) err "unknown block: $which"; return 2 ;;
  esac
}

cmd_table_args() {
  local line dest transport
  [ "$#" -eq 1 ] || { err "usage: table-args <host>"; return 2; }
  case "$1" in -* | "" | *[!A-Za-z0-9._-]*) err "bad host name: $1"; return 2 ;; esac
  if ! line="$(host_lookup "$1")"; then err "unknown host '$1' (allowlist: pdxrpi0)"; return 2; fi
  read -r dest transport <<<"$line"
  printf '%q %q\n' "$dest" "$transport"
}

usage() { sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

main() {
  local cmd="${1:-}" rc=0
  case "$cmd" in
    "" | -h | --help | help) usage; [ -n "$cmd" ] && exit 0; exit 2 ;;
  esac
  shift
  case "$cmd" in
    blocks | table-args | _unit)
      "cmd_${cmd//-/_}" "$@" || rc=$?
      exit "$rc" ;;
    gate | gate-root | prepare | restore-sources | run | unit | status | finish | scaffold | nginx-holds | netbackup | rescue)
      phase_start "$cmd"
      "cmd_${cmd//-/_}" "$@" || rc=$?
      phase_end "$rc"
      exit "$rc" ;;
    *) err "unknown subcommand: $cmd"; usage >&2; exit 2 ;;
  esac
}

# Last line on purpose: under `bash -s` the whole script is parsed before any command can read stdin.
main "$@"
