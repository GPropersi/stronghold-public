#!/usr/bin/env bash
# osup-deadman.sh — dead-man helper for the pdxrpi0 OS upgrade: restores the backed-up /etc/ssh on an OBSERVED ssh fault
#
# Plan: plans/stronghold/open/pdxrpi0-os-upgrade (Step 6, "Dead-man helper"; Design contracts: "Dead-man re-arm", "Never-do list").
# Installed to /usr/local/sbin and run by a transient systemd timer (arm). It restarts ONLY one ssh unit, never reboots, and never
# touches tailscaled, dhcpcd, networking, docker or containerd. It restores ONLY /etc/ssh: the network config restore is manual
# (console action using /var/backups/osup/network/), because it cannot be triggered by an observed network fault and only takes effect
# at reboot (changed 2026-11-29, Step 6 safety review).
#
# Usage: osup-deadman.sh tick [--dry-run]     one evaluation (what the timer runs every 60 s)
#        osup-deadman.sh arm <dry|live>        start the transient timer osup-deadman-<mode> (root; refuses while the OTHER mode is active)
#        osup-deadman.sh disarm <dry|live>     stop that timer and its service (root)
#   Observations each tick (all logged with their counters): `sshd -t` (a fault only on a clean nonzero exit with a config-error message;
#            a signal, rc 124 timeout, 126, 127 or an empty message is INCONCLUSIVE: logged, no action) and the local :22 connect (a
#            fault only after 3 consecutive failed ticks, a timeout counts as a failure, any success resets the count). Counts are kept
#            per mode in /run/osup/deadman-<mode>.state. ssh.service being inactive is deliberately NOT a trigger.
#   /run/sshd: every tick (dry and live) first recreates /run/sshd (0755 root:root) when it is missing and logs "recreated /run/sshd".
#            A missing /run/sshd is never itself a fault (ssh.service stopping removes it, and every sshd -t needs it).
#   Guards:  a fault is acted on only when NOTHING is busy: no dpkg/apt process, no osup-*.service active (osup-deadman* excluded),
#            no process holding /var/lib/dpkg/lock-frontend or /var/lib/dpkg/lock (fuser), and `dpkg --audit` empty. A failed unit
#            listing, a failed or missing detector, or any unknown state counts as BUSY (no action). Dry ticks log the guard state every tick.
#   Action:  1. pick the ssh unit (ssh.service when enabled; ssh.socket only when the socket is enabled AND the service is not; any other
#               or unknown state: log, stop, no action). 2. validate the restore plan (manifest, `sshd -t -f` on a scratch copy).
#            3. snapshot /etc/ssh to /var/lib/osup/ssh-before-restore.<ts>, then replace each differing file via a temp file + mv
#               (mode and owner preserved; /etc/ssh itself is never renamed; SIGTERM is ignored while swapping). 4. `sshd -t`; on failure
#               roll back from the snapshot, log it and write the stop file. 5. restart the one ssh unit, check :22.
#            A failed restore is logged, writes /run/osup/deadman.stopped, and the helper does nothing on later ticks (the gate and `status`
#            go red; inspect the log, remove that file, re-arm; no retry loop). If /run/osup is not writable every tick exits 1.
#   --dry-run: evaluates the same conditions and validates the restore plan (backup dir readable, manifest verifies, the restored /etc/ssh
#            passes `sshd -t -f <scratch copy>` with its paths rewritten) and logs "no fault" or the fault plus "restore plan valid" or
#            the reason it is invalid. It restores and restarts nothing (it still recreates a missing /run/sshd).
#   A stale /run/osup/ok marker with no osup-* unit active logs "run ended without finish" (warning only, never an action).
#   Log: /var/log/osup/deadman.log, UTC timestamps, rc and duration per tick, a timeout on every external call.
# Env overrides (tests only): OSUP_RUN_DIR OSUP_LOG_DIR OSUP_STATE_DIR OSUP_BACKUP_DIR OSUP_ETC_ROOT OSUP_INSTALLED OSUP_SSHD OSUP_SSH_PORT
#   OSUP_PRIVSEP_DIR OSUP_DPKG_DIR OSUP_NOW OSUP_EUID OSUP_REAL_UID ...
#   They are honoured only with OSUP_TEST=1; any other OSUP_* variable without it makes the script refuse with rc 2. OSUP_TEST=1 itself is
#   refused when the real uid is 0 unless OSUP_EUID injects the uid (the tests do; nothing on the host does).
# Exit: 0 ok / no action / dry-run done | 1 restore failed, refused or the arm/disarm step failed | 2 usage

set -euo pipefail
export LC_ALL=C

# ---- env override guard: OSUP_* overrides are for the tests only and need OSUP_TEST=1 -------------------------------------------
if [ "${OSUP_TEST:-}" != 1 ]; then
  _osup_stray="$(compgen -e | grep -E '^OSUP_' | grep -vxE 'OSUP_TEST' | tr '\n' ' ' || true)"
  if [ -n "$_osup_stray" ]; then
    printf 'osup-deadman: refusing: test-only override variable(s) set without OSUP_TEST=1: %s\n' "$_osup_stray" >&2
    exit 2
  fi
  unset _osup_stray
else
  # OSUP_REAL_UID is itself a test-only override (honoured only here, under OSUP_TEST)
  if [ "${OSUP_REAL_UID:-$(id -u)}" = 0 ] && [ -z "${OSUP_EUID:-}" ]; then
    printf 'osup-deadman: refusing: OSUP_TEST=1 under real uid 0 without the test-injected OSUP_EUID\n' >&2
    exit 2
  fi
fi

# ---- paths ---------------------------------------------------------------------------------------------------------------------
RUN_DIR="${OSUP_RUN_DIR:-/run/osup}"
LOG_DIR="${OSUP_LOG_DIR:-/var/log/osup}"
STATE_DIR="${OSUP_STATE_DIR:-/var/lib/osup}"
BACKUP_DIR="${OSUP_BACKUP_DIR:-/var/backups/osup/network}"
ETC_ROOT="${OSUP_ETC_ROOT:-/etc}"
INSTALLED="${OSUP_INSTALLED:-/usr/local/sbin/osup-deadman.sh}"
SSHD_BIN="${OSUP_SSHD:-sshd}"
SSH_PORT="${OSUP_SSH_PORT:-22}"
PRIVSEP_DIR="${OSUP_PRIVSEP_DIR:-/run/sshd}"
DPKG_DIR="${OSUP_DPKG_DIR:-/var/lib/dpkg}"
T_SHORT="${OSUP_T_SHORT:-30}"
T_CONNECT="${OSUP_T_CONNECT:-5}"
T_RESTORE="${OSUP_T_RESTORE:-120}"
STALE_AFTER="${OSUP_STALE_AFTER:-300}"
LOG_FILE="$LOG_DIR/deadman.log"
STATE_FILE="$RUN_DIR/deadman-live.state"   # per mode: cmd_tick / cmd_arm set deadman-<mode>.state
GUARD_FILE="$RUN_DIR/deadman-live.guards"  # per mode: cmd_tick sets deadman-<mode>.guards
STOPPED_FILE="$RUN_DIR/deadman.stopped"
OK_MARKER="$RUN_DIR/ok"
FAIL_LIMIT=3
PKG_PROCS='dpkg|apt|apt-get|aptitude|aptd|unattended-upgr|packagekitd|dpkg-reconfigur|dpkg-preconfigu|apt.systemd.dai|ucf'

# ---- helpers --------------------------------------------------------------------------------------------------------------------
err() { printf 'osup-deadman: %s\n' "$*" >&2; }
now() { printf '%s' "${OSUP_NOW:-$(date +%s)}"; }
utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

log() {
  local line
  line="$(utc) osup-deadman[$$] $*"
  printf '%s\n' "$line" >&2
  if [ -d "$LOG_DIR" ] && [ -w "$LOG_DIR" ]; then printf '%s\n' "$line" >>"$LOG_FILE" 2>/dev/null || true; fi
}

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
need_root() { is_root || { err "$1 must run as root (sudo -n /usr/local/sbin/osup-deadman.sh $1 ...)"; return 1; }; }

unit_active() { [ "$(ext is-active "$T_SHORT" systemctl is-active "$1" 2>/dev/null || true)" = active ]; }
unit_loaded() { [ "$(ext load-state "$T_SHORT" systemctl show -p LoadState --value "$1" 2>/dev/null || true)" = loaded ]; }
# enabled | disabled | absent | unknown (unknown includes a timeout or any state not listed here)
unit_enable_state() { # <unit>
  local ls en
  if ! ls="$(ext load-state "$T_SHORT" systemctl show -p LoadState --value "$1" 2>/dev/null)"; then printf unknown; return 0; fi
  case "$ls" in
    not-found) printf absent; return 0 ;;
    masked) printf disabled; return 0 ;;
    loaded) ;;
    *) printf unknown; return 0 ;;
  esac
  en="$(ext is-enabled "$T_SHORT" systemctl is-enabled "$1" 2>/dev/null || true)"
  case "$en" in
    enabled | enabled-runtime) printf enabled ;;
    disabled | static) printf disabled ;;
    *) printf unknown ;;
  esac
}

# ---- observations -----------------------------------------------------------------------------------------------------------------
# Each guard detector: rc 0 busy signal present, 1 clear, 2 unknown (unknown counts as busy: fail closed).
# osup-*.service units that are active (the dead-man's own osup-deadman* units are not upgrade units).
osup_units_active() {
  local out n u found=()
  OSUP_ACTIVE_NAMES=""
  if ! out="$(ext list-units "$T_SHORT" systemctl list-units 'osup-*.service' --all --no-legend --plain 2>/dev/null)"; then return 2; fi
  while read -r n _ u _; do
    n="${n#●}"
    case "$n" in osup-deadman*) continue ;; osup-*.service) ;; *) continue ;; esac
    case "$u" in active | activating | deactivating | reloading) found+=("$n") ;; esac
  done <<<"$out"
  OSUP_ACTIVE_NAMES="${found[*]:-}"
  [ "${#found[@]}" -gt 0 ]
}
# Filters `pgrep -a` lines (pid, then the command line) and drops unattended-upgrades.service's `unattended-upgrade-shutdown
# --wait-for-signal` waiter: it shares the truncated name `unattended-upgr`, runs for the whole uptime once the service is unmasked
# and installs nothing itself (an install it starts at shutdown is a separate unattended-upgrade process holding the dpkg lock).
# Every other line is kept, including one without a command line (fail closed). Duplicated in host-os-upgrade.sh on purpose.
drop_uu_waiter() {
  local pid prog arg1
  while read -r pid prog arg1 _; do
    [ -n "$pid" ] || continue
    if [ "${prog##*/}" = unattended-upgrade-shutdown ] || [ "${arg1##*/}" = unattended-upgrade-shutdown ]; then continue; fi
    printf '%s\n' "$pid ${prog##*/}${arg1:+ ${arg1##*/}}"
  done
}
# dpkg/apt process running (the pattern is matched against the whole process name)
pkg_proc_running() {
  local rc=0 out
  PKG_PROC_NAMES=""
  out="$(ext pgrep "$T_SHORT" pgrep -x -a "$PKG_PROCS" 2>/dev/null)" || rc=$?
  case "$rc" in 0) ;; 1) return 1 ;; *) return 2 ;; esac
  PKG_PROC_NAMES="$(drop_uu_waiter <<<"$out")"
  [ -n "$PKG_PROC_NAMES" ]
}
# a process holds one of the dpkg lock files open (dpkg and apt take fcntl locks, which flock(1) cannot see; fuser sees the open fd)
dpkg_locked() {
  local f seen=0 rc
  DPKG_WHY=""
  if ! command -v fuser >/dev/null 2>&1; then DPKG_WHY="fuser is not installed"; return 2; fi
  for f in "$DPKG_DIR/lock-frontend" "$DPKG_DIR/lock"; do
    [ -e "$f" ] || continue
    seen=1
    rc=0
    ext fuser "$T_SHORT" fuser "$f" >/dev/null 2>&1 || rc=$?
    case "$rc" in
      0) DPKG_WHY="$f is held open by a process"; return 0 ;;
      1) ;;
      *) DPKG_WHY="fuser $f failed (rc $rc)"; return 2 ;;
    esac
  done
  if [ "$seen" -ne 1 ]; then DPKG_WHY="no dpkg lock file under $DPKG_DIR"; return 2; fi
  return 1
}
# `dpkg --audit` lists half-installed / half-configured packages: non-empty output means a package operation was interrupted
dpkg_half_configured() {
  local out rc=0
  AUDIT_WHY=""
  out="$(ext dpkg-audit "$T_SHORT" dpkg --audit 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then AUDIT_WHY="dpkg --audit failed (rc $rc)"; return 2; fi
  if [ -n "${out//[[:space:]]/}" ]; then AUDIT_WHY="dpkg --audit is not clean: $(head -3 <<<"$out" | tr '\n' ' ')"; return 0; fi
  return 1
}

# 0 when nothing is busy; 1 when busy or unknown. GUARD_MSG holds the reasons (logged by the caller).
guards_idle() {
  local prc=0 urc=0 lrc=0 arc=0 why=()
  pkg_proc_running || prc=$?
  osup_units_active || urc=$?
  dpkg_locked || lrc=$?
  dpkg_half_configured || arc=$?
  case "$prc" in
    0) why+=("a dpkg/apt process is running ($(tr '\n' ' ' <<<"$PKG_PROC_NAMES"))") ;;
    1) ;;
    *) why+=("could not determine whether dpkg/apt is running (fail closed)") ;;
  esac
  GUARD_OSUP=0
  case "$urc" in
    0) GUARD_OSUP=1; why+=("osup unit(s) active: $OSUP_ACTIVE_NAMES") ;;
    1) ;;
    *) why+=("could not list osup-* units (fail closed)") ;;
  esac
  case "$lrc" in
    0) why+=("dpkg lock: $DPKG_WHY") ;;
    1) ;;
    *) why+=("could not determine the dpkg lock state: $DPKG_WHY (fail closed)") ;;
  esac
  case "$arc" in
    0) why+=("$AUDIT_WHY") ;;
    1) ;;
    *) why+=("could not run the dpkg audit: $AUDIT_WHY (fail closed)") ;;
  esac
  GUARD_MSG="$(printf '%s; ' "${why[@]:-}")"
  [ "${#why[@]}" -eq 0 ]
}

# Record the guard result in $GUARD_FILE (key=value lines, replaced atomically): epoch, state idle|busy, busy_since (epoch the CURRENT
# continuous busy spell began; 0 when idle), osup_active (1 when an osup-* unit is among the reasons), reason. The gate and `status`
# read it: busy for more than 15 minutes with no osup unit active, or a missing/stale file while the live timer is active, is red.
record_guards() { # <busy 0|1>
  local t since=0 prev_state prev_since reason tmp
  t="$(now)"
  if [ "$1" -eq 1 ]; then
    prev_state="$(sed -n 's/^state=//p' "$GUARD_FILE" 2>/dev/null | head -1 || true)"
    prev_since="$(sed -n 's/^busy_since=//p' "$GUARD_FILE" 2>/dev/null | head -1 || true)"
    # an active osup-* unit is expected busyness: the spell only starts counting once it is over
    if [ "${GUARD_OSUP:-0}" -eq 1 ]; then since="$t"
    elif [ "$prev_state" = busy ] &&[[ "$prev_since" =~ ^[0-9]+$ ]] && [ "$prev_since" -gt 0 ] && [ "$prev_since" -le "$t" ]; then since="$prev_since"; else since="$t"; fi
    reason="$(tr '\n' ' ' <<<"$GUARD_MSG")"
  else
    reason=""
  fi
  tmp="$GUARD_FILE.tmp.$$"
  { printf 'epoch=%s\nstate=%s\nbusy_since=%s\nosup_active=%s\nreason=%s\n' "$t" "$([ "$1" -eq 1 ] && echo busy || echo idle)" "$since" "${GUARD_OSUP:-0}" "$reason" >"$tmp"; } 2>/dev/null || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$GUARD_FILE" || { rm -f "$tmp"; return 1; }
}

port_open() { ext connect "$T_CONNECT" bash -c "exec 3<>/dev/tcp/127.0.0.1/$SSH_PORT" 2>/dev/null; }

read_fail_count() {
  local v
  v="$(tr -d '[:space:]' <"$STATE_FILE" 2>/dev/null || true)"
  if [[ "$v" =~ ^[0-9]+$ ]]; then printf '%s' "$v"; else printf '0'; fi
}
write_fail_count() {
  if ! { printf '%s\n' "$1" >"$STATE_FILE.tmp" && mv -f "$STATE_FILE.tmp" "$STATE_FILE"; }; then log "ERROR could not write $STATE_FILE"; return 1; fi
}

# /run/sshd is removed whenever ssh.service (or an ssh@ instance) stops; every sshd -t and every new connection needs it.
ensure_privsep() {
  [ -d "$PRIVSEP_DIR" ] && return 0
  if [ -e "$PRIVSEP_DIR" ] || [ -L "$PRIVSEP_DIR" ]; then log "ERROR $PRIVSEP_DIR exists but is not a directory"; return 1; fi
  if ! mkdir -m 0755 "$PRIVSEP_DIR"; then log "ERROR could not create $PRIVSEP_DIR"; return 1; fi
  if [ "$(id -u)" -eq 0 ]; then chown root:root "$PRIVSEP_DIR" || log "ERROR could not chown root:root $PRIVSEP_DIR"; fi
  log "recreated $PRIVSEP_DIR (it was missing; a missing privilege separation directory is never itself a fault)"
}

# Classify one `sshd -t` result. SSHD_STATE: ok | fault | inconclusive; SSHD_TEXT: the first lines of the message.
# A fault is ONLY a clean nonzero exit (1-123 or sshd's own 255) with a message that is not the missing-/run/sshd complaint.
# A signal (128-254), rc 124 (timeout), 125, 126, 127 or a nonzero exit with no message is inconclusive.
classify_sshd_t() { # <rc> <output>
  local rc="$1" out="$2"
  SSHD_TEXT="$(head -3 <<<"$out" | tr '\n' ' ')"
  if [ "$rc" -eq 0 ]; then SSHD_STATE=ok; return 0; fi
  if [ "$rc" -eq 255 ] || { [ "$rc" -ge 1 ] && [ "$rc" -le 123 ]; }; then
    if [ -z "${out//[[:space:]]/}" ]; then SSHD_STATE=inconclusive
    elif grep -qi 'missing privilege separation' <<<"$out"; then SSHD_STATE=inconclusive
    else SSHD_STATE=fault; fi
  else
    SSHD_STATE=inconclusive
  fi
}

# ---- restore plan -------------------------------------------------------------------------------------------------------------------
PLAN_WHY=""
SCRATCH=""
cleanup_scratch() { if [ -n "$SCRATCH" ]; then rm -rf "$SCRATCH"; SCRATCH=""; fi; }

# 0 when the backup is complete and the restored /etc/ssh passes `sshd -t -f <scratch copy>`; otherwise 1 and PLAN_WHY says why.
# The scratch dir lives under /run/osup (tmpfs, 0700) and holds copies of the public/config material only: the private host keys are
# symlinks to the backup's own 0600 files, never copied.
plan_check() {
  local rel cfg rc=0 out k base
  PLAN_WHY=""
  if [ ! -d "$BACKUP_DIR" ] || [ ! -r "$BACKUP_DIR" ] || [ ! -x "$BACKUP_DIR" ]; then PLAN_WHY="backup dir $BACKUP_DIR is not a readable directory"; return 1; fi
  if [ ! -r "$BACKUP_DIR/MANIFEST.sha256" ]; then PLAN_WHY="manifest $BACKUP_DIR/MANIFEST.sha256 missing or unreadable"; return 1; fi
  if ! (cd "$BACKUP_DIR" && ext manifest "$T_RESTORE" sha256sum -c --status MANIFEST.sha256) >/dev/null 2>&1; then PLAN_WHY="manifest $BACKUP_DIR/MANIFEST.sha256 does not verify"; return 1; fi
  if [ ! -d "$BACKUP_DIR/etc/ssh" ]; then PLAN_WHY="backup has no etc/ssh directory"; return 1; fi
  if ! SCRATCH="$(mktemp -d "$RUN_DIR/scratch.XXXXXX")" || [ ! -d "$SCRATCH" ]; then SCRATCH=""; PLAN_WHY="could not create a scratch dir under $RUN_DIR"; return 1; fi
  trap cleanup_scratch EXIT
  if ! mkdir -p "$SCRATCH/ssh"; then PLAN_WHY="could not create the scratch ssh dir"; cleanup_scratch; return 1; fi
  for rel in "$BACKUP_DIR/etc/ssh"/* "$BACKUP_DIR/etc/ssh"/.[!.]*; do
    [ -e "$rel" ] || [ -L "$rel" ] || continue
    base="$(basename "$rel")"
    case "$base" in
      ssh_host_*_key) if ! ln -s "$rel" "$SCRATCH/ssh/$base"; then PLAN_WHY="could not link the backed-up host key $base"; cleanup_scratch; return 1; fi ;;
      *) if ! cp -a "$rel" "$SCRATCH/ssh/$base"; then PLAN_WHY="could not copy the backed-up etc/ssh/$base to a scratch dir"; cleanup_scratch; return 1; fi ;;
    esac
  done
  cfg="$SCRATCH/ssh/sshd_config"
  if [ ! -r "$cfg" ]; then PLAN_WHY="backed-up etc/ssh has no sshd_config"; cleanup_scratch; return 1; fi
  # rewrite every /etc/ssh/ path (HostKey, TrustedUserCAKeys, Include, ...) into the scratch copy
  for rel in "$cfg" "$SCRATCH"/ssh/sshd_config.d/*; do
    [ -f "$rel" ] || continue
    if ! sed -i "s#${ETC_ROOT}/ssh/#${SCRATCH}/ssh/#g; s#/etc/ssh/#${SCRATCH}/ssh/#g" "$rel"; then PLAN_WHY="could not rewrite the paths in the scratch copy of $(basename "$rel")"; cleanup_scratch; return 1; fi
  done
  if ! grep -Eq '^[[:space:]]*HostKey[[:space:]]' "$cfg"; then
    for k in "$SCRATCH"/ssh/ssh_host_*_key; do
      [ -f "$k" ] && printf 'HostKey %s\n' "$k" >>"$cfg"
    done
  fi
  ensure_privsep || true
  out="$(ext sshd-t-scratch "$T_SHORT" "$SSHD_BIN" -t -f "$cfg" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then PLAN_WHY="restored /etc/ssh fails sshd -t -f <scratch copy> (rc $rc): $(head -3 <<<"$out" | tr '\n' ' ')"; cleanup_scratch; return 1; fi
  cleanup_scratch
  return 0
}
log_plan() { # logs the plan verdict; returns plan_check's rc
  if plan_check; then log "restore plan valid ($BACKUP_DIR readable, manifest verifies, restored etc/ssh passes sshd -t in a scratch copy)"; return 0; fi
  log "restore plan INVALID: $PLAN_WHY"
  return 1
}

# ---- restore --------------------------------------------------------------------------------------------------------------------------
# 0 when <dst> already equals <src> in content, mode, owner (regular files) or link target (symlinks)
same_entry() { # <src> <dst>
  local s="$1" d="$2"
  [ -e "$d" ] || [ -L "$d" ] || return 1
  if [ -L "$s" ]; then [ -L "$d" ] && [ "$(readlink "$s")" = "$(readlink "$d")" ]; return; fi
  [ -L "$d" ] && return 1
  [ -f "$s" ] && [ -f "$d" ] || return 1
  cmp -s "$s" "$d" && [ "$(stat -c '%a:%u:%g' "$s")" = "$(stat -c '%a:%u:%g' "$d")" ]
}

# Make <dst> carry <src>'s files: each file that differs is copied to a temp name in the SAME directory (cp -a keeps mode and owner) and
# renamed into place, so every file changes atomically and no directory is ever renamed. prune: 0 keep extra files in <dst>,
# 1 delete extra files under sshd_config.d only, 2 delete every extra file (rollback to a snapshot).
sync_tree() { # <src dir> <dst dir> <prune 0|1|2>
  local src="$1" dst="$2" prune="$3" rel s d t n=0 changed=0
  while IFS= read -r -d '' rel; do
    s="$src/$rel"; d="$dst/$rel"
    if [ -d "$s" ] && [ ! -L "$s" ]; then
      if [ ! -d "$d" ]; then
        mkdir -p "$d" || return 1
        chmod --reference="$s" "$d" || return 1
        if [ "$(id -u)" -eq 0 ]; then chown --reference="$s" "$d" || return 1; fi
      fi
      continue
    fi
    same_entry "$s" "$d" && continue
    t="$(dirname "$d")/.osup-restore.$$.$n"
    n=$((n + 1))
    rm -f "$t"
    if ! cp -a --no-target-directory "$s" "$t"; then rm -f "$t"; return 1; fi
    if ! mv -T -f "$t" "$d"; then rm -f "$t"; return 1; fi
    changed=$((changed + 1))
    log "restore: replaced $d"
  done < <(find "$src" -mindepth 1 -printf '%P\0')
  if [ "$prune" -ne 0 ]; then
    while IFS= read -r -d '' rel; do
      if [ "$prune" -eq 1 ]; then case "$rel" in sshd_config.d/*) ;; *) continue ;; esac; fi
      if [ ! -e "$src/$rel" ] && [ ! -L "$src/$rel" ]; then
        rm -f "$dst/$rel" || return 1
        changed=$((changed + 1))
        log "restore: removed $dst/$rel (not in the source copy)"
      fi
    done < <(find "$dst" -mindepth 1 \( -type f -o -type l \) -printf '%P\0')
  fi
  log "restore: $changed file(s) changed under $dst"
}

stop_helper() { # <reason>
  log "ERROR restore FAILED: $1"
  log "ERROR helper STOPPED: no further action on later ticks; writing $STOPPED_FILE (the gate stays red until it is removed)"
  printf '%s %s\n' "$(utc)" "$1" >"$STOPPED_FILE" 2>/dev/null || log "ERROR could not write $STOPPED_FILE (later ticks exit 1 while $RUN_DIR is not writable)"
}

# Restore /etc/ssh per file with a snapshot first; on a failing `sshd -t` roll back from the snapshot. 0 ok, 1 failed (helper stopped).
restore_ssh_inner() {
  local live="$ETC_ROOT/ssh" snap
  snap="$STATE_DIR/ssh-before-restore.$(date -u +%Y%m%dT%H%M%SZ).$$"
  if ! ( umask 077; mkdir -p "$STATE_DIR" ) || ! mkdir -m 0700 "$snap"; then stop_helper "could not create the snapshot dir $snap"; return 1; fi
  if [ ! -d "$live" ] && ! mkdir -m 0755 "$live"; then stop_helper "$live does not exist and cannot be created"; return 1; fi
  if ! cp -a "$live/." "$snap/"; then stop_helper "could not snapshot $live to $snap (nothing was changed)"; return 1; fi
  if ! chmod 0700 "$snap"; then stop_helper "could not chmod $snap to 0700 (it holds private host keys)"; return 1; fi
  log "restore: snapshot of the current $live in $snap"
  if ! sync_tree "$BACKUP_DIR/etc/ssh" "$live" 1; then
    if sync_tree "$snap" "$live" 2; then stop_helper "copying the backed-up etc/ssh failed; $live rolled back from $snap"
    else stop_helper "copying the backed-up etc/ssh failed AND the rollback from $snap failed: inspect $live by hand"; fi
    return 1
  fi
  ensure_privsep || true
  if ! ext sshd-t-after "$T_SHORT" "$SSHD_BIN" -t >/dev/null 2>&1; then
    if sync_tree "$snap" "$live" 2; then stop_helper "sshd -t still fails after the restore; $live rolled back from $snap"
    else stop_helper "sshd -t still fails after the restore AND the rollback from $snap failed: inspect $live by hand"; fi
    return 1
  fi
  log "restore: etc/ssh restored from the backup (previous state kept in $snap)"
}
restore_ssh() {
  local rc=0
  trap '' TERM INT HUP
  restore_ssh_inner || rc=$?
  trap - TERM INT HUP
  return "$rc"
}

# The one ssh unit to restart: ssh.service when it is enabled; ssh.socket only when it is enabled AND ssh.service is not enabled.
# Any other combination or an unknown state: no unit (the caller logs, stops and takes no action).
pick_ssh_unit() {
  local svc sock
  svc="$(unit_enable_state ssh.service)"
  sock="$(unit_enable_state ssh.socket)"
  log "ssh unit choice: ssh.service is $svc, ssh.socket is $sock"
  if [ "$svc" = enabled ]; then printf 'ssh.service'; return 0; fi
  case "$svc" in disabled | absent) ;; *) return 1 ;; esac
  if [ "$sock" = enabled ]; then printf 'ssh.socket'; return 0; fi
  return 1
}

do_restore() { # <fault text>; 0 restored and ssh back, 1 failed (helper stopped)
  local unit rc=0 up=0
  log "FAULT confirmed ($1), nothing busy: restoring /etc/ssh from $BACKUP_DIR (the network config is never restored by this helper)"
  if ! plan_check; then stop_helper "restore plan invalid: $PLAN_WHY"; return 1; fi
  if ! unit="$(pick_ssh_unit)"; then stop_helper "no ssh unit can be chosen safely to restart (no action taken; see the choice line above)"; return 1; fi
  restore_ssh || return 1
  log "restarting $unit (the only unit this helper ever restarts)"
  ext restart-ssh "$T_RESTORE" systemctl restart "$unit" || rc=$?
  if [ "$rc" -ne 0 ]; then stop_helper "systemctl restart $unit failed (rc $rc)"; return 1; fi
  ensure_privsep || true
  for _ in 1 2 3 4 5; do
    if port_open; then up=1; break; fi
    sleep 1
  done
  if [ "$up" -ne 1 ]; then stop_helper "$unit restarted but :$SSH_PORT still does not connect"; return 1; fi
  write_fail_count 0 || true
  log "restore done: $unit restarted and :$SSH_PORT connects"
}

# ---- tick ---------------------------------------------------------------------------------------------------------------------------------
check_stale_marker() {
  local mt age rc=0
  [ -e "$OK_MARKER" ] || return 0
  mt="$(stat -c %Y "$OK_MARKER" 2>/dev/null || echo 0)"; age=$(( $(now) - mt ))
  [ "$age" -gt "$STALE_AFTER" ] || return 0
  osup_units_active || rc=$?
  case "$rc" in
    1) log "WARNING run ended without finish: $OK_MARKER is ${age}s old and no osup-* unit is active (warning only, no action)" ;;
    0) ;;
    *) log "WARNING $OK_MARKER is ${age}s old but the osup-* unit state is unknown (warning only, no action)" ;;
  esac
}

cmd_tick() {
  local dry=0 t0 rc
  while [ "$#" -gt 0 ]; do
    case "$1" in --dry-run) dry=1 ;; *) err "unknown argument: $1"; return 2 ;; esac
    shift
  done
  need_root tick || return 1
  STATE_FILE="$RUN_DIR/deadman-$([ "$dry" -eq 1 ] && echo dry || echo live).state"
  GUARD_FILE="$RUN_DIR/deadman-$([ "$dry" -eq 1 ] && echo dry || echo live).guards"
  mkdir -p "$LOG_DIR" "$RUN_DIR" || true
  if [ ! -d "$RUN_DIR" ] || [ ! -w "$RUN_DIR" ]; then
    log "ERROR $RUN_DIR is not a writable directory: the stop file and the failure counter cannot be kept, so no tick may act (exit 1)"
    return 1
  fi
  t0="$(date +%s)"
  log "tick start mode=$([ "$dry" -eq 1 ] && echo dry-run || echo live)"
  rc=0
  tick_body "$dry" || rc=$?
  log "tick end rc=$rc duration=$(( $(date +%s) - t0 ))s"
  return "$rc"
}

tick_body() { # <dry 0|1>
  local dry="$1" faults=() sshd_rc=0 out count fault_text="" busy=0
  if [ -e "$STOPPED_FILE" ]; then
    log "helper is STOPPED ($(head -1 "$STOPPED_FILE" 2>/dev/null || true)): no-op (remove $STOPPED_FILE after fixing the cause)"
    return 0
  fi
  ensure_privsep || true
  check_stale_marker
  # observe: sshd -t and the local connect
  out="$(ext sshd-t "$T_SHORT" "$SSHD_BIN" -t 2>&1)" || sshd_rc=$?
  classify_sshd_t "$sshd_rc" "$out"
  count="$(read_fail_count)"
  if port_open; then count=0; log "state: :$SSH_PORT connects"
  else count=$((count + 1)); log "state: :$SSH_PORT connect FAILED (consecutive failures: $count of $FAIL_LIMIT)"; fi
  write_fail_count "$count" || true
  case "$SSHD_STATE" in
    ok) log "state: sshd -t rc 0" ;;
    inconclusive) log "state: sshd -t INCONCLUSIVE (rc $sshd_rc: ${SSHD_TEXT:-no message}): not a fault, no action, no counter change" ;;
    *) faults+=("sshd -t failed rc $sshd_rc: $SSHD_TEXT") ;;
  esac
  log "counters: connect_failures=$count/$FAIL_LIMIT sshd_t=$SSHD_STATE"
  if [ "$count" -ge "$FAIL_LIMIT" ]; then faults+=(":$SSH_PORT connect failed on $count consecutive ticks"); fi
  # the guards: anything busy or unknown explains a fault; never act then. EVERY tick (dry and live) evaluates them, logs the
  # state and records it in the guard file, so a helper that is permanently inert is visible to the gate and `status`.
  guards_idle || busy=1
  if [ "$busy" -eq 1 ]; then log "guards: busy: ${GUARD_MSG}(a fault now would be no action)"; else log "guards: idle (no dpkg/apt process, no osup unit, no dpkg lock holder, dpkg --audit clean)"; fi
  record_guards "$busy" || log "WARNING could not write $GUARD_FILE (the gate treats a missing guard file as red while the live timer is active)"
  if [ "${#faults[@]}" -eq 0 ]; then
    log "no fault (connect failures: $count/$FAIL_LIMIT, sshd -t: $SSHD_STATE)"
    [ "$dry" -eq 1 ] && { log_plan || true; }
    return 0
  fi
  fault_text="$(printf '%s; ' "${faults[@]}")"
  log "fault observed: $fault_text"
  if [ "$busy" -eq 1 ]; then
    log "no action: ${GUARD_MSG}"
    [ "$dry" -eq 1 ] && { log_plan || true; }
    return 0
  fi
  if [ "$dry" -eq 1 ]; then
    log "DRY-RUN: would restore etc/ssh (only) and restart one ssh unit; nothing done"
    log_plan || true
    return 0
  fi
  do_restore "$fault_text" || return 1
}

# ---- arm / disarm -----------------------------------------------------------------------------------------------------------------------
valid_mode() { [ "${1:-}" = dry ] || [ "${1:-}" = live ]; }

cmd_arm() {
  local mode="${1:-}" unit other out rc=0 exec_now args=()
  [ "$#" -eq 1 ] && valid_mode "$mode" || { err "usage: arm <dry|live>"; return 2; }
  need_root arm || return 1
  unit="osup-deadman-$mode"
  other="osup-deadman-dry"; [ "$mode" = dry ] && other="osup-deadman-live"
  STATE_FILE="$RUN_DIR/deadman-$mode.state"
  mkdir -p "$LOG_DIR" "$RUN_DIR" || true
  if [ ! -d "$RUN_DIR" ] || [ ! -w "$RUN_DIR" ]; then err "refusing: $RUN_DIR is not a writable directory"; return 1; fi
  if [ ! -x "$INSTALLED" ]; then err "refusing: $INSTALLED is not installed and executable"; return 1; fi
  if [ -e "$STOPPED_FILE" ]; then err "refusing: the helper is STOPPED after a failed restore ($STOPPED_FILE: $(head -1 "$STOPPED_FILE" 2>/dev/null || true)); inspect $LOG_FILE, fix the cause and remove that file first"; return 1; fi
  if unit_active "$other.timer" || unit_active "$other.service"; then
    err "refusing: arm $mode while $other is active (disarm ${other#osup-deadman-} first: the two modes must never run together)"
    return 1
  fi
  if unit_active "$unit.timer"; then
    exec_now="$(ext show-exec "$T_SHORT" systemctl show -p ExecStart --value "$unit.service" 2>/dev/null || true)"
    if [ -z "$exec_now" ] || { [ "$mode" = dry ] && [[ "$exec_now" != *--dry-run* ]]; } || { [ "$mode" = live ] && [[ "$exec_now" == *--dry-run* ]]; }; then
      err "refusing: $unit.timer is active but its ExecStart does not match mode $mode (disarm $mode and arm it again): '$exec_now'"
      return 1
    fi
    log "arm $mode: $unit.timer is already active with a matching ExecStart: nothing to do"
    return 0
  fi
  if unit_loaded "$unit.service" || unit_loaded "$unit.timer"; then
    ext reset-failed "$T_SHORT" systemctl reset-failed "$unit.service" "$unit.timer" >/dev/null 2>&1 || true
    if unit_loaded "$unit.service" || unit_loaded "$unit.timer"; then
      err "refusing: a transient unit named $unit already exists (loaded, but its timer is not active): run 'osup-deadman.sh disarm $mode', then arm again"
      return 1
    fi
  fi
  if [ "$mode" = live ]; then
    # an immediate guard evaluation must say idle: a live helper that every tick calls busy would be armed but inert
    if ! guards_idle; then
      err "refusing: arm live while the guards say busy (the live helper would be inert): ${GUARD_MSG}clear that (for example stop unattended-upgrades, install psmisc) and arm again"
      return 1
    fi
  fi
  write_fail_count 0 || { err "cannot write $STATE_FILE"; return 1; }
  args=(systemd-run "--unit=$unit" "--description=osup dead-man helper ($mode)" --on-boot=1 --on-unit-active=60 --timer-property=AccuracySec=1s
        --property=OOMScoreAdjust=-900 -- "$INSTALLED" tick)
  [ "$mode" = dry ] && args+=(--dry-run)
  out="$(ext systemd-run "$T_SHORT" "${args[@]}" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then err "systemd-run failed to start $unit (rc $rc): $(head -3 <<<"$out" | tr '\n' ' ')"; return 1; fi
  if ! unit_active "$unit.timer"; then err "$unit.timer is not active after systemd-run"; return 1; fi
  log "armed $mode: $unit.timer active (first tick now, then every 60 s): ${args[*]}"
}

cmd_disarm() {
  local mode="${1:-}" unit rc=0
  [ "$#" -eq 1 ] && valid_mode "$mode" || { err "usage: disarm <dry|live>"; return 2; }
  need_root disarm || return 1
  unit="osup-deadman-$mode"
  mkdir -p "$LOG_DIR" || true
  ext stop "$T_SHORT" systemctl stop "$unit.timer" "$unit.service" >/dev/null 2>&1 || rc=$?
  ext reset-failed "$T_SHORT" systemctl reset-failed "$unit.service" "$unit.timer" >/dev/null 2>&1 || true
  if unit_active "$unit.timer"; then err "$unit.timer is still active after stop (rc $rc)"; return 1; fi
  log "disarmed $mode: $unit.timer stopped"
}

usage() { sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

main() {
  local cmd="${1:-}" rc=0
  case "$cmd" in
    "" | -h | --help | help) usage; [ -n "$cmd" ] && exit 0; exit 2 ;;
  esac
  shift
  case "$cmd" in
    tick | arm | disarm) "cmd_$cmd" "$@" || rc=$?; exit "$rc" ;;
    *) err "unknown subcommand: $cmd"; usage >&2; exit 2 ;;
  esac
}

# Last line on purpose: under `bash -s` the whole script is parsed before any command can read stdin.
main "$@"
