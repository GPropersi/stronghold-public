#!/usr/bin/env bash
# host-mint-convert.sh — remote, gated Linux Mint 22 -> plain Ubuntu 24.04 conversion tool for giovanni-mbookair
#
# Plan: plans/stronghold/open/mbookair-ubuntu-conversion (Design contracts: "Tool and conventions", "Subcommands",
# "State files", "Gate checks"). The check/result engine (chk, RES, gate_summary, epoch_age_ok, ext, log, phase_start/end) and
# the OSUP_* -> M2U_* env-seam guard mirror .claude/scripts/host-os-upgrade.sh (the pdxrpi0 Debian upgrade runner).
# Step 2: the read-only half (gate, status, blocks). Step 3: gate-root, backup, image (+ the Claude-run pull-image). Steps 4-5: the rest.
# The gate fails closed: every missing, unreadable or unparsable input is red, and it reads only world-readable files
# (/var/log/m2u/*, /run/m2u/lanwatch.state, /etc, /sys), never /var/lib/m2u or /var/backups/m2u (root 0700).
#
# Usage (read-only, streamed over path A):  tailscale ssh owner@giovanni-mbookair bash -s -- gate --expect pre < this script
#        make host-mint-convert HOST=giovanni-mbookair ARGS="gate --expect pre"   (does the above; HOST goes through the allowlist)
#   gate --expect pre|a-window|a-post|b-window|b-post|c-window|c-post [--rehearsal]
#                          non-root go/no-go gate; prints PASS/FAIL/SKIP <id> <msg>; rc 1 on any FAIL; --rehearsal skips only the
#                          dagger ids (default-route containers tailscaled wl-dkms guard-tailscale ifaces lanwatch)
#   status                 unit states, result files, stamp ages and reboot counts (from the guard.state mirror), guard/watch state (always rc 0)
#   blocks <sub> [args]    print the exact user-run commands (path A and path B) for a root subcommand; never connects
#   table-args <host>      print "<ssh-dest> <transport>" from the host allowlist; an unknown host exits 2
#   _lists                 print the data blocks (holds, purge, downgrade, protected names) for the tests
#   gate-root --expect <phase>    (root, user-run) sshd/efi/boot-hash/saved_entry/dpkg/storage checks; writes gate-root.result atomically
#   backup [--again]              (root, user-run) one-time baseline tree + MANIFEST.sha256 + baseline.sha256 + the window holds
#   image --dev <disk>            (root, user-run) starts the m2u-image unit: the disk streamed in 8 GiB chunks through /run/m2u/image.fifo
#   pull-image [host] [--date D]  the Claude-run half of image: pulls the chunks over path A and checks them against image.result
#   verify-image [--date D]       Claude-run, local only, read-only: the same acceptance checks on an already-pulled dir and its image.result
#   prepare a|b [--rehearsal], run a|b [--rehearsal], restore-sources [--abandon], finish [--rehearsal]   (root, user-run) the stage A/B conversion half (stamp-gated; run starts the m2u-run-<s> unit)
#   bootprep [--refresh]          (root, user-run) boot-path hardening: GRUB_DEFAULT=saved, panic=30, the m2u-known-good entry, the /boot hash baseline;
#                                 first it stops and masks Mint's ubuntu-system-adjustments.service (its start/stop rewrite grub.cfg; Stage B purges it)
#   guard arm|observe --iface <n>[,<n>] [--no-tailscale] | guard disarm   (root, user-run) the m2u-guard timer (guard-tick is its body)
#   watch on|off                  (root, user-run) the m2u-watch timer and tmpfiles entry (watch-tick is its body)
#   adopt-initramfs [--rehearsal], confirm-boot (root, user-run) stage C: boot the regenerated initramfs once, then make it the saved default
#   retry-normal [--rehearsal]    (root, user-run) only on a known-good fallback boot with stage c armed: grub-reboot to the normal entry for one boot
#                                 (saved_entry stays m2u-known-good; never reboots by itself)
#   --rehearsal (prepare, run, finish, adopt-initramfs, retry-normal): VM rehearsal only. It is NOT a dry run: every action still happens; it only makes the child
#                                 gate skip the VM-only (dagger) ids. The result file records rehearsal=yes. Never use it on the real host.
# State-file formats the gate reads (writers: Steps 3-5):
#   guard.state / lanwatch.state / gate-root.result: see the plan's "State files" table.
#   baseline.sha256: sha256sum lines "<sha256>  <name>" for name in 60-arp-same-subnet.conf 50-key-only.conf logind.conf fstab,
#                    plus one "failed-ok=<unit>" line per unit of failed-ok.txt.
# Env overrides (tests only): M2U_LOG_DIR M2U_RUN_DIR M2U_ETC M2U_OS_RELEASE M2U_SYS_NET M2U_DAEMON_JSON M2U_NOW M2U_EUID
#   M2U_REAL_UID M2U_GRUB_PURGE_NAMES M2U_STATE_DIR M2U_BACKUP_DIR M2U_BOOT M2U_ESP M2U_PROC_CMDLINE M2U_KEYRINGS M2U_EXT_STATES
#   M2U_DPKG_LOCK M2U_DEV_MAPPER M2U_DEV_DIR M2U_INSTALLED M2U_IMAGE_BS M2U_IMAGE_CHUNK_BLOCKS M2U_IMAGE_READER_TIMEOUT M2U_IMAGE_ACK_TIMEOUT
#   M2U_IMAGE_XFER_MAX M2U_BACKUP_ROOT M2U_MIN_SLACK M2U_PULL_TIMEOUT M2U_POLICY_RC_D M2U_DPKG_STATUS M2U_FAIL_AFTER M2U_SYSTEMD_DIR M2U_WEBHOOK_FILE M2U_T_PROBE M2U_JOURNAL_DIR
#   M2U_DEV_WATCHDOG M2U_BOOT_ID_FILE M2U_LOADAVG M2U_MODULES_DIR M2U_WATCH_MAX_BYTES M2U_SBIN_DIRS M2U_MINT_ADJ_FILE. They are honoured only with M2U_TEST=1; any other M2U_* variable without it makes every
#   subcommand refuse with rc 2 (M2U_TSSH, M2U_HOST and M2U_ARGS are the make target's own inputs and are always allowed).
# Exit: 0 ok/green | 1 red, refused or failed | 2 usage, unknown host or refused environment

set -euo pipefail
export LC_ALL=C

# ---- allowlist: HOST -> "ssh-dest transport" (an unknown host exits 2) --------------------------------------------------
host_lookup() {
  case "$1" in
    giovanni-mbookair) printf 'owner@giovanni-mbookair tailscale' ;;
    *) return 1 ;;
  esac
}
EXPECTED_HOSTNAME="giovanni-mbookair"
PATHB_VIA="gowner@pdxrpi0"

# ---- env override guard: M2U_* overrides are for the tests only and need M2U_TEST=1 ------------------------------------------
if [ "${M2U_TEST:-}" != 1 ]; then
  _m2u_stray="$(compgen -e | grep -E '^M2U_' | grep -vxE 'M2U_TEST|M2U_TSSH|M2U_HOST|M2U_ARGS' | tr '\n' ' ' || true)"
  if [ -n "$_m2u_stray" ]; then
    printf 'host-mint-convert: refusing: test-only override variable(s) set without M2U_TEST=1: %s\n' "$_m2u_stray" >&2
    exit 2
  fi
  unset _m2u_stray
elif [ "${M2U_REAL_UID:-$(id -u)}" -eq 0 ] && [ -z "${M2U_EUID:-}" ]; then
  # M2U_TEST=1 redirects every path; as a real root it would still act on the real host, so tests must inject a non-root uid
  printf 'host-mint-convert: refusing: M2U_TEST=1 as a real root user needs M2U_EUID injected (M2U_REAL_UID is a test-only override)\n' >&2
  exit 2
fi

# ---- PATH: sbin tools (dkms, blockdev, update-grub, netplan, ...) must resolve however PATH arrives ----------------------------
# A tailscale ssh session as the non-root user gets /usr/local/bin:/usr/bin:/bin:/usr/local/games:/usr/games, so a bare `dkms` is
# "command not found". The sbin dirs are APPENDED when missing (never prepended or overwritten): a stub or a caller's earlier PATH
# entry keeps precedence, so the tests' stubs stay honest. The tests point M2U_SBIN_DIRS at a fake sbin dir.
M2U_SBIN_DEFAULT="/usr/local/sbin:/usr/sbin:/sbin"
if [ "${M2U_TEST:-}" = 1 ] && [ -n "${M2U_SBIN_DIRS:-}" ]; then M2U_SBIN_DEFAULT="$M2U_SBIN_DIRS"; fi
IFS=: read -r -a _m2u_sbin <<<"$M2U_SBIN_DEFAULT"
for _m2u_d in "${_m2u_sbin[@]}"; do
  case ":${PATH:-}:" in *":$_m2u_d:"*) ;; *) PATH="${PATH:+$PATH:}$_m2u_d" ;; esac
done
export PATH
unset _m2u_sbin _m2u_d M2U_SBIN_DEFAULT

# ---- paths (the host layout; env overrides exist for the tests) --------------------------------------------------------------
INSTALLED="${M2U_INSTALLED:-/usr/local/sbin/host-mint-convert.sh}"
LOG_DIR="${M2U_LOG_DIR:-/var/log/m2u}"
RUN_DIR="${M2U_RUN_DIR:-/run/m2u}"
# root-only state (0700): only the root subcommands (gate-root, backup, image, ...) may touch these two, never gate/status
STATE_DIR="${M2U_STATE_DIR:-/var/lib/m2u}"
BACKUP_DIR="${M2U_BACKUP_DIR:-/var/backups/m2u}"
BOOT="${M2U_BOOT:-/boot}"
ESP="${M2U_ESP:-/boot/efi}"
PROC_CMDLINE="${M2U_PROC_CMDLINE:-/proc/cmdline}"
KEYRINGS="${M2U_KEYRINGS:-/usr/share/keyrings}"
EXT_STATES="${M2U_EXT_STATES:-/var/lib/apt/extended_states}"
DPKG_LOCK="${M2U_DPKG_LOCK:-/var/lib/dpkg/lock-frontend}"
DEV_MAPPER="${M2U_DEV_MAPPER:-/dev/mapper}"
DEV_DIR="${M2U_DEV_DIR:-/dev}"
IMAGE_BS="${M2U_IMAGE_BS:-4194304}"                    # dd block size (4 MiB)
IMAGE_BLOCKS="${M2U_IMAGE_CHUNK_BLOCKS:-2048}"         # blocks per chunk: 2048 x 4 MiB = 8 GiB
IMAGE_READER_TIMEOUT="${M2U_IMAGE_READER_TIMEOUT:-600}"  # no reader for this long: the chunk is given up
IMAGE_ACK_TIMEOUT="${M2U_IMAGE_ACK_TIMEOUT:-600}"
IMAGE_XFER_MAX="${M2U_IMAGE_XFER_MAX:-7200}"           # ceiling for dd of one chunk (a stalled reader cannot hold it forever)
IMAGE_ATTEMPTS=3
ETC="${M2U_ETC:-/etc}"
F_OS_RELEASE="${M2U_OS_RELEASE:-/etc/os-release}"
SYS_NET="${M2U_SYS_NET:-/sys/class/net}"
F_DAEMON_JSON="${M2U_DAEMON_JSON:-$ETC/docker/daemon.json}"
F_GUARD_STATE="$LOG_DIR/guard.state"
F_BASELINE="$LOG_DIR/baseline.sha256"
F_GATE_ROOT="$LOG_DIR/gate-root.result"
F_BOOTPREP="$LOG_DIR/bootprep.result"
F_IMAGE_RESULT="$LOG_DIR/image.result"
F_LANWATCH="$RUN_DIR/lanwatch.state"
T_SHORT=30
KILL_GRACE="${M2U_KILL_GRACE:-10}"                     # seconds between a timeout's SIGTERM and its SIGKILL
T_UU_DRYRUN="${M2U_T_UU_DRYRUN:-900}"                  # finish's unattended-upgrade dry run: CPU-bound python-apt, slow with many pending updates
MAX_ROOT_RESULT_AGE=300
MAX_LANWATCH_AGE=150
MAX_GUARD_EPOCH_AGE=360   # the 2 min tick plus the OnBootSec=3min first tick: 6 min is green, 7 min red
LADDER_WINDOW=1800        # a ladder action in the last 30 min is red
MIN_FREE_BYTES=$((5 * 1024 * 1024 * 1024))

# ---- data blocks (exact names from the Step 1 inventory; never globs) ---------------------------------------------------------
# Base hold set: expected at c-post only (and part of the window set).
HOLD_BASE=(docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin curl ca-certificates nginx nginx-common tailscale)
# Kernel and boot packages frozen in the window. intel-microcode is included on purpose (Step 1 left the decision to Step 2):
# its preinst.d hook runs on kernel installs and its postinst rebuilds the initramfs, so holding it keeps stage A off /boot.
HOLD_KERNEL=(
  broadcom-sta-dkms grub-common grub-efi-amd64-bin grub-efi-amd64-signed grub-gfxpayload-lists grub-pc grub-pc-bin
  grub2-common initramfs-tools initramfs-tools-bin initramfs-tools-core intel-microcode linux-firmware linux-generic
  linux-headers-6.8.0-38 linux-headers-6.8.0-38-generic linux-headers-6.8.0-50 linux-headers-6.8.0-50-generic
  linux-headers-generic linux-image-6.8.0-38-generic linux-image-6.8.0-50-generic linux-image-generic
  linux-modules-6.8.0-38-generic linux-modules-6.8.0-50-generic linux-modules-extra-6.8.0-38-generic
  linux-modules-extra-6.8.0-50-generic shim-signed
)
# Protected names: any simulated Remv or Purg of one is red (Step 4); every window hold and linux-image-$(uname -r) join them at run time.
M2U_PROTECTED=(network-manager openssh-server openssh-sftp-server sudo systemd systemd-sysv udev dbus cron iproute2 iputils-ping psmisc wpasupplicant efibootmgr dkms)
# Mint builds with an Ubuntu counterpart, minimal: the desktop ones are purged one stage later (Step 1 recommendation).
M2U_DOWNGRADE=(base-files)
# Stage B downgrades (Step 9 finding 31): Mint builds of Ubuntu-named packages that stay installed (software-properties-common needs the
# packagekit trio, timeshift needs libxapp1, ...). They go to the highest Ubuntu archive version inside the stage-B purge transaction; the
# set is explicit, only the versions are resolved at prepare b from apt-cache policy.
M2U_DOWNGRADE_B=(
  packagekit gir1.2-packagekitglib-1.0 libpackagekit-glib2-18 gnome-online-accounts-gtk timeshift zenity zenity-common
  libxapp1 gir1.2-xapp-1.0 xapps-common python3-xapp xdg-desktop-portal-xapp
)
# b-post origin-local: the only local-only installed packages allowed by exact name (third-party cloudflared, and the Ubuntu linux-tools
# of the held kernel, whose installed build is in no index). Everything else local-only stays red.
M2U_KERNEL_VER=6.8.0-50
M2U_ORIGIN_LOCAL_OK=(cloudflared "linux-tools-$M2U_KERNEL_VER" "linux-tools-$M2U_KERNEL_VER-generic")
M2U_INSTALL_SET=(ubuntu-server ubuntu-release-upgrader-core)
# No grub-theme*/mint-grub* package is installed on the host (Step 1), so the list is empty; the tests inject names with M2U_GRUB_PURGE_NAMES.
M2U_GRUB_PURGE=()
if [ "${M2U_TEST:-}" = 1 ] && [ -n "${M2U_GRUB_PURGE_NAMES:-}" ]; then read -r -a M2U_GRUB_PURGE <<<"$M2U_GRUB_PURGE_NAMES"; fi
# Stage B purge: the `Purg` lines of tests/fixtures/m2u-real-noble-purge-sim.txt (164 names minus packagekit, gir1.2-packagekitglib-1.0, libpackagekit-glib2-18, which software-properties-common needs: Step 9 finding 29). Step 4 decides on ubuntu-system-adjustments.
# Step 9 finding 31 added the last 28 names (the Mint-only desktop apps and libraries no Ubuntu archive offers: xed, xreader, pix, warpinator, ...).
M2U_PURGE=(
  aptdaemon aptdaemon-data apturl apturl-common blueman caja caja-admin caja-common caja-extensions-common
  caja-open-terminal caja-sendto caja-wallpaper celluloid cinnamon-desktop-data engrampa firefox
  firefox-locale-en gdebi gdebi-core gir1.2-caja-2.0 gir1.2-matedesktop-2.0 gir1.2-matemenu-2.0
  gir1.2-matepanelapplet-4.0 gir1.2-nma-1.0 gir1.2-xviewer-3.0 gnome-calculator
  gnome-system-tools gstreamer1.0-packagekit libcaja-extension1 libcinnamon-desktop4 liblightdm-gobject-1-0
  libmarco-private2 libmate-desktop-2-17t64 libmatedict6 libmatekbd4 libmatekbd-common libmate-menu2
  libmatemixer0 libmatemixer-common libmate-panel-applet-4-1 libmate-sensors-applet-plugin0 libmate-slab0t64
  libmateweather1t64 libmateweather-common libmate-window-settings1t64 libnma0 libnma-common libnma-gtk4-0
  lightdm lightdm-settings linuxmint-keyring marco marco-common mate-applets
  mate-applets-common mate-control-center mate-control-center-common mate-desktop mate-desktop-common
  mate-icon-theme mate-indicator-applet mate-indicator-applet-common mate-media mate-media-common mate-menus
  mate-notification-daemon mate-notification-daemon-common mate-panel mate-panel-common mate-polkit
  mate-polkit-common mate-power-manager mate-power-manager-common mate-screensaver mate-screensaver-common
  mate-sensors-applet mate-sensors-applet-common mate-session-manager mate-settings-daemon
  mate-settings-daemon-common mate-system-monitor mate-system-monitor-common mate-terminal mate-terminal-common
  mate-user-guide mate-utils mate-utils-common mint-artwork mint-backgrounds-wilma mintbackup mintchat
  mint-common mint-cursor-themes mintdesktop mintdrivers mint-info-mate mintinstall mint-l-icons mintlocale
  mint-l-theme mintmenu mint-meta-core mint-meta-mate mint-mirrors mintreport mintsources mintstick mintsystem
  mint-themes mint-translations mintupdate mint-upgrade-info mintwelcome mint-x-icons mint-y-icons mozo
  network-manager-gnome network-manager-openvpn-gnome network-manager-pptp-gnome onboard onboard-common
  packagekit-tools python3-aptdaemon python3-aptdaemon.gtk3widgets python3-caja python3-repolib
  python-caja-common simple-scan slick-greeter synaptic system-config-printer thunderbird thunderbird-locale-en
  transmission-common transmission-gtk ubuntu-system-adjustments x11-xserver-utils xorg xorg-docs-core
  xserver-common xserver-xephyr xserver-xorg xserver-xorg-core xserver-xorg-input-all xserver-xorg-input-libinput
  xserver-xorg-input-wacom xserver-xorg-legacy xserver-xorg-video-all xserver-xorg-video-amdgpu
  xserver-xorg-video-ati xserver-xorg-video-fbdev xserver-xorg-video-intel xserver-xorg-video-nouveau
  xserver-xorg-video-qxl xserver-xorg-video-radeon xserver-xorg-video-vesa xserver-xorg-video-vmware xviewer
  xviewer-dbg xviewer-plugins xwayland
  bulky circle-flags-svg folder-color-switcher hypnotix iso-flag-png nvidia-prime-applet pix pix-data pix-dbg
  rhythmbox-plugin-tray-icon sticky thingy warpinator webapp-manager xapp-appimage-thumbnailer xapp-epub-thumbnailer
  xapp-jxl-thumbnailer xapp-mp3-thumbnailer xapp-raw-thumbnailer xapp-thumbnailers-common xed xed-common xed-dbg
  libxreaderdocument3 libxreaderview3 xreader xreader-common xreader-dbg
)
APP_CONTAINERS=(app-dev-workflow app-dev-flask app-dev-postgres app-dev-redis-metrics app-dev-redis)
CLOUDFLARED_PREFIX="platform-cloudflared-"   # blue/green: the container name carries a colour suffix
ROOT_SUBS=(gate-root backup image bootprep guard watch prepare run adopt-initramfs confirm-boot retry-normal restore-sources finish)
PHASES=(pre a-window a-post b-window b-post c-window c-post)
# The dagger ids --rehearsal skips (a test pins this list).
REHEARSAL_SKIP=(default-route containers tailscaled wl-dkms guard-tailscale ifaces lanwatch)

# ---- output + logging ---------------------------------------------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }
err() { printf 'host-mint-convert: %s\n' "$*" >&2; }
now() { printf '%s' "${M2U_NOW:-$(date +%s)}"; }
utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# Timestamped (UTC) line to stderr and, when the log dir is writable (root only), to $LOG_DIR/host-mint-convert.log.
log() {
  local line
  line="$(utc) host-mint-convert[$$] $*"
  printf '%s\n' "$line" >&2 || true
  if [ -d "$LOG_DIR" ] && [ -w "$LOG_DIR" ]; then printf '%s\n' "$line" >>"$LOG_DIR/host-mint-convert.log" 2>/dev/null || true; fi
}
PH_NAME=""
PH_T0=0
phase_start() { PH_NAME="$1"; PH_T0="$(date +%s)"; log "phase=$1 start"; }
phase_end() { log "phase=$PH_NAME end rc=$1 duration=$(( $(date +%s) - PH_T0 ))s"; }

# Every external call gets a timeout so a hang names its step (rc 124 is logged with the step name).
# fd 9 is busy.lock (take_busy_lock): no child is meant to inherit it, so ext closes it for every child. Without this the
# child gate's pvs/vgs print "File descriptor 9 leaked" and the storage check reads that as red (Step 10 finding 35); the
# m2u-run-<s> unit takes its own lock, systemd-run hands nothing over. Closing an fd that is not open is a no-op.
# On a terminal the child gets </dev/null (Step 15 finding 64, stronghold #52): timeout (without --foreground) runs the child in a new
# background process group, so apt-get/dpkg's tcsetattr on a tty stdin raised SIGTTOU and they stopped until the 1800 s bound. Not
# --foreground: it stops timeout killing grandchildren, which the -k bound below relies on. A piped stdin (cmd | ext ...) is left alone.
ext() {
  local step="$1" secs="$2" rc=0
  shift 2
  # -k: a child that ignores or defers SIGTERM (unattended-upgrade's python-apt loop took 19 min to notice it, Step 10 finding 49)
  # is SIGKILLed after the grace, so the bound is real. rc 124 = stopped by TERM, 137 = needed the KILL.
  if [ -t 0 ]; then
    timeout -k "$KILL_GRACE" "$secs" "$@" 9>&- </dev/null || rc=$?
  else
    timeout -k "$KILL_GRACE" "$secs" "$@" 9>&- || rc=$?
  fi
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then log "TIMEOUT step=$step after ${secs}s (rc=$rc): $*"; fi
  return "$rc"
}

# The one dpkg lock probe. dpkg takes an fcntl (POSIX) write lock on the lock file; util-linux flock(1) only learned --fcntl in 2.41
# and the laptop has 2.39, so the probe is a python3 shared lockf(LOCK_NB) on a read-only fd (python3 is part of Mint/Ubuntu).
# Exit codes of the child: 0 = lock taken (free), 77 = EAGAIN/EACCES (held); every other rc (missing python3, timeout 124, a
# traceback rc 1, an unreadable file) is a probe error and never reads as free or as held.
DPKG_PROBE_PY='import errno, fcntl, os, sys
rc = 3
fd = None
try:
    fd = os.open(sys.argv[1], os.O_RDONLY)
    fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    rc = 0
except OSError as e:
    rc = 77 if fd is not None and e.errno in (errno.EAGAIN, errno.EACCES) else 3
except BaseException:
    rc = 3
sys.exit(rc)'
DPKG_PROBE_WHY=""
dpkg_lock_probe() { # <timeout secs>: rc 0 = free, 1 = held, 2 = probe error (DPKG_PROBE_WHY says why); never "free" without a successful probe
  local rc=0
  DPKG_PROBE_WHY=""
  ext flock-dpkg "$1" python3 -I -c "$DPKG_PROBE_PY" "$DPKG_LOCK" 2>/dev/null || rc=$?
  case "$rc" in
    0) return 0 ;;
    77) return 1 ;;
    *) DPKG_PROBE_WHY="python3 lock probe on $DPKG_LOCK failed rc=$rc"; return 2 ;;
  esac
}

in_list() { local needle="$1" x; shift; for x in "$@"; do [ "$x" = "$needle" ] && return 0; done; return 1; }
join_by() { local sep="$1"; shift; local out="" x; for x in "$@"; do out="${out:+$out$sep}$x"; done; printf '%s' "$out"; }
phase_index() { local i; for i in "${!PHASES[@]}"; do [ "${PHASES[$i]}" = "$1" ] && { printf '%s' "$i"; return 0; }; done; return 1; }

epoch_age_ok() { # <epoch> <max age> -> 0 when 0 <= age <= max (a future time beyond 60 s is not fresh)
  local e="$1" max="$2" age
  [[ "$e" =~ ^[0-9]+$ ]] || return 1
  age=$(( $(now) - e ))
  [ "$age" -ge -60 ] && [ "$age" -le "$max" ]
}
epoch_age() { # <epoch> -> seconds since, or "?" for a non-epoch
  [[ "$1" =~ ^[0-9]+$ ]] || { printf '?'; return 0; }
  printf '%s' "$(( $(now) - $1 ))"
}

# ---- gate engine --------------------------------------------------------------------------------------------------------------
RES=()          # "PASS|id|msg" / "FAIL|id|msg" / "SKIP|id|msg"
REHEARSAL=0
STEP_REHEARSAL=0 # prepare|run a|b --rehearsal: only run_gate reads it (the child gate then gets --rehearsal); the parent's own checks never skip
EXPECT=""
EXPECT_IDX=0
chk() { # <id> <0 = pass> <msg>   (a message is one line: a newline in it could forge a result line)
  local m="${3//[$'\n\r']/ }"
  if [ "$2" -eq 0 ]; then RES+=("PASS|$1|$m"); else RES+=("FAIL|$1|$m"); fi
}
skip() { RES+=("SKIP|$1|${2//[$'\n\r']/ }"); }
dag() { # <dagger id>: rc 0 = run the check; under --rehearsal the id is SKIPped and rc 1
  if [ "$REHEARSAL" -eq 1 ]; then skip "$1" "skipped by --rehearsal"; return 1; fi
  return 0
}
res_has_fail() { local r; for r in "${RES[@]}"; do [[ "$r" == FAIL\|* ]] && return 0; done; return 1; }
res_failed_ids() { local r rest; for r in "${RES[@]}"; do case "$r" in FAIL\|*) rest="${r#FAIL|}"; printf '%s\n' "${rest%%|*}" ;; esac; done; }
res_print() {
  local r kind rest id msg
  for r in "${RES[@]}"; do
    kind="${r%%|*}"; rest="${r#*|}"; id="${rest%%|*}"; msg="${rest#*|}"
    printf '%s %s %s\n' "$kind" "$id" "$msg"
  done
}
gate_summary() { # <label>
  local ids
  res_print
  if res_has_fail; then
    ids="$(res_failed_ids | tr '\n' ' ')"
    printf 'GATE RED expect=%s failed: %s\n' "$EXPECT" "$ids"
    log "gate $1 expect=$EXPECT verdict=RED failed: $ids"
    return 1
  fi
  printf 'GATE GREEN expect=%s\n' "$EXPECT"
  log "gate $1 expect=$EXPECT verdict=GREEN"
}

# key=value state file -> associative array; rc 0 ok, 1 missing/unreadable, 2 unparsable
kv_load() { # <file> <assoc array name>
  local f="$1" line content
  local -n _kv="$2"
  _kv=()
  [ -r "$f" ] || return 1
  content="$(cat "$f" 2>/dev/null)" || return 1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    [[ "$line" =~ ^([a-z_0-9]+)=([^[:space:]]*)$ ]] || return 2
    _kv["${BASH_REMATCH[1]}"]="${BASH_REMATCH[2]}"
  done <<<"$content"
}

unit_state() { ext is-active "$T_SHORT" systemctl is-active "$1" 2>/dev/null || true; }
os_val() { sed -n "s/^$1=//p" "$F_OS_RELEASE" 2>/dev/null | head -n 1 | tr -d "\"'" || true; }
base_hash() { # <baseline name> -> the recorded sha256 (empty when absent)
  awk -v n="$1" '$2 == n { print $1; exit }' "$F_BASELINE" 2>/dev/null || true
}
live_hash() { sha256sum "$1" 2>/dev/null | awk '{ print $1 }' || true; }

declare -A GS=()
GS_RC=1
IFACES=()

# ---- the checks ----------------------------------------------------------------------------------------------------------------
check_os_release() {
  local want id codename
  id="$(os_val ID)"; codename="$(os_val UBUNTU_CODENAME)"
  want=ubuntu
  [ "$EXPECT_IDX" -eq 0 ] && want=linuxmint
  if [ "$id" = "$want" ]; then chk os-release-id 0 "ID=$id as expected at $EXPECT"; else chk os-release-id 1 "ID=$id, expected $want at $EXPECT"; fi
  if [ "$codename" = noble ]; then chk os-release-codename 0 "UBUNTU_CODENAME=noble"; else chk os-release-codename 1 "UBUNTU_CODENAME=$codename, expected noble"; fi
}

check_holds() {
  local out p bad=0
  local exp=() have_l=()
  if ! out="$(ext apt-mark-showhold "$T_SHORT" apt-mark showhold 2>&1)"; then chk holds 1 "apt-mark showhold failed: ${out:0:160}"; return 0; fi
  exp=("${HOLD_BASE[@]}")
  [ "$EXPECT" = c-post ] || exp+=("${HOLD_KERNEL[@]}")
  mapfile -t have_l < <(printf '%s\n' "$out" | sed '/^$/d' | sort -u)
  for p in "${exp[@]}"; do
    if ! in_list "$p" "${have_l[@]}"; then chk "hold-missing:$p" 1 "$p is not held (apt-mark showhold)"; bad=1; fi
  done
  for p in "${have_l[@]}"; do
    if ! in_list "$p" "${exp[@]}"; then chk "hold-extra:$p" 1 "$p is held but not in the $([ "$EXPECT" = c-post ] && echo base || echo window) set"; bad=1; fi
  done
  if [ "$bad" -eq 0 ]; then chk holds 0 "${#exp[@]} packages held, matching the expected set for $EXPECT"; fi
}

ROUTE_BEST_DEV=""
ROUTE_BEST_METRIC=999999
ROUTE_LINES=()   # "dev metric"
route_info() {
  local out line dev metric
  ROUTE_BEST_DEV=""; ROUTE_BEST_METRIC=999999; ROUTE_LINES=()
  out="$(ext ip-route "$T_SHORT" ip -4 route show default 2>&1)" || return 1
  while IFS= read -r line; do
    [[ "$line" == default* ]] || continue
    dev=""; metric=0
    if [[ "$line" =~ dev[[:space:]]+([^[:space:]]+) ]]; then dev="${BASH_REMATCH[1]}"; fi
    if [[ "$line" =~ metric[[:space:]]+([0-9]+) ]]; then metric="${BASH_REMATCH[1]}"; fi
    ROUTE_LINES+=("$dev $metric")
    if [ "$metric" -lt "$ROUTE_BEST_METRIC" ]; then ROUTE_BEST_METRIC="$metric"; ROUTE_BEST_DEV="$dev"; fi
  done <<<"$out"
  [ "${#ROUTE_LINES[@]}" -gt 0 ]
}

check_route() {
  local wired="${IFACES[0]:-}"
  dag default-route || return 0
  if [ -z "$wired" ]; then chk default-route 1 "guard.state names no wired interface (ifaces)"; return 0; fi
  if ! route_info; then chk default-route 1 "no default route (ip -4 route show default)"; return 0; fi
  if [ "$ROUTE_BEST_DEV" = "$wired" ] && [ "$ROUTE_BEST_METRIC" -eq 100 ]; then
    chk default-route 0 "default route via $wired metric 100"
  else
    chk default-route 1 "best default route is via ${ROUTE_BEST_DEV:-?} metric $ROUTE_BEST_METRIC, expected $wired metric 100"
  fi
}

check_ifaces() {
  local n have_default=0 l reason=""
  dag ifaces || return 0
  if [ "${#IFACES[@]}" -ne 2 ]; then
    chk ifaces 1 "ifaces must name exactly two interfaces, got ${#IFACES[@]} (${GS[ifaces]:-none})"; return 0
  fi
  for n in "${IFACES[@]}"; do
    [[ "$n" =~ ^[A-Za-z0-9._-]+$ ]] && [ -e "$SYS_NET/$n" ] || reason="$n is not present in $SYS_NET"
  done
  if [ -z "$reason" ] && [ ! -e "$SYS_NET/${IFACES[1]}/wireless" ]; then reason="${IFACES[1]} is not wireless"; fi
  if [ -z "$reason" ] && [ -e "$SYS_NET/${IFACES[0]}/wireless" ]; then reason="${IFACES[0]} (the wired entry) is wireless"; fi
  if [ -z "$reason" ]; then
    if route_info; then
      for l in "${ROUTE_LINES[@]}"; do [ "$l" = "${IFACES[0]} 100" ] && have_default=1; done
      [ "$have_default" -eq 1 ] || reason="${IFACES[0]} carries no default route at metric 100"
      [ -z "$reason" ] && [ "$ROUTE_BEST_DEV" = "${IFACES[1]}" ] && reason="the default route is on the second entry ${IFACES[1]}"
    else
      reason="no default route"
    fi
  fi
  if [ -z "$reason" ]; then chk ifaces 0 "ifaces ${IFACES[0]} (wired) + ${IFACES[1]} (wireless)"; else chk ifaces 1 "$reason"; fi
}

nm_netplan_is_backed_up() { # <path> <basename> <content>: 0 only for a 90-NM-*.yaml with renderer NetworkManager equal to its backup copy
  local f="$1" base="$2" content="$3" renderer copy="$BACKUP_DIR/baseline/files/etc/netplan/$2"
  [[ "$base" == 90-NM-*.yaml ]] || return 1
  renderer="$(grep -E "^[[:space:]]*renderer:[[:space:]]*[\"']?NetworkManager[\"']?[[:space:]]*$" <<<"$content" || true)"
  [ -n "$renderer" ] || return 1
  [ -f "$copy" ] || return 1
  # a symlink on either side could point at the other (or at anything): only two regular files may be compared
  if [ -L "$copy" ] || [ -L "$f" ]; then return 1; fi
  cmp -s -- "$f" "$copy"
}

check_netplan() {
  local f base content n
  local bad_r=() bad_i=() unreadable=()
  shopt -s nullglob
  for f in "$ETC"/netplan/*.yaml; do
    base="${f##*/}"
    if ! content="$(cat "$f" 2>/dev/null)"; then
      case "$base" in 90-NM-*) continue ;; esac   # NetworkManager's own generated, root-only (0600) file
      unreadable+=("$base"); continue
    fi
    if grep -qiE "^[[:space:]]*renderer:[[:space:]]*[\"']?networkd" <<<"$content"; then bad_r+=("$base"); fi
    for n in "${IFACES[@]}"; do
      if grep -qwF -- "$n" <<<"$content"; then
        # NetworkManager's own 90-NM-<uuid>.yaml names the interface it manages (Step 12 finding 59). Exempt ONLY a readable file
        # whose renderer is NetworkManager AND that is byte-identical to the backup copy; a new, changed, other-renderer or
        # backup-less file stays red (fail closed). An unreadable one never gets here (skipped above for non-root).
        if nm_netplan_is_backed_up "$f" "$base" "$content"; then continue; fi
        bad_i+=("$base")
      fi
    done
  done
  shopt -u nullglob
  if [ "${#bad_r[@]}" -eq 0 ]; then chk netplan-networkd 0 "no netplan yaml with renderer: networkd"; else chk netplan-networkd 1 "renderer: networkd in: $(join_by , "${bad_r[@]}")"; fi
  if [ "${#bad_i[@]}" -eq 0 ] && [ "${#unreadable[@]}" -eq 0 ]; then
    chk netplan-iface 0 "no netplan yaml names the wired or Wi-Fi interface"
  elif [ "${#unreadable[@]}" -gt 0 ]; then
    chk netplan-iface 1 "unreadable netplan yaml (cannot inspect): $(join_by , "${unreadable[@]}")"
  else
    chk netplan-iface 1 "interface named in: $(join_by , "${bad_i[@]}")"
  fi
}

check_cloud_init() {
  local st
  local rc=0
  st="$(ext dpkg-query "$T_SHORT" dpkg-query -W -f='${db:Status-Abbrev}' cloud-init 2>/dev/null)" || rc=$?
  # dpkg-query rc 1 = "no packages found" (a real answer: not installed); any other rc is a probe error, never "not installed"
  if [ "$rc" -gt 1 ]; then chk cloud-init 1 "dpkg-query failed rc=$rc, cannot prove cloud-init is absent"
  elif [[ "$st" != [ih]i* ]]; then chk cloud-init 0 "cloud-init is not installed"
  elif [ -e "$ETC/cloud/cloud-init.disabled" ]; then chk cloud-init 0 "cloud-init installed but disabled"
  else chk cloud-init 1 "cloud-init is installed and enabled (no $ETC/cloud/cloud-init.disabled)"; fi
}

check_baseline_hashes() {
  local pair id rest name file want got
  if [ ! -r "$F_BASELINE" ]; then
    for pair in arp-baseline ssh-key-only logind-lid fstab-baseline; do chk "$pair" 1 "baseline.sha256 missing or unreadable ($F_BASELINE): run backup"; done
    return 0
  fi
  for pair in "arp-baseline:60-arp-same-subnet.conf:$ETC/sysctl.d/60-arp-same-subnet.conf" \
              "ssh-key-only:50-key-only.conf:$ETC/ssh/sshd_config.d/50-key-only.conf" \
              "logind-lid:logind.conf:$ETC/systemd/logind.conf" \
              "fstab-baseline:fstab:$ETC/fstab"; do
    id="${pair%%:*}"; rest="${pair#*:}"; name="${rest%%:*}"; file="${rest#*:}"
    want="$(base_hash "$name")"; got="$(live_hash "$file")"
    if [ -z "$want" ]; then chk "$id" 1 "no $name line in baseline.sha256"
    elif [ -z "$got" ]; then chk "$id" 1 "$file is missing or unreadable"
    elif [ "$want" = "$got" ]; then chk "$id" 0 "$name equals its baseline hash"
    else chk "$id" 1 "$name differs from its baseline hash"; fi
  done
}

check_units() {
  local out failed_ok=() u unexpected=() rc=0 mnt
  [ "$(unit_state NetworkManager)" = active ] && chk network-manager 0 "NetworkManager active" || chk network-manager 1 "NetworkManager is not active"
  [ "$(ext is-enabled "$T_SHORT" systemctl is-enabled ssh.socket 2>/dev/null || true)" = enabled ] && chk ssh-socket 0 "ssh.socket enabled" || chk ssh-socket 1 "ssh.socket is not enabled"
  [ "$(ext get-default "$T_SHORT" systemctl get-default 2>/dev/null || true)" = multi-user.target ] && chk default-target 0 "default target multi-user.target" || chk default-target 1 "default target is not multi-user.target"
  if [ -r "$F_BASELINE" ]; then mapfile -t failed_ok < <(sed -n 's/^failed-ok=//p' "$F_BASELINE"); fi
  if ! out="$(ext failed "$T_SHORT" systemctl --failed --no-legend --plain --no-pager 2>&1)"; then
    chk failed-units 1 "systemctl --failed failed: ${out:0:160}"
  else
    while IFS= read -r u; do
      u="${u%% *}"
      [ -n "$u" ] || continue
      if ! in_list "$u" "${failed_ok[@]}"; then unexpected+=("$u"); fi
    done <<<"$out"
    if [ "${#unexpected[@]}" -eq 0 ]; then chk failed-units 0 "no failed unit beyond the baseline"; else
      for u in "${unexpected[@]}"; do chk "failed-unit:$u" 1 "$u is failed and not in baseline.sha256 failed-ok"; done
    fi
  fi
  mnt="$(ext findmnt "$T_SHORT" findmnt --verify 2>&1)" || rc=$?
  if [ "$rc" -eq 0 ]; then chk findmnt-verify 0 "findmnt --verify clean"; else chk findmnt-verify 1 "findmnt --verify rc=$rc: ${mnt:0:160}"; fi
}

check_containers() {
  local out n
  dag containers || return 0
  if ! out="$(ext docker-ps "$T_SHORT" docker ps --format '{{.Names}}' 2>&1)"; then chk containers 1 "docker ps failed: ${out:0:160}"; return 0; fi
  for n in "${APP_CONTAINERS[@]}"; do
    if grep -qxF -- "$n" <<<"$out"; then chk "container:$n" 0 "$n running"; else chk "container:$n" 1 "$n is not running"; fi
  done
  if grep -q "^$CLOUDFLARED_PREFIX" <<<"$out"; then chk container-cloudflared 0 "platform-cloudflared running"; else chk container-cloudflared 1 "no running $CLOUDFLARED_PREFIX* container"; fi
}

check_misc() {
  local out avail rel wl
  if dag tailscaled; then
    [ "$(unit_state tailscaled)" = active ] && chk tailscaled 0 "tailscaled active" || chk tailscaled 1 "tailscaled is not active"
  fi
  local prc=0
  out="$(ext pgrep "$T_SHORT" pgrep -a -x 'dpkg|apt|apt-get|aptitude|unattended-upgr|packagekitd|aptd' 2>/dev/null)" || prc=$?
  # The unattended-upgrades service that `finish` installs keeps `unattended-upgrade-shutdown --wait-for-signal` running for the whole
  # boot; it is not a package manager run and holds no dpkg lock (the dpkg-lock-root probe still proves that). Ignore exactly that one
  # command line (Step 10 finding 44): any other unattended-upgr, apt or dpkg process stays red.
  out="$(awk '{ rest = $0; sub(/^[0-9]+ ?/, "", rest) } rest == "/usr/bin/python3 /usr/share/unattended-upgrades/unattended-upgrade-shutdown --wait-for-signal" { next } { print $1 }' <<<"$out")"
  if [ "$prc" -eq 0 ] && [ -n "$out" ]; then
    chk dpkg-lock 1 "a package manager process is running (pid $(printf '%s' "$out" | tr '\n' ' '))"
  elif [ "$prc" -gt 1 ]; then
    chk dpkg-lock 1 "pgrep failed rc=$prc, cannot prove no package manager is running"
  else
    chk dpkg-lock 0 "no package manager process running"
  fi
  prc=0
  out="$(ext m2u-run "$T_SHORT" systemctl list-units 'm2u-run*' --state=active --no-legend --plain --no-pager 2>/dev/null)" || prc=$?
  if [ "$prc" -ne 0 ]; then chk m2u-run 1 "systemctl list-units failed rc=$prc, cannot prove no m2u-run unit is active"
  elif [ -n "$out" ]; then chk m2u-run 1 "an m2u-run unit is active: ${out%% *}"
  else chk m2u-run 0 "no m2u-run unit active"; fi
  out="$(ext df "$T_SHORT" df -B1 --output=avail / 2>/dev/null || true)"
  avail="$(printf '%s\n' "$out" | tail -n 1 | tr -d '[:space:]')"
  if [[ "$avail" =~ ^[0-9]+$ ]] && [ "$avail" -ge "$MIN_FREE_BYTES" ]; then chk root-free 0 "$((avail / 1073741824)) GiB free on /"; else chk root-free 1 "root filesystem free space ${avail:-unknown} bytes, need >= 5 GiB"; fi
  if dag wl-dkms; then
    local drc=0 urc=0
    rel="$(ext uname "$T_SHORT" uname -r 2>/dev/null)" || urc=$?
    out="$(ext dkms "$T_SHORT" dkms status 2>&1)" || drc=$?
    # one awk, no pipeline: grep -q under pipefail can turn a real match into SIGPIPE rc 141
    wl="$(awk -v rel="$rel" '/broadcom-sta|(^|[ \/])wl[\/,]/ && index($0, rel) && /installed/ { print "y"; exit }' <<<"$out")"
    if [ "$urc" -ne 0 ] || [ -z "$rel" ]; then chk wl-dkms 1 "uname -r failed rc=$urc, cannot name the running kernel to look for its wl DKMS module"
    elif [ "$drc" -eq 127 ]; then chk wl-dkms 1 "dkms not found on PATH (rc=127), cannot prove wl is installed: PATH=$PATH"
    elif [ "$drc" -ne 0 ]; then chk wl-dkms 1 "dkms status failed rc=$drc, cannot prove wl is installed: ${out:0:160}"
    elif [ "$wl" = y ]; then chk wl-dkms 0 "wl DKMS installed for $rel"
    else chk wl-dkms 1 "no installed wl (broadcom-sta) DKMS module for $rel"; fi
  fi
  if [ -r "$F_DAEMON_JSON" ] && grep -qE '"log-driver"[[:space:]]*:[[:space:]]*"journald"' "$F_DAEMON_JSON" 2>/dev/null; then
    chk docker-log-driver 0 "daemon.json log-driver is journald"
  else
    chk docker-log-driver 1 "$F_DAEMON_JSON is absent or does not set log-driver journald"
  fi
}

check_guard() {
  local k mode ladder lepoch missing=()
  case "$GS_RC" in
    0) ;;
    1) chk guard-state 1 "$F_GUARD_STATE is missing or unreadable"; return 0 ;;
    *) chk guard-state 1 "$F_GUARD_STATE is unparsable"; return 0 ;;
  esac
  for k in mode ifaces tailscale_required last_ladder last_ladder_epoch epoch; do
    [ -n "${GS[$k]:-}" ] || missing+=("$k")
  done
  if [ "${#missing[@]}" -gt 0 ]; then chk guard-state 1 "guard.state lacks: $(join_by , "${missing[@]}")"; return 0; fi
  chk guard-state 0 "guard.state parsed"
  mode="${GS[mode]}"
  if [ "$EXPECT_IDX" -ge 1 ]; then
    [ "$mode" = armed ] && chk guard-mode 0 "guard armed" || chk guard-mode 1 "guard mode is $mode, must be armed at $EXPECT"
  else
    case "$mode" in armed | observe) chk guard-mode 0 "guard $mode" ;; *) chk guard-mode 1 "guard mode is $mode, must be observe or armed at pre" ;; esac
  fi
  ladder="${GS[last_ladder]}"; lepoch="${GS[last_ladder_epoch]}"
  if [ "$ladder" = none ]; then chk guard-ladder 0 "no ladder action recorded"
  elif [[ "$lepoch" =~ ^[0-9]+$ ]] && [ "$(( $(now) - lepoch ))" -ge "$LADDER_WINDOW" ]; then chk guard-ladder 0 "last ladder action ($ladder) is older than 30 min"
  else chk guard-ladder 1 "ladder action $ladder in the last 30 min (epoch $lepoch)"; fi
  if epoch_age_ok "${GS[epoch]}" "$MAX_GUARD_EPOCH_AGE"; then chk guard-fresh 0 "guard.state written $(epoch_age "${GS[epoch]}")s ago"; else chk guard-fresh 1 "guard.state epoch ${GS[epoch]} is stale or malformed (max ${MAX_GUARD_EPOCH_AGE}s): the timer is not ticking"; fi
  if dag guard-tailscale; then
    [ "${GS[tailscale_required]}" = yes ] && chk guard-tailscale 0 "tailscale_required=yes" || chk guard-tailscale 1 "tailscale_required=${GS[tailscale_required]}, must be yes"
  fi
}

check_timers() {
  local u
  for u in m2u-guard m2u-watch; do
    [ "$(unit_state "$u.timer")" = active ] && chk "timer-active:$u" 0 "$u.timer active" || chk "timer-active:$u" 1 "$u.timer is not active"
  done
  [ "$(ext is-enabled "$T_SHORT" systemctl is-enabled m2u-watch.timer 2>/dev/null || true)" = enabled ] && chk watch-on 0 "m2u-watch is on" || chk watch-on 1 "m2u-watch is off (m2u-watch.timer not enabled)"
}

check_lanwatch() {
  local rc=0 st e
  declare -A LW=()
  dag lanwatch || return 0
  kv_load "$F_LANWATCH" LW || rc=$?
  case "$rc" in
    0) ;;
    1) chk lanwatch-missing 1 "$F_LANWATCH is missing (no path B watcher)"; return 0 ;;
    *) chk lanwatch-unparsable 1 "$F_LANWATCH is unparsable"; return 0 ;;
  esac
  st="${LW[state]:-}"; e="${LW[epoch]:-}"
  case "$st" in up | degraded | down) ;; *) chk lanwatch-unparsable 1 "lanwatch state '$st' is not up|degraded|down"; return 0 ;; esac
  if ! [[ "$e" =~ ^[0-9]+$ ]]; then chk lanwatch-unparsable 1 "lanwatch epoch '$e' is not an epoch"; return 0; fi
  if ! epoch_age_ok "$e" "$MAX_LANWATCH_AGE"; then chk lanwatch-stale 1 "lanwatch line is $(epoch_age "$e")s old (max ${MAX_LANWATCH_AGE}s)"; return 0; fi
  case "$st" in
    up) chk lanwatch 0 "path B lanwatch up, $(epoch_age "$e")s old" ;;
    degraded) chk lanwatch-degraded 1 "path B lanwatch is degraded" ;;
    down) chk lanwatch-down 1 "path B lanwatch is down" ;;
  esac
}

check_gate_root_result() {
  local line rest id first_expect="" epoch="" last="" n_end=0 rc=0 lines=()
  if [ ! -e "$F_GATE_ROOT" ]; then chk gate-root-missing 1 "$F_GATE_ROOT is missing: run gate-root (user-run)"; return 0; fi
  if ! [ -r "$F_GATE_ROOT" ]; then chk gate-root-missing 1 "$F_GATE_ROOT is unreadable"; return 0; fi
  mapfile -t lines <"$F_GATE_ROOT" || rc=1
  [ "$rc" -eq 0 ] || { chk gate-root-unparsable 1 "cannot read $F_GATE_ROOT"; return 0; }
  for line in "${lines[@]}"; do
    [ -n "$line" ] || continue
    last="$line"
    case "$line" in
      epoch=*) epoch="${line#epoch=}" ;;
      expect=*) first_expect="${line#expect=}" ;;
      END) n_end=1 ;;
    esac
  done
  if ! [[ "$epoch" =~ ^[0-9]+$ ]] || [ -z "$first_expect" ]; then chk gate-root-unparsable 1 "gate-root.result lacks epoch= or expect="; return 0; fi
  if ! epoch_age_ok "$epoch" "$MAX_ROOT_RESULT_AGE"; then chk gate-root-stale 1 "gate-root.result is $(epoch_age "$epoch")s old (max ${MAX_ROOT_RESULT_AGE}s): rerun gate-root"; return 0; fi
  if [ "$first_expect" != "$EXPECT" ]; then chk gate-root-expect 1 "gate-root.result is for expect=$first_expect, not $EXPECT"; return 0; fi
  if [ "$n_end" -ne 1 ] || [ "$last" != END ]; then chk gate-root-end 1 "gate-root.result has no terminating END line (torn write)"; return 0; fi
  local n_fail=0
  for line in "${lines[@]}"; do
    case "$line" in
      "FAIL "*)
        rest="${line#FAIL }"; id="${rest%% *}"
        if [ -z "$id" ]; then id=gate-root-fail; rest="FAIL line with no id"; fi
        chk "$id" 1 "gate-root: ${rest#"$id"}"; n_fail=$((n_fail + 1)) ;;
      # a bare FAIL (or FAIL<TAB>...) line is never ignored: red under its own id
      FAIL | FAIL[[:space:]]*) chk gate-root-fail 1 "gate-root.result has a FAIL line with no id: ${line:0:80}"; n_fail=$((n_fail + 1)) ;;
    esac
  done
  if [ "$n_fail" -eq 0 ]; then chk gate-root 0 "gate-root.result fresh, expect=$EXPECT, no FAIL line"; fi
}

check_origins() {
  local pk st names=() exempt_mint=() exempt_local=() out line pkg mint src ucand mints=() locals=() p
  exempt_mint=("${HOLD_BASE[@]}")
  exempt_local=("${HOLD_BASE[@]}" "${HOLD_KERNEL[@]}" "${M2U_ORIGIN_LOCAL_OK[@]}")
  if [ "$EXPECT" = b-post ]; then exempt_mint+=("${M2U_GRUB_PURGE[@]}"); exempt_local+=("${M2U_GRUB_PURGE[@]}"); fi
  if ! pk="$(ext dpkg-query "$T_SHORT" dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 2>&1)"; then chk origin-check 1 "dpkg-query failed: ${pk:0:160}"; return 0; fi
  while IFS=' ' read -r st pkg; do
    case "$st" in ii | hi) names+=("$pkg") ;; esac
  done <<<"$pk"
  if [ "${#names[@]}" -eq 0 ]; then chk origin-check 1 "dpkg-query listed no installed package"; return 0; fi
  if ! out="$(ext apt-cache-policy 120 apt-cache policy "${names[@]}" 2>&1)"; then chk origin-check 1 "apt-cache policy failed: ${out:0:160}"; return 0; fi
  # ucand=1: the CANDIDATE version is served by an Ubuntu archive index (host *.ubuntu.com/ubuntu*), so an installed build that no
  # index lists any more is a superseded Ubuntu build, not a local package (Step 9 finding 30). No Ubuntu candidate stays local-only.
# Accepted trade-offs (user-approved, panel 9/10): a local build shadowing an Ubuntu package name is skipped when an Ubuntu candidate exists
# (the rule is by package name); an Ubuntu mirror outside *.ubuntu.com counts as non-Ubuntu, so it stays red (false red, fail closed).
  while IFS=' ' read -r pkg mint src ucand; do
    [ -n "$pkg" ] || continue
    if [ "$mint" = 1 ] && ! in_list "$pkg" "${exempt_mint[@]}"; then mints+=("$pkg"); fi
    if [ "$mint" = 0 ] && [ "$src" = 0 ] && [ "$ucand" = 0 ] && ! in_list "$pkg" "${exempt_local[@]}"; then locals+=("$pkg"); fi
  done < <(awk '
    function flush() { if (pkg != "") print pkg, mint, src, ucand }
    /^[^ ]/ { flush(); pkg = $1; sub(/:$/, "", pkg); mint = 0; src = 0; inst = 0; ucand = 0; cand = ""; cur = ""; next }
    /^  Candidate: / { cand = $2; next }
    /^ \*\*\* / { inst = 1; cur = $2; next }
    /^     [^ ]/ { inst = 0; cur = $1; next }
    /^        [0-9]/ {
      if (cand != "" && cand != "(none)" && cur == cand && $0 ~ /https?:\/\/([^ \/]*\.)?ubuntu\.com\/ubuntu/) ucand = 1
      if (inst) { if ($0 ~ /\/var\/lib\/dpkg\/status/) next; src++; if ($0 ~ /packages\.linuxmint\.com/) mint = 1 } }
    END { flush() }' <<<"$out")
  if [ "${#mints[@]}" -eq 0 ]; then chk origin-mint 0 "no installed package of packages.linuxmint.com origin"; else chk origin-mint 1 "Mint-origin packages: $(join_by , "${mints[@]:0:20}") (${#mints[@]} total)"; fi
  if [ "${#locals[@]}" -eq 0 ]; then chk origin-local 0 "no local-only installed package outside the exempt sets"; else chk origin-local 1 "local-only packages: $(join_by , "${locals[@]:0:20}") (${#locals[@]} total)"; fi
  p="$(ext lsb_release "$T_SHORT" lsb_release -is 2>/dev/null || true)"
  if [ "$p" = Ubuntu ]; then chk lsb-release 0 "lsb_release -is is Ubuntu"; else chk lsb-release 1 "lsb_release -is is '$p', expected Ubuntu"; fi
  if [ "$EXPECT" != b-post ] && [ "${#M2U_GRUB_PURGE[@]}" -gt 0 ]; then
    local left=()
    for p in "${M2U_GRUB_PURGE[@]}"; do
      if in_list "$p" "${names[@]}"; then left+=("$p"); fi
    done
    if [ "${#left[@]}" -eq 0 ]; then chk grub-purge-gone 0 "the grub theme packages are gone"; else chk grub-purge-gone 1 "still installed: $(join_by , "${left[@]}")"; fi
  fi
}

check_release_upgrade() {
  local out rc=0
  out="$(ext do-release-upgrade 120 do-release-upgrade -c 2>&1)" || rc=$?
  if [ "$rc" -eq 127 ]; then chk release-upgrade 1 "do-release-upgrade not found on PATH (rc=127; ubuntu-release-upgrader-core not installed?)"
  elif [ "$rc" -gt 1 ]; then chk release-upgrade 1 "do-release-upgrade -c rc=$rc: ${out:0:160}"
  elif grep -qiE 'not supported|Traceback' <<<"$out"; then chk release-upgrade 1 "do-release-upgrade -c reports an unsupported upgrade or a traceback"
  elif grep -qi 'new release' <<<"$out"; then chk release-upgrade 0 "do-release-upgrade -c answers (rc=$rc)"
  else chk release-upgrade 1 "do-release-upgrade -c printed no 'new release' line: ${out:0:160}"; fi
}

# ---- host preflight: on-host subcommands refuse (rc 2) before any check runs ------------------------------------------------------
host_preflight() {
  local id codename hn
  if [ ! -r "$F_OS_RELEASE" ]; then err "refusing: cannot read $F_OS_RELEASE"; return 2; fi
  id="$(os_val ID)"; codename="$(os_val UBUNTU_CODENAME)"
  if [ "$codename" != noble ]; then err "refusing: UBUNTU_CODENAME is '$codename', not noble"; return 2; fi
  case "$id" in linuxmint | ubuntu) ;; *) err "refusing: os-release ID is '$id', not linuxmint or ubuntu"; return 2 ;; esac
  hn="$(hostname 2>/dev/null || true)"
  if [ "$hn" != "$EXPECTED_HOSTNAME" ]; then err "refusing: hostname is '$hn', not $EXPECTED_HOSTNAME"; return 2; fi
}

# ---- subcommands ------------------------------------------------------------------------------------------------------------------
cmd_gate() {
  local rc=0 have_expect=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --expect) [ "$#" -ge 2 ] || { err "missing value for --expect"; return 2; }; EXPECT="$2"; have_expect=1; shift 2 ;;
      --rehearsal) REHEARSAL=1; shift ;;
      *) err "unknown argument: $1"; return 2 ;;
    esac
  done
  [ "$have_expect" -eq 1 ] || { err "usage: gate --expect pre|a-window|a-post|b-window|b-post|c-window|c-post [--rehearsal]"; return 2; }
  EXPECT_IDX="$(phase_index "$EXPECT")" || { err "unknown --expect '$EXPECT' (${PHASES[*]})"; return 2; }
  host_preflight || return 2
  GS_RC=0
  kv_load "$F_GUARD_STATE" GS || GS_RC=$?
  if [ "$GS_RC" -eq 0 ] && [ -n "${GS[ifaces]:-}" ]; then IFS=, read -r -a IFACES <<<"${GS[ifaces]}"; fi
  check_os_release
  check_holds
  check_route
  check_baseline_hashes
  check_netplan
  check_cloud_init
  check_units
  check_containers
  check_misc
  check_guard
  check_ifaces
  check_timers
  check_lanwatch
  check_gate_root_result
  if [ "$EXPECT_IDX" -ge 2 ]; then check_release_upgrade; fi
  if [ "$EXPECT_IDX" -ge 4 ]; then check_origins; fi
  printf 'Go/no-go gate (non-root part), expect=%s%s\n' "$EXPECT" "$([ "$REHEARSAL" -eq 1 ] && echo ' (rehearsal)')"
  gate_summary gate || rc=$?
  return "$rc"
}

cmd_status() {
  local rc=0 u f k lw_rc=0 e
  declare -A LW=()
  [ "$#" -eq 0 ] || { err "status takes no arguments"; return 2; }
  host_preflight || return 2
  GS_RC=0
  kv_load "$F_GUARD_STATE" GS || GS_RC=$?
  printf 'Units\n'
  for u in m2u-guard.timer m2u-watch.timer; do printf '  %s active=%s\n' "$u" "$(unit_state "$u")"; done
  printf '  m2u-run units: %s\n' "$(ext m2u-run "$T_SHORT" systemctl list-units 'm2u-run*' --no-legend --plain --no-pager 2>/dev/null | awk '{ printf "%s(%s) ", $1, $3 }' || true)"
  printf 'Guard (mirrored guard.state)\n'
  case "$GS_RC" in
    0)
      printf '  mode=%s ifaces=%s tailscale_required=%s\n' "${GS[mode]:-?}" "${GS[ifaces]:-?}" "${GS[tailscale_required]:-?}"
      printf '  stage=%s reboots a=%s b=%s c=%s\n' "${GS[stage]:-?}" "${GS[a]:-?}" "${GS[b]:-?}" "${GS[c]:-?}"
      for k in stamp_a_epoch stamp_b_epoch; do
        e="${GS[$k]:-0}"
        if [ "$e" = 0 ]; then printf '  %s: no stamp\n' "${k%_epoch}"; else printf '  %s age=%ss\n' "${k%_epoch}" "$(epoch_age "$e")"; fi
      done
      printf '  last_action=%s age=%ss | last_ladder=%s age=%ss | guard.state age=%ss\n' "${GS[last_action]:-?}" "$(epoch_age "${GS[last_action_epoch]:-0}")" "${GS[last_ladder]:-?}" "$(epoch_age "${GS[last_ladder_epoch]:-0}")" "$(epoch_age "${GS[epoch]:-}")" ;;
    1) printf '  guard.state missing (%s)\n' "$F_GUARD_STATE" ;;
    *) printf '  guard.state unparsable (%s)\n' "$F_GUARD_STATE" ;;
  esac
  printf 'Result files\n'
  for f in gate-root.result bootprep.result adopt.result image.result baseline.sha256; do
    if [ -r "$LOG_DIR/$f" ]; then
      e="$(sed -n 's/^epoch=//p' "$LOG_DIR/$f" 2>/dev/null | head -n 1 || true)"
      [ -n "$e" ] || e="$(stat -c %Y "$LOG_DIR/$f" 2>/dev/null || true)"
      printf '  %s age=%ss\n' "$f" "$(epoch_age "$e")"
    else
      printf '  %s absent\n' "$f"
    fi
  done
  printf 'Path B lanwatch\n'
  kv_load "$F_LANWATCH" LW || lw_rc=$?
  if [ "$lw_rc" -eq 0 ]; then printf '  state=%s age=%ss\n' "${LW[state]:-?}" "$(epoch_age "${LW[epoch]:-}")"; else printf '  lanwatch.state %s\n' "$([ "$lw_rc" -eq 1 ] && echo missing || echo unparsable)"; fi
  return "$rc"
}

cmd_blocks() {
  local sub="${1:-}" a line dest transport cmdline
  [ "$#" -ge 1 ] || { err "usage: blocks <root subcommand> [args...] (${ROOT_SUBS[*]})"; return 2; }
  in_list "$sub" "${ROOT_SUBS[@]}" || { err "blocks: '$sub' is not a root subcommand (${ROOT_SUBS[*]})"; return 2; }
  for a in "$@"; do
    [[ "$a" =~ ^[A-Za-z0-9._:=~+/,@-]+$ ]] || { err "blocks: arguments may only use letters, digits and ._:=~+/,@-"; return 2; }
  done
  line="$(host_lookup "$EXPECTED_HOSTNAME")" || { err "blocks: host not in the allowlist"; return 2; }
  read -r dest transport <<<"$line"
  [ "$transport" = tailscale ] || { err "blocks: unsupported transport $transport"; return 2; }
  cmdline="sudo $INSTALLED $*"
  # image refuses without --dev. This runs on the stronghold box, so it cannot resolve the laptop's disk: print a placeholder + hint.
  if [ "$sub" = image ] && ! in_list --dev "$@"; then
    cmdline="$cmdline --dev <disk>"
    printf '# image needs --dev: replace <disk> with the laptop whole disk holding / (for example /dev/nvme0n1).\n'
    printf '# On the laptop, lsblk -dno NAME lists the disks; the one holding / is shown by: lsblk -no PKNAME "$(findmnt -no SOURCE /)"\n\n'
  fi
  printf '# Path A (Tailscale SSH). Run each block separately; the sudo block prompts for your password.\n'
  printf 'tailscale ssh %s\n\n' "$dest"
  printf '%s\n\n' "$cmdline"
  printf '# Path B, when Tailscale SSH to the laptop fails: via pdxrpi0 on the LAN (<WIRED_IP> is the laptop wired address;\n'
  printf '# find it with the Pi neighbour table or ask Claude for the current value from m2u-lan.env).\n'
  printf 'tailscale ssh %s\n\n' "$PATHB_VIA"
  printf 'ssh -t -i ~/.ssh/id_m2u_ed25519 -o IdentitiesOnly=yes owner@<WIRED_IP>\n\n'
  printf '%s\n' "$cmdline"
  if [ "$sub" = image ]; then
    printf '\n# Claude-run half (stronghold box, path A): once the unit above is started, Claude pulls the chunks one by one and checks them.\n'
    printf '# Nothing for you to run. The image is a crash-consistent copy that holds secrets; Step 15 sets its retention.\n'
    printf 'make host-mint-convert HOST=%s ARGS="pull-image"\n' "$EXPECTED_HOSTNAME"
  fi
}

cmd_table_args() {
  local line dest transport
  [ "$#" -eq 1 ] || { err "usage: table-args <host>"; return 2; }
  case "$1" in -* | "" | *[!A-Za-z0-9._-]*) err "bad host name: $1"; return 2 ;; esac
  if ! line="$(host_lookup "$1")"; then err "unknown host '$1' (allowlist: $EXPECTED_HOSTNAME)"; return 2; fi
  read -r dest transport <<<"$line"
  printf '%q %q\n' "$dest" "$transport"
}

cmd_lists() {
  printf 'base: %s\n' "${HOLD_BASE[*]}"
  printf 'kernel: %s\n' "${HOLD_KERNEL[*]}"
  printf 'protected: %s\n' "${M2U_PROTECTED[*]}"
  printf 'downgrade: %s\n' "${M2U_DOWNGRADE[*]}"
  printf 'downgrade-b: %s\n' "${M2U_DOWNGRADE_B[*]}"
  printf 'origin-local-ok: %s\n' "${M2U_ORIGIN_LOCAL_OK[*]}"
  printf 'install: %s\n' "${M2U_INSTALL_SET[*]}"
  printf 'grub-purge: %s\n' "${M2U_GRUB_PURGE[*]:-}"
  printf 'purge: %s\n' "${M2U_PURGE[*]}"
  printf 'rehearsal-skip: %s\n' "${REHEARSAL_SKIP[*]}"
  printf 'image: chunk-bytes=%s reader-timeout=%s attempts=%s\n' "$((IMAGE_BS * IMAGE_BLOCKS))" "$IMAGE_READER_TIMEOUT" "$IMAGE_ATTEMPTS"
}

# ---- root half, part 1 (Step 3): gate-root, backup, image ---------------------------------------------------------------------------
require_root() { # <sub>
  if [ "${M2U_EUID:-$(id -u)}" -ne 0 ]; then
    err "$1 is a root subcommand: run it with sudo (user-run forms: make host-mint-convert ARGS='blocks $1')"
    return 2
  fi
}

# Write stdin to <dest> atomically (temp file beside it + mv), with the given mode. A killed run leaves no partial <dest>.
# /run/m2u is owner-owned 0755: the non-root gate and pull-image traverse it, and owner writes lanwatch.state (monitor, path A)
# and image.ack (puller) inside it. Whatever subcommand creates it first (any umask, any boot) must leave it that way; a failed chown
# is logged, not fatal (the root-only files do not need it; the watch-tick retries every 30 s).
run_dir_ready() {
  mkdir -p "$RUN_DIR" || return 1
  chmod 0755 "$RUN_DIR" || return 1
  ext run-chown "$T_SHORT" chown owner:owner "$RUN_DIR" || log "run_dir_ready: chown of $RUN_DIR to owner failed rc=$?"
}

atomic_write() { # <dest> <mode>
  local dest="$1" mode="$2" tmp
  tmp="$(mktemp "$dest.tmp.XXXXXX")" || return 1
  if ! cat >"$tmp" || ! chmod "$mode" "$tmp" || ! mv -f "$tmp" "$dest"; then rm -f "$tmp"; return 1; fi
}

# Take busy.lock (held for the life of the subcommand); a second mutating subcommand refuses instead of racing the first.
take_busy_lock() {
  run_dir_ready || return 1
  exec 9>"$RUN_DIR/busy.lock" || return 1
  if ! flock -n 9; then err "another mutating m2u subcommand holds $RUN_DIR/busy.lock"; return 1; fi
}

# The `/boot` hash set: sha256 of every regular file `find /boot -xdev` lists (so never the separate /boot/efi mount), sorted by
# path, as "<sha>  <path relative to /boot>" lines. bootprep and confirm-boot (Step 5) write boot-expected.sha256 with this same function.
boot_hash_set() {
  local findout
  findout="$(mktemp)" || return 1
  if ! ext find-boot 120 find "$BOOT" -xdev -type f -print0 >"$findout"; then rm -f "$findout"; return 1; fi
  sort -z "$findout" | ext sha256-boot 300 xargs -0 -r sha256sum | awk -v p="$BOOT/" '{
      sha = substr($0, 1, 64); path = substr($0, 67)
      if (index(path, p) == 1) path = substr(path, length(p) + 1)
      print sha "  " path }' | sort -k2
  local ps=("${PIPESTATUS[@]}")
  rm -f "$findout"
  [ "${ps[0]}" -eq 0 ] && [ "${ps[1]}" -eq 0 ] && [ "${ps[2]}" -eq 0 ] && [ "${ps[3]}" -eq 0 ] || return 1
  # symlinks (vmlinuz, initrd.img and their .old): one line per link, "sha256 of link:<target>", so a repointed link changes the set
  local lnk tgt lh
  : >"$findout.l"
  ext find-boot-links 120 find "$BOOT" -xdev -type l -print0 >"$findout.l" || { rm -f "$findout.l"; return 1; }
  while IFS= read -r -d '' lnk; do
    tgt="$(readlink "$lnk")" || { rm -f "$findout.l"; return 1; }
    lh="$(printf 'link:%s' "$tgt" | sha256sum | awk '{ print $1 }')"
    printf '%s  %s\n' "$lh" "${lnk#"$BOOT"/}"
  done <"$findout.l"
  rm -f "$findout.l"
}

# Filter "<sha>  <path>" lines on stdin: drop the exact paths in $1 (newline separated) and the path prefixes in $2.
set_filter() { # <exact paths> <prefixes>
  awk -v ex="$1" -v pf="$2" 'BEGIN { n = split(ex, a, "\n"); for (i = 1; i <= n; i++) if (a[i] != "") E[a[i]] = 1
      m = split(pf, b, "\n"); for (i = 1; i <= m; i++) if (b[i] != "") P[b[i]] = 1 }
    { path = substr($0, 67); if (path in E) next
      for (q in P) if (index(path, q) == 1) next
      print }'
}

# The ESP's own path+sha256 listing (never a /boot hash-set input: an ESP change shows only under the efi-listing id).
efi_listing() {
  [ -d "$ESP" ] || return 1
  ext find-esp 60 find "$ESP" -type f -print0 | sort -z | ext sha256-esp 120 xargs -0 -r sha256sum | awk -v p="$ESP/" '{
      sha = substr($0, 1, 64); path = substr($0, 67)
      if (index(path, p) == 1) path = substr(path, length(p) + 1)
      print sha "  " path }' | sort -k2
  local rc=("${PIPESTATUS[@]}")
  [ "${rc[0]}" -eq 0 ] && [ "${rc[1]}" -eq 0 ] && [ "${rc[2]}" -eq 0 ]
}

# capture-then-test, never `producer | head -n 1` / `| grep -q` under pipefail: the early-exit consumer can SIGPIPE the producer (rc 141, Step 10 finding 44)
grub_saved_entry() { local genv grc=0; genv="$(ext grub-editenv "$T_SHORT" grub-editenv list 2>/dev/null)" || grc=$?; awk '/^saved_entry=/ { sub(/^saved_entry=/, ""); print; exit }' <<<"$genv"; return "$grc"; }

# Does the grub.cfg define a menuentry/submenu whose id (or title) is <id>? Only [A-Za-z0-9._-] ids are looked up (fail closed otherwise).
cfg_has_entry() { # <id>
  local cfg="$BOOT/grub/grub.cfg"
  [[ "$1" =~ ^[A-Za-z0-9._-]+$ ]] || return 1
  [ -r "$cfg" ] || return 1
  # one awk, no pipeline: `grep | grep -q` under pipefail can return 141 (SIGPIPE) on a real, long grub.cfg
  awk -v a="'$1'" -v b="--id $1 " -v c="--id $1{" '/^[ \t]*(menuentry|submenu)[ \t]/ { if (index($0, a) || index($0, b) || index($0, c)) f = 1 } END { exit !f }' "$cfg"
}
entry_resolves() { # <saved_entry>, possibly "<submenu>><entry>"
  local bad=0
  local -a parts=()
  local part
  [ -n "$1" ] || return 1
  IFS='>' read -r -a parts <<<"$1"
  for part in "${parts[@]}"; do cfg_has_entry "$part" || bad=1; done
  return "$bad"
}

KNOWN_GOOD_ENTRY="m2u-known-good"
STAGE_B_EXPECTED=""
rchk_sshd() {
  local out k v bad=()
  if ! out="$(ext sshd-T "$T_SHORT" sshd -T 2>&1)"; then chk sshd-key-only 1 "sshd -T failed: ${out:0:120}"; return 0; fi
  for k in passwordauthentication kbdinteractiveauthentication permitrootlogin; do
    v="$(awk -v k="$k" 'tolower($1) == k { print tolower($2); exit }' <<<"$out")"
    [ "$v" = no ] || bad+=("$k=${v:-unset}")
  done
  if [ "${#bad[@]}" -eq 0 ]; then chk sshd-key-only 0 "sshd -T: password, keyboard-interactive and root login are all no"; else chk sshd-key-only 1 "sshd -T is not key-only: $(join_by , "${bad[@]}")"; fi
}

rchk_efi() {
  local base="$BACKUP_DIR/baseline/state" cur want
  if [ ! -r "$base/efi-listing.txt" ] || [ ! -r "$base/efibootmgr.txt" ]; then
    chk efi-listing 1 "no backup baseline ($base): run backup"; chk efibootmgr 1 "no backup baseline ($base): run backup"; return 0
  fi
  if ! cur="$(efi_listing 2>&1)"; then chk efi-listing 1 "cannot list $ESP"; else
    if [ "$cur" = "$(cat "$base/efi-listing.txt")" ]; then chk efi-listing 0 "$ESP listing equals the backup"; else chk efi-listing 1 "$ESP listing differs from the backup"; fi
  fi
  if ! cur="$(ext efibootmgr "$T_SHORT" efibootmgr -v 2>&1)"; then chk efibootmgr 1 "efibootmgr -v failed: ${cur:0:120}"; else
    # BootCurrent names the entry this boot came through (an unclean boot or a boot-menu pick changes it); entries, BootOrder and BootNext still compare
    want="$(grep -v '^BootCurrent:' "$base/efibootmgr.txt" || true)"
    cur="$(grep -v '^BootCurrent:' <<<"$cur" || true)"
    if ! grep -q '^BootOrder:' <<<"$want" || ! grep -q '^BootOrder:' <<<"$cur"; then chk efibootmgr 1 "efibootmgr -v or its backup has no BootOrder line: nothing to compare"
    elif [ "$cur" = "$want" ]; then chk efibootmgr 0 "efibootmgr -v equals the backup (BootCurrent ignored)"; else chk efibootmgr 1 "efibootmgr -v differs from the backup"; fi
  fi
}

rchk_boot() {
  local expf="$STATE_DIR/boot-expected.sha256" ex_paths="grub/grubenv" ex_pfx="" run cur want sv
  local mod=() new=() del=() k msg
  declare -A E=() C=()
  run="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  STAGE_B_EXPECTED=""
  if [ "$EXPECT_IDX" -eq 0 ] && [ ! -e "$F_BOOTPREP" ]; then
    skip boot-hash-prebootprep "bootprep has not run yet (no bootprep.result): the /boot hash proof starts after bootprep"
    skip saved-entry-prebootprep "bootprep has not run yet (no bootprep.result): the saved_entry proof starts after bootprep"
    return 0
  fi
  if [ "$EXPECT" = b-post ] && [ -e "$STATE_DIR/boot-expected.stage-b" ]; then
    # the stage C rerun state: the proven stage-B /boot, minus what adopt-initramfs itself regenerates or purges
    expf="$STATE_DIR/boot-expected.stage-b"; STAGE_B_EXPECTED=yes
    ex_paths="$ex_paths"$'\n'"initrd.img-$run"$'\n'"initrd.img-$run.bak"$'\n'"grub/grub.cfg"
    [ "${#M2U_GRUB_PURGE[@]}" -gt 0 ] && ex_pfx="grub/themes/"
  fi
  if [ ! -r "$expf" ]; then
    chk boot-hash 1 "$expf is missing: run bootprep (gate-root never writes it)"
  elif ! cur="$(boot_hash_set)"; then
    chk boot-hash 1 "cannot hash $BOOT (find -xdev or sha256sum failed)"
  else
    want="$(set_filter "$ex_paths" "$ex_pfx" <"$expf")"; cur="$(set_filter "$ex_paths" "$ex_pfx" <<<"$cur")"
    while IFS= read -r k; do if [ -n "$k" ]; then E["${k:66}"]="${k:0:64}"; fi; done <<<"$want"
    while IFS= read -r k; do if [ -n "$k" ]; then C["${k:66}"]="${k:0:64}"; fi; done <<<"$cur"
    for k in "${!C[@]}"; do
      if [ -z "${E[$k]+x}" ]; then new+=("$k"); elif [ "${E[$k]}" != "${C[$k]}" ]; then mod+=("$k"); fi
    done
    for k in "${!E[@]}"; do [ -n "${C[$k]+x}" ] || del+=("$k"); done
    if [ "${#new[@]}" -eq 0 ] && [ "${#mod[@]}" -eq 0 ] && [ "${#del[@]}" -eq 0 ]; then
      chk boot-hash 0 "/boot (-xdev) equals $(basename "$expf"), ${#C[@]} files${STAGE_B_EXPECTED:+ (stage C rerun comparison)}"
    else
      msg=""
      [ "${#mod[@]}" -gt 0 ] && msg="$msg modified: $(join_by , "${mod[@]:0:6}");"
      [ "${#new[@]}" -gt 0 ] && msg="$msg new: $(join_by , "${new[@]:0:6}");"
      [ "${#del[@]}" -gt 0 ] && msg="$msg deleted: $(join_by , "${del[@]:0:6}");"
      chk boot-hash 1 "/boot differs from $(basename "$expf"):${msg%;}"
    fi
  fi
  sv="$(grub_saved_entry || true)"
  if [ -z "$sv" ]; then chk saved-entry 1 "grub-editenv list shows no saved_entry"
  elif [ "$sv" = "$KNOWN_GOOD_ENTRY" ] && [ -z "$STAGE_B_EXPECTED" ]; then chk saved-entry 1 "saved_entry is $KNOWN_GOOD_ENTRY outside the stage C rerun state"
  elif ! entry_resolves "$sv"; then chk saved-entry 1 "saved_entry '$sv' names no menuentry in $BOOT/grub/grub.cfg"
  else chk saved-entry 0 "saved_entry '$sv' resolves to a menuentry"; fi
}

rchk_dpkg() {
  local dout drc=0
  dout="$(ext dpkg-audit 60 dpkg --audit 2>&1)" || drc=$?
  if [ "$drc" -ne 0 ]; then chk dpkg-audit 1 "dpkg --audit drc=$drc: ${dout:0:120}"
  elif [ -n "$dout" ]; then chk dpkg-audit 1 "dpkg --audit reports: ${dout:0:120}"
  else chk dpkg-audit 0 "dpkg --audit is empty"; fi
  if [ ! -e "$DPKG_LOCK" ]; then chk dpkg-lock-root 1 "$DPKG_LOCK is missing, cannot prove the dpkg lock is free"
  else
    local lrc=0
    dpkg_lock_probe "$T_SHORT" || lrc=$?
    case "$lrc" in
      0) chk dpkg-lock-root 0 "dpkg lock is free" ;;
      1) chk dpkg-lock-root 1 "dpkg lock ($DPKG_LOCK) is held" ;;
      *) chk dpkg-lock-probe 1 "cannot prove the dpkg lock is free: $DPKG_PROBE_WHY" ;;
    esac
  fi
}

# multipath / root UUID / /dev/mapper / mdadm / LVM: nothing a conversion step must ever change (a-post, b-post, c-window, c-post)
rchk_storage() {
  local out rc uuid want n nodes=() t
  for t in multipath:"multipath -ll" mdadm:"mdadm --detail --scan" pvs:pvs vgs:vgs; do
    local id="${t%%:*}" cmd="${t#*:}"
    if ! have "${cmd%% *}"; then chk "$id" 0 "${cmd%% *} is not installed, so it reports nothing"; continue; fi
    rc=0
    # shellcheck disable=SC2086 # the command is a fixed word list
    out="$(ext "$id" "$T_SHORT" $cmd 2>&1)" || rc=$?
    if [ "$rc" -ne 0 ]; then chk "$id" 1 "$cmd rc=$rc: ${out:0:100}"
    elif [ -n "$out" ]; then chk "$id" 1 "$cmd reports something: ${out:0:100}"
    else chk "$id" 0 "$cmd reports nothing"; fi
  done
  want="$(cat "$BACKUP_DIR/baseline/state/root-uuid.txt" 2>/dev/null || true)"
  uuid="$(ext findmnt-uuid "$T_SHORT" findmnt -no UUID / 2>/dev/null || true)"
  if [ -z "$want" ]; then chk root-uuid 1 "the backup recorded no root filesystem UUID"
  elif [ "$uuid" = "$want" ]; then chk root-uuid 0 "root filesystem UUID equals the backup"
  else chk root-uuid 1 "root filesystem UUID is '${uuid:-unreadable}', the backup recorded '$want'"; fi
  if [ -d "$DEV_MAPPER" ]; then
    for n in "$DEV_MAPPER"/*; do [ -e "$n" ] || [ -L "$n" ] || continue; [ "${n##*/}" = control ] || nodes+=("${n##*/}"); done
  fi
  if [ "${#nodes[@]}" -eq 0 ]; then chk dev-mapper 0 "$DEV_MAPPER holds no node but control"; else chk dev-mapper 1 "$DEV_MAPPER holds: $(join_by , "${nodes[@]:0:8}")"; fi
}

# the four c-window/c-post ids; all evaluated here because the data is root-only (backup MANIFEST, boot.env, initrd.img-*)
rchk_stage_c() {
  local run rec cur cmdline sv normal tok
  run="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  rec="$(awk -v n="initrd:initrd.img-$run" '$2 == n { print $1; exit }' "$BACKUP_DIR/baseline/MANIFEST.sha256" 2>/dev/null || true)"
  cur="$(sha256sum "$BOOT/initrd.img-$run" 2>/dev/null | awk '{ print $1 }' || true)"
  if [ -z "$rec" ] || [ -z "$cur" ]; then chk initramfs-regenerated 1 "no recorded or running hash for initrd.img-${run:-?} (manifest '${rec:-none}', running '${cur:-none}')"
  elif [ "$rec" != "$cur" ]; then chk initramfs-regenerated 0 "running initrd.img-$run differs from the backup's copy"
  else chk initramfs-regenerated 1 "running initrd.img-$run equals the backup's copy: it was not regenerated"; fi
  sv="$(grub_saved_entry || true)"
  normal="$(sed -n 's/^normal_entry=//p' "$STATE_DIR/boot.env" 2>/dev/null | head -n 1 || true)"
  if [ -z "$normal" ]; then chk saved-entry-normal 1 "boot.env has no normal_entry"
  elif [ "$sv" = "$normal" ]; then chk saved-entry-normal 0 "saved_entry equals the normal entry"
  else chk saved-entry-normal 1 "saved_entry '${sv:-none}' is not the normal entry '$normal'"; fi
  if ! cmdline="$(cat "$PROC_CMDLINE" 2>/dev/null)"; then
    chk panic-30 1 "cannot read $PROC_CMDLINE"; chk token-absent 1 "cannot read $PROC_CMDLINE"; return 0
  fi
  case " $cmdline " in *" panic=30 "*) chk panic-30 0 "panic=30 is on the kernel command line" ;; *) chk panic-30 1 "panic=30 is not on the kernel command line" ;; esac
  tok=""
  case " $cmdline " in *" m2u_entry=good "*) tok="the m2u_entry=good token" ;; esac
  [[ "$cmdline" =~ BOOT_IMAGE=[^[:space:]]*m2u-good/ ]] && tok="${tok:+$tok and }a BOOT_IMAGE under m2u-good/"
  if [ -z "$tok" ]; then chk token-absent 0 "not a known-good boot"; else chk token-absent 1 "known-good boot: $tok"; fi
}

cmd_gate_root() {
  local have_expect=0 rc=0 tmp
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --expect) [ "$#" -ge 2 ] || { err "missing value for --expect"; return 2; }; EXPECT="$2"; have_expect=1; shift 2 ;;
      *) err "unknown argument: $1"; return 2 ;;
    esac
  done
  [ "$have_expect" -eq 1 ] || { err "usage: gate-root --expect pre|a-window|a-post|b-window|b-post|c-window|c-post"; return 2; }
  EXPECT_IDX="$(phase_index "$EXPECT")" || { err "unknown --expect '$EXPECT' (${PHASES[*]})"; return 2; }
  host_preflight || return 2
  require_root gate-root || return 2
  mkdir -p "$LOG_DIR" || return 1
  RES=()
  rchk_sshd
  rchk_efi
  rchk_boot
  rchk_dpkg
  if [ "$EXPECT_IDX" -ge 2 ] && [ "$EXPECT" != b-window ] && [ "$EXPECT" != a-window ]; then rchk_storage; fi
  if [ "$EXPECT_IDX" -ge 5 ]; then rchk_stage_c; fi
  printf 'Go/no-go gate (root part), expect=%s\n' "$EXPECT"
  gate_summary gate-root || rc=$?
  tmp="$(mktemp "$LOG_DIR/.gate-root.result.XXXXXX")" || return 1
  {
    printf 'epoch=%s\nexpect=%s\n' "$(now)" "$EXPECT"
    res_print
    printf 'END\n'
  } >"$tmp"
  if ! chmod 0644 "$tmp" || ! mv -f "$tmp" "$F_GATE_ROOT"; then rm -f "$tmp"; err "cannot write $F_GATE_ROOT"; return 1; fi
  return "$rc"
}

# ---- backup ---------------------------------------------------------------------------------------------------------------------
# Paths under $ETC (relative) the baseline tree copies; absent ones are logged and skipped.
BACKUP_ETC_PATHS=(apt os-release lsb-release 'issue*' linuxmint NetworkManager netplan sysctl.d systemd ssh docker nginx 'default/grub*'
  grub.d initramfs-tools fstab hostname hosts modprobe.d sudoers.d multipath.conf multipath)

backup_copy_tree() { # <part dir>
  local pdir="$1" etc_base etc_parent rel hit src ncopied=0 nabsent=0
  etc_base="$(basename "$ETC")"; etc_parent="$(dirname "$ETC")"
  mkdir -p "$pdir/files" || return 1
  for rel in "${BACKUP_ETC_PATHS[@]}"; do
    hit=0
    # shellcheck disable=SC2231 # the glob is deliberate
    for src in "$ETC"/$rel; do
      [ -e "$src" ] || [ -L "$src" ] || continue
      hit=1; ncopied=$((ncopied + 1))
      (cd "$etc_parent" && ext cp-etc 120 cp -a --parents -- "$etc_base/${src#"$ETC"/}" "$pdir/files") || { log "backup: copy of $src failed"; return 1; }
    done
    [ "$hit" -eq 1 ] || { log "backup: $ETC/$rel is absent, skipped"; nabsent=$((nabsent + 1)); }
  done
  if [ -d "$KEYRINGS" ]; then
    mkdir -p "$pdir/files/keyrings" && ext cp-keyrings 60 cp -a -- "$KEYRINGS/." "$pdir/files/keyrings" || return 1
  else
    log "backup: $KEYRINGS is absent, skipped"
  fi
  log "backup: copied $ncopied config entries ($nabsent absent patterns)"
}

# Write the captured-state files and the /boot tar into <part>.
backup_capture() { # <part dir>
  local part="$1" st="$1/state" u uuid unit
  mkdir -p "$st" || return 1
  ext efibootmgr "$T_SHORT" efibootmgr -v >"$st/efibootmgr.txt" || { log "backup: efibootmgr -v failed"; return 1; }
  efi_listing >"$st/efi-listing.txt" || { log "backup: cannot list $ESP"; return 1; }
  ext dpkg-selections 60 dpkg --get-selections >"$st/dpkg-selections.txt" || return 1
  for u in showmanual showauto showhold; do ext "apt-mark-$u" 60 apt-mark "$u" >"$st/apt-$u.txt" || return 1; done
  if [ -r "$EXT_STATES" ]; then cp -a -- "$EXT_STATES" "$st/extended_states" || return 1; else : >"$st/extended_states"; log "backup: $EXT_STATES absent, recorded empty"; fi
  uuid="$(ext findmnt-uuid "$T_SHORT" findmnt -no UUID / 2>/dev/null | head -n 1 || true)"
  [[ "$uuid" =~ ^[A-Za-z0-9-]+$ ]] || { log "backup: no root filesystem UUID from findmnt"; return 1; }
  printf '%s\n' "$uuid" >"$st/root-uuid.txt"
  ext systemctl-failed "$T_SHORT" systemctl --failed --no-legend --plain --no-pager >"$st/systemctl-failed.raw" || { log "backup: systemctl --failed failed"; return 1; }
  : >"$st/failed-ok.txt"
  while IFS= read -r unit; do
    unit="${unit%% *}"
    [ -n "$unit" ] || continue
    [[ "$unit" =~ ^[A-Za-z0-9@:._\\-]+$ ]] || { log "backup: odd failed unit name skipped"; continue; }
    printf '%s\n' "$unit" >>"$st/failed-ok.txt"
  done <"$st/systemctl-failed.raw"
  rm -f "$st/systemctl-failed.raw"
  # `--one-file-system` leaves the separate /boot/efi mount out (it has its own listing above)
  ext boot-tar 900 tar --one-file-system -C "$BOOT" -cf "$part/boot.tar" . || { log "backup: /boot tar failed"; return 1; }
}

# MANIFEST.sha256: sha256sum lines for every file in the baseline tree, then "<sha>  initrd:<name>" per /boot/initrd.img-* as the
# tar holds it. Written last. Asserts /etc/platform is absent from the tree and the manifest.
backup_manifest() { # <part dir>
  local part="$1" etc_base name sha tmp
  etc_base="$(basename "$ETC")"
  if [ -e "$part/files/$etc_base/platform" ]; then log "backup: $etc_base/platform is in the baseline tree (it must be excluded)"; return 1; fi
  tmp="$part/.MANIFEST.tmp"
  (cd "$part" && find files state boot.tar -type f -print0 | sort -z | xargs -0 -r sha256sum) >"$tmp" || { rm -f "$tmp"; return 1; }
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    sha="$(tar -xOf "$part/boot.tar" "./$name" | sha256sum | awk '{ print $1 }')"
    [[ "$sha" =~ ^[0-9a-f]{64}$ ]] || { rm -f "$tmp"; return 1; }
    printf '%s  initrd:%s\n' "$sha" "$name" >>"$tmp"
  done < <(tar -tf "$part/boot.tar" | sed 's#^\./##' | grep -E '^initrd\.img-[^/]+$' || true)
  if grep -q "files/$etc_base/platform" "$tmp"; then log "backup: /etc/platform leaked into the manifest"; rm -f "$tmp"; return 1; fi
  mv -f "$tmp" "$part/MANIFEST.sha256"
}

# /var/log/m2u/baseline.sha256 (0644, atomic, hashes and failed-ok unit names only): "<sha256>  <basename>" lines for the four compared
# files, then "failed-ok=<unit>" lines, exactly what the non-root gate reads.
backup_baseline_digest() { # <baseline dir>
  local base="$1" f name sha out=""
  for f in sysctl.d/60-arp-same-subnet.conf ssh/sshd_config.d/50-key-only.conf systemd/logind.conf fstab; do
    name="${f##*/}"
    sha="$(sha256sum "$ETC/$f" 2>/dev/null | awk '{ print $1 }' || true)"
    [[ "$sha" =~ ^[0-9a-f]{64}$ ]] || { log "backup: compared file $ETC/$f is missing or unreadable"; return 1; }
    out="$out$sha  $name"$'\n'
  done
  while IFS= read -r name; do [ -n "$name" ] && out="${out}failed-ok=$name"$'\n'; done <"$base/state/failed-ok.txt"
  mkdir -p "$LOG_DIR" && printf '%s' "$out" | atomic_write "$F_BASELINE" 0644
}

# Apply the window holds (HOLD_BASE + HOLD_KERNEL) and journal each one it added; a rerun adds nothing and journals nothing.
backup_apply_holds() {
  local want=("${HOLD_BASE[@]}" "${HOLD_KERNEL[@]}") held p seq journal="$STATE_DIR/undo.journal" added=0 left=()
  held="$(ext apt-mark-showhold "$T_SHORT" apt-mark showhold)" || return 1
  [ -e "$journal" ] || { : >"$journal" && chmod 0600 "$journal"; } || return 1
  for p in "${want[@]}"; do
    grep -qxF -- "$p" <<<"$held" && continue
    # journal first: a kill between the two leaves a journal line for a hold that was never applied (harmless to undo), never the reverse
    if ! grep -qE "^[0-9]+ hold $p prior=unheld tag=backup\$" "$journal"; then
      seq=$(( $(wc -l <"$journal") + 1 ))
      printf '%s hold %s prior=unheld tag=backup\n' "$seq" "$p" >>"$journal" || return 1
    fi
    ext apt-mark-hold 60 apt-mark hold "$p" >/dev/null || { log "backup: apt-mark hold $p failed"; return 1; }
    added=$((added + 1))
  done
  held="$(ext apt-mark-showhold "$T_SHORT" apt-mark showhold)" || return 1
  for p in "${want[@]}"; do grep -qxF -- "$p" <<<"$held" || left+=("$p"); done
  if [ "${#left[@]}" -gt 0 ]; then log "backup: still not held: ${left[*]}"; return 1; fi
  # every expected name is held now (checked above); the ones the run did not add were already held before it (a rerun adds 0)
  log "backup: window holds applied ($added added, $(( ${#want[@]} - added )) already held, ${#want[@]} expected, all ${#want[@]} held)"
}

cmd_backup() {
  local again=0 base part f
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --again) again=1; shift ;;
      *) err "unknown argument: $1 (usage: backup [--again])"; return 2 ;;
    esac
  done
  host_preflight || return 2
  require_root backup || return 2
  umask 077
  mkdir -p "$BACKUP_DIR" "$STATE_DIR" "$LOG_DIR" || return 1
  chmod 0700 "$BACKUP_DIR" "$STATE_DIR"
  chmod 0755 "$LOG_DIR"
  take_busy_lock || return 1
  base="$BACKUP_DIR/baseline"; part="$BACKUP_DIR/baseline.partial"
  if [ -e "$base" ] && [ "$again" -eq 0 ]; then err "a baseline already exists ($base); backup is one-time, use --again to rotate it to baseline.prev"; return 1; fi
  for f in sysctl.d/60-arp-same-subnet.conf ssh/sshd_config.d/50-key-only.conf systemd/logind.conf fstab; do
    [ -r "$ETC/$f" ] || { err "compared file $ETC/$f is missing or unreadable; nothing written"; return 1; }
  done
  rm -rf "$part"
  mkdir -m 0700 "$part" || return 1
  if ! { backup_copy_tree "$part" && backup_capture "$part" && backup_manifest "$part"; }; then
    log "backup: failed, removing the partial baseline"
    rm -rf "$part"
    return 1
  fi
  if [ -e "$base" ]; then
    rm -rf "$BACKUP_DIR/baseline.prev"
    mv "$base" "$BACKUP_DIR/baseline.prev" || return 1
  fi
  mv "$part" "$base" || return 1
  backup_baseline_digest "$base" || { log "backup: baseline.sha256 not written"; return 1; }
  backup_apply_holds || return 1
  printf 'backup done: %s (%s files in MANIFEST.sha256)\n' "$base" "$(wc -l <"$base/MANIFEST.sha256")"
}

# ---- image ----------------------------------------------------------------------------------------------------------------------
IMG_RES_BYTES=()
IMG_RES_SHA=()
IMG_RES_WRITTEN=0
IMG_SIZE=0
IMG_CHUNKS=0
IMG_RC=1
IMG_WORK=""

image_compress() { if have pigz; then pigz -1; else gzip -1; fi; }

image_write_result() {
  local n
  [ "$IMG_RES_WRITTEN" -eq 0 ] || return 0
  IMG_RES_WRITTEN=1
  {
    printf 'epoch=%s\nbytes_in=%s\nchunks=%s\n' "$(now)" "$IMG_SIZE" "$IMG_CHUNKS"
    for n in "${!IMG_RES_SHA[@]}"; do printf 'chunk%03d_bytes=%s\nchunk%03d_sha256=%s\n' "$n" "${IMG_RES_BYTES[$n]}" "$n" "${IMG_RES_SHA[$n]}"; done
    printf 'rc=%s\nEND\n' "$IMG_RC"
  } | atomic_write "$F_IMAGE_RESULT" 0644 || log "image: cannot write $F_IMAGE_RESULT"
}
image_cleanup() {
  image_write_result
  rm -f "$RUN_DIR/image.fifo" "$RUN_DIR/image.ack" "$RUN_DIR/image.started" "$RUN_DIR"/image.chunk*.sha256
  [ -z "$IMG_WORK" ] || rm -rf "$IMG_WORK"
  log "image: unit ended rc=$IMG_RC; FIFO removed"
}

# Serve chunk <n> once. rc 0 served and acked; 1 attempt failed (re-serve it); 10 no reader within the timeout (give the chunk up).
image_serve_chunk() { # <n> <dev> <attempt>
  local n="$1" dev="$2" attempt="$3" fifo="$RUN_DIR/image.fifo" started="$RUN_DIR/image.started" ack="$RUN_DIR/image.ack" tag
  local pw p1 p2 rcw=0 sha bytes deadline want
  tag="$(printf '%03d' "$n")"
  rm -f "$started" "$ack" "$RUN_DIR/image.chunk$tag.sha256"
  rm -rf "$IMG_WORK"; mkdir -m 0700 "$IMG_WORK" || return 1
  mkfifo -m 0600 "$IMG_WORK/sha.fifo" "$IMG_WORK/bytes.fifo" || return 1
  sha256sum <"$IMG_WORK/sha.fifo" | awk '{ print $1 }' >"$IMG_WORK/sha.txt" &
  p1=$!
  wc -c <"$IMG_WORK/bytes.fifo" >"$IMG_WORK/bytes.txt" &
  p2=$!
  log "image: chunk $tag attempt $attempt/$IMAGE_ATTEMPTS serving (waiting up to ${IMAGE_READER_TIMEOUT}s for a reader)"
  # the open of the FIFO for writing blocks until a reader attaches; the marker is created only after it opened
  {
    : >"$started"
    ext "image-dd-$tag" "$IMAGE_XFER_MAX" dd if="$dev" bs="$IMAGE_BS" skip=$((n * IMAGE_BLOCKS)) count="$IMAGE_BLOCKS" status=none | image_compress | tee "$IMG_WORK/sha.fifo" "$IMG_WORK/bytes.fifo"
  } >"$fifo" &
  pw=$!
  deadline=$((SECONDS + IMAGE_READER_TIMEOUT))
  while [ ! -e "$started" ]; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      log "image: chunk $tag has no reader after ${IMAGE_READER_TIMEOUT}s, giving it up"
      kill "$pw" 2>/dev/null || true
      # release the two helpers blocked opening their FIFOs for reading
      : >"$IMG_WORK/sha.fifo"; : >"$IMG_WORK/bytes.fifo"
      wait "$pw" "$p1" "$p2" 2>/dev/null || true
      return 10
    fi
    sleep 0.2
  done
  wait "$pw" || rcw=$?
  wait "$p1" "$p2" || true
  sha="$(cat "$IMG_WORK/sha.txt" 2>/dev/null || true)"
  bytes="$(tr -d '[:space:]' <"$IMG_WORK/bytes.txt" 2>/dev/null || true)"
  if [ "$rcw" -ne 0 ]; then log "image: chunk $tag attempt $attempt failed rc=$rcw (reader dropped or dd failed)"; return 1; fi
  [[ "$sha" =~ ^[0-9a-f]{64}$ ]] && [[ "$bytes" =~ ^[0-9]+$ ]] || { log "image: chunk $tag has no sha256/bytes"; return 1; }
  printf 'sha256=%s bytes=%s\n' "$sha" "$bytes" | atomic_write "$RUN_DIR/image.chunk$tag.sha256" 0644 || return 1
  want="chunk=$n sha256=$sha"
  deadline=$((SECONDS + IMAGE_ACK_TIMEOUT))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if [ -r "$ack" ]; then
      if [ "$(cat "$ack" 2>/dev/null)" = "$want" ]; then
        IMG_RES_BYTES[n]="$bytes"; IMG_RES_SHA[n]="$sha"
        log "image: chunk $tag acked sha256=$sha bytes=$bytes"
        return 0
      fi
      log "image: chunk $tag ack names a different sha256 (the reader got different bytes)"
      return 1
    fi
    sleep 0.2
  done
  log "image: chunk $tag was not acked within ${IMAGE_ACK_TIMEOUT}s"
  return 1
}

cmd_image_unit() { # internal: the body of the m2u-image unit
  local dev="" n attempt rc
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --dev) dev="${2:-}"; shift 2 ;;
      --size) IMG_SIZE="${2:-}"; shift 2 ;;
      *) err "unknown argument: $1"; return 2 ;;
    esac
  done
  [[ "$dev" =~ ^/[A-Za-z0-9._/-]+$ ]] && [[ "$IMG_SIZE" =~ ^[0-9]+$ ]] || { err "_image-unit needs --dev and --size"; return 2; }
  host_preflight || return 2
  require_root image || return 2
  IMG_CHUNKS=$(( (IMG_SIZE + IMAGE_BS * IMAGE_BLOCKS - 1) / (IMAGE_BS * IMAGE_BLOCKS) ))
  IMG_WORK="$RUN_DIR/image.work.$$"
  trap image_cleanup EXIT
  for ((n = 0; n < IMG_CHUNKS; n++)); do
    rc=1
    for ((attempt = 1; attempt <= IMAGE_ATTEMPTS; attempt++)); do
      image_serve_chunk "$n" "$dev" "$attempt" && { rc=0; break; } || rc=$?
      [ "$rc" -eq 10 ] && break
    done
    if [ "$rc" -ne 0 ]; then log "image: chunk $n failed (rc=$rc), giving up"; IMG_RC=1; return 1; fi
  done
  IMG_RC=0
}

cmd_image() {
  local dev="" size src pk whole
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --dev) [ "$#" -ge 2 ] || { err "missing value for --dev"; return 2; }; dev="$2"; shift 2 ;;
      *) err "unknown argument: $1 (usage: image --dev <whole disk holding />)"; return 2 ;;
    esac
  done
  [ -n "$dev" ] || { err "usage: image --dev <whole disk holding />"; return 2; }
  [[ "$dev" =~ ^/[A-Za-z0-9._/-]+$ ]] || { err "bad --dev value"; return 2; }
  host_preflight || return 2
  require_root image || return 2
  src="$(ext findmnt-source "$T_SHORT" findmnt -no SOURCE / 2>/dev/null | head -n 1 || true)"
  [ -n "$src" ] || { err "cannot resolve the device holding /"; return 2; }
  pk="$(ext lsblk "$T_SHORT" lsblk -no PKNAME "$src" 2>/dev/null | head -n 1 | tr -d '[:space:]' || true)"
  if [ -n "$pk" ]; then whole="$DEV_DIR/$pk"; else whole="$src"; fi
  if [ "$dev" != "$whole" ]; then err "refusing: $dev is not the whole disk holding / (that is $whole, / is on $src)"; return 2; fi
  size="$(ext blockdev "$T_SHORT" blockdev --getsize64 "$dev" 2>/dev/null | tr -d '[:space:]' || true)"
  [[ "$size" =~ ^[0-9]+$ ]] && [ "$size" -gt 0 ] || { err "cannot read the size of $dev"; return 1; }
  if [ "$(unit_state m2u-image)" = active ]; then err "the m2u-image unit is already active"; return 1; fi
  [ -x "$INSTALLED" ] || { err "$INSTALLED is not executable: install the script first (blocks prints how)"; return 1; }
  mkdir -p "$LOG_DIR" || return 1
  run_dir_ready || return 1 # owner must create image.ack.tmp / image.ack in it
  rm -f "$RUN_DIR/image.fifo" "$RUN_DIR/image.ack" "$RUN_DIR/image.started" "$RUN_DIR"/image.chunk*.sha256 "$F_IMAGE_RESULT"
  mkfifo -m 0600 "$RUN_DIR/image.fifo" || return 1
  ext chown "$T_SHORT" chown owner:owner "$RUN_DIR/image.fifo" || { rm -f "$RUN_DIR/image.fifo"; err "cannot chown the FIFO to owner"; return 1; }
  printf 'chunks=%s\nbytes_in=%s\nchunk_bytes=%s\n' "$(( (size + IMAGE_BS * IMAGE_BLOCKS - 1) / (IMAGE_BS * IMAGE_BLOCKS) ))" "$size" "$((IMAGE_BS * IMAGE_BLOCKS))" \
    | atomic_write "$RUN_DIR/image.meta" 0644 || return 1
  if ! ext systemd-run "$T_SHORT" systemd-run --unit=m2u-image --collect --description="m2u disk image stream" "$INSTALLED" _image-unit --dev "$dev" --size "$size"; then
    rm -f "$RUN_DIR/image.fifo"
    err "systemd-run failed"; return 1
  fi
  printf 'image unit m2u-image started for %s (%s bytes); the Claude-run half pulls it: make host-mint-convert ARGS="pull-image"\n' "$dev" "$size"
}

# Stronghold-side pull (Claude-run, over path A): chunk by chunk from the FIFO, a per-chunk ack so the unit re-serves a bad chunk,
# then the acceptance check against image.result. Never writes on the host except the ack file in /run/m2u.
cmd_pull_image() {
  local host="" date_s dir line dest transport meta chunks bytes_in chunk_bytes need avail used n attempt tag part rc sha size usha ubytes k v
  local tssh=() res
  declare -A MT=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --date) [ "$#" -ge 2 ] || { err "missing value for --date"; return 2; }; date_s="$2"; shift 2 ;;
      -*) err "unknown argument: $1"; return 2 ;;
      *) [ -z "$host" ] || { err "one host only"; return 2; }; host="$1"; shift ;;
    esac
  done
  [ -n "$host" ] || host="$EXPECTED_HOSTNAME"
  case "$host" in -* | "" | *[!A-Za-z0-9._-]*) err "bad host name: $host"; return 2 ;; esac
  line="$(host_lookup "$host")" || { err "unknown host '$host' (allowlist: $EXPECTED_HOSTNAME)"; return 2; }
  read -r dest transport <<<"$line"
  [ "$transport" = tailscale ] || { err "unsupported transport $transport"; return 2; }
  date_s="${date_s:-$(date +%F)}"
  [[ "$date_s" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { err "--date must be YYYY-MM-DD"; return 2; }
  read -r -a tssh <<<"${M2U_TSSH:-tailscale ssh}"
  dir="${M2U_BACKUP_ROOT:-$HOME/backups/giovanni-mbookair}/m2u-$date_s"
  umask 077
  meta="$(ext pull-meta 60 "${tssh[@]}" "$dest" "cat $RUN_DIR/image.meta")" || { err "no image.meta on the host: has 'image --dev' been started?"; return 1; }
  while IFS='=' read -r k v; do if [ -n "$k" ]; then MT["$k"]="$v"; fi; done <<<"$meta"
  chunks="${MT[chunks]:-}"; bytes_in="${MT[bytes_in]:-}"; chunk_bytes="${MT[chunk_bytes]:-}"
  [[ "$chunks" =~ ^[0-9]+$ && "$bytes_in" =~ ^[0-9]+$ && "$chunk_bytes" =~ ^[0-9]+$ ]] || { err "image.meta is unparsable"; return 1; }
  mkdir -p "$dir" || return 1
  chmod 0700 "$dir"
  rm -f "$dir"/disk.img.part*.gz "$dir/image.result" # a rerun with the same --date must not keep parts of a longer earlier run
  # free space on this box minus what the host has used must leave the slack (default 50 GiB)
  need="${M2U_MIN_SLACK:-$((50 * 1024 * 1024 * 1024))}"
  avail="$(df -B1 --output=avail "$dir" | tail -n 1 | tr -d '[:space:]')"
  used="$(ext pull-df 60 "${tssh[@]}" "$dest" "df -B1 --output=used /" | tail -n 1 | tr -d '[:space:]')"
  [[ "$avail" =~ ^[0-9]+$ && "$used" =~ ^[0-9]+$ ]] || { err "cannot read free/used space"; return 1; }
  if [ $((avail - used)) -lt "$need" ]; then err "REFUSED: free space here ($avail) minus the host's used bytes ($used) leaves less than $need"; return 1; fi
  log "pull-image: $chunks chunks, $bytes_in bytes into $dir"
  for ((n = 0; n < chunks; n++)); do
    tag="$(printf '%03d' "$n")"; part="$dir/disk.img.part$tag.gz"
    rc=1
    for ((attempt = 1; attempt <= IMAGE_ATTEMPTS; attempt++)); do
      rm -f "$part"
      rc=0
      timeout -k "$KILL_GRACE" "${M2U_PULL_TIMEOUT:-10800}" "${tssh[@]}" "$dest" "cat $RUN_DIR/image.fifo" >"$part" 9>&- || rc=$?
      if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then log "TIMEOUT step=pull-image after ${M2U_PULL_TIMEOUT:-10800}s (rc=$rc): chunk $tag attempt $attempt"; fi
      if [ "$rc" -ne 0 ]; then log "pull-image: chunk $tag attempt $attempt: reader ended rc=$rc, retrying"; continue; fi
      sha="$(sha256sum "$part" | awk '{ print $1 }')"; size="$(stat -c %s "$part")"
      usha=""; ubytes=""
      for _ in $(seq 1 200); do
        line="$(ext pull-sha 30 "${tssh[@]}" "$dest" "cat $RUN_DIR/image.chunk$tag.sha256 2>/dev/null" || true)"
        if [[ "$line" =~ ^sha256=([0-9a-f]{64})\ bytes=([0-9]+)$ ]]; then usha="${BASH_REMATCH[1]}"; ubytes="${BASH_REMATCH[2]}"; break; fi
        sleep 0.3
      done
      # no unit sha (never published within the poll): no ack either, a late ack would be taken for a later attempt's data
      if [ -z "$usha" ]; then log "pull-image: chunk $tag attempt $attempt: the unit published no sha256, not acking"; rc=1; continue; fi
      # the ack always carries OUR hash: a match lets the unit advance, a mismatch makes it re-serve this chunk only
      ext pull-ack 60 "${tssh[@]}" "$dest" "printf 'chunk=$n sha256=$sha\n' > $RUN_DIR/image.ack.tmp && mv -f $RUN_DIR/image.ack.tmp $RUN_DIR/image.ack" || { err "cannot write the ack"; return 1; }
      if [ "$sha" = "$usha" ] && [ "$size" = "$ubytes" ]; then rc=0; break; fi
      log "pull-image: chunk $tag attempt $attempt: sha256/bytes differ from the unit's (got $sha $size, unit '${usha:-none} ${ubytes:-none}')"
      rc=1
    done
    if [ "$rc" -ne 0 ]; then echo "IMAGE REJECTED: chunk $tag failed $IMAGE_ATTEMPTS attempts"; return 1; fi
    log "pull-image: chunk $tag ok ($size bytes)"
  done
  res=""
  for _ in $(seq 1 60); do
    res="$(ext pull-result 30 "${tssh[@]}" "$dest" "cat $F_IMAGE_RESULT 2>/dev/null" || true)"
    [[ "$res" == *$'\nEND' || "$res" == END* ]] && break
    sleep 1
  done
  printf '%s\n' "$res" >"$dir/image.result"
  image_accept "$dir" "$chunks" "$bytes_in"
}

# The acceptance checks, shared by pull-image and verify-image: image.result in <dir> must be rc=0 with END and the expected chunk
# count and bytes_in, and every part must match its sha256 and size, pass gzip's integrity test, and decompress to bytes_in in total.
image_accept() { # <dir> <chunks> <bytes_in>
  local dir="$1" chunks="$2" bytes_in="$3" res k v n tag part sha size total=0
  declare -A RS=()
  res="$(cat "$dir/image.result")" || { echo "IMAGE REJECTED: cannot read $dir/image.result"; return 1; }
  while IFS='=' read -r k v; do if [ -n "$k" ]; then RS["$k"]="$v"; fi; done <<<"$res"
  [[ "$res" == *END ]] || { echo "IMAGE REJECTED: image.result has no END line"; return 1; }
  [ "${RS[rc]:-}" = 0 ] || { echo "IMAGE REJECTED: image.result rc=${RS[rc]:-}"; return 1; }
  [ "${RS[chunks]:-}" = "$chunks" ] || { echo "IMAGE REJECTED: image.result chunks=${RS[chunks]:-?}, expected $chunks"; return 1; }
  [ "${RS[bytes_in]:-}" = "$bytes_in" ] || { echo "IMAGE REJECTED: image.result bytes_in differs from image.meta"; return 1; }
  [ "$(find "$dir" -maxdepth 1 -name 'disk.img.part*.gz' | wc -l)" -eq "$chunks" ] || { echo "IMAGE REJECTED: $dir does not hold exactly $chunks parts"; return 1; }
  for ((n = 0; n < chunks; n++)); do
    tag="$(printf '%03d' "$n")"; part="$dir/disk.img.part$tag.gz"
    [ -f "$part" ] || { echo "IMAGE REJECTED: chunk $tag is missing"; return 1; }
    sha="$(sha256sum "$part" | awk '{ print $1 }')"; size="$(stat -c %s "$part")"
    [ "$sha" = "${RS[chunk${tag}_sha256]:-}" ] || { echo "IMAGE REJECTED: chunk $tag sha256 differs from image.result"; return 1; }
    [ "$size" = "${RS[chunk${tag}_bytes]:-}" ] || { echo "IMAGE REJECTED: chunk $tag size differs from image.result"; return 1; }
    if have pigz; then ext pigz-t 600 pigz -t "$part" || { echo "IMAGE REJECTED: pigz -t failed on chunk $tag"; return 1; }; else ext gzip-t 600 gzip -t "$part" || { echo "IMAGE REJECTED: gzip -t failed on chunk $tag"; return 1; }; fi
    total=$((total + $(gzip -dc "$part" | wc -c)))
  done
  [ "$total" = "$bytes_in" ] || { echo "IMAGE REJECTED: decompressed sizes sum to $total, bytes_in is $bytes_in"; return 1; }
  chmod 0600 "$dir"/disk.img.part*.gz "$dir/image.result"
  printf 'IMAGE ACCEPTED: %s chunks, %s bytes, %s\n' "$chunks" "$bytes_in" "$dir"
}

# Read-only, Claude-run, local only: re-run the acceptance checks on an already-pulled dir against its saved image.result (pull-image
# deletes the parts at its start, so this is the way to re-check good chunks after a killed pull). Reads nothing from the host.
cmd_verify_image() {
  local date_s dir k v chunks bytes_in
  declare -A VS=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --date) [ "$#" -ge 2 ] || { err "missing value for --date"; return 2; }; date_s="$2"; shift 2 ;;
      *) err "unknown argument: $1 (usage: verify-image [--date YYYY-MM-DD])"; return 2 ;;
    esac
  done
  date_s="${date_s:-$(date +%F)}"
  [[ "$date_s" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { err "--date must be YYYY-MM-DD"; return 2; }
  dir="${M2U_BACKUP_ROOT:-$HOME/backups/giovanni-mbookair}/m2u-$date_s"
  [ -f "$dir/image.result" ] || { err "no image.result in $dir: nothing to verify"; return 1; }
  # the expected counts come from the saved result itself; image_accept still requires rc=0, END and every per-chunk sha256
  while IFS='=' read -r k v; do if [ -n "$k" ]; then VS["$k"]="$v"; fi; done <"$dir/image.result"
  chunks="${VS[chunks]:-}"; bytes_in="${VS[bytes_in]:-}"
  [[ "$chunks" =~ ^[0-9]+$ && "$bytes_in" =~ ^[0-9]+$ ]] || { err "image.result is unparsable"; return 1; }
  log "verify-image: $chunks chunks, $bytes_in bytes in $dir"
  image_accept "$dir" "$chunks" "$bytes_in"
}

# ---- root half, part 2 (Step 4): prepare a|b, run a|b, restore-sources, finish ----------------------------------------------------
F_JOURNAL="$STATE_DIR/undo.journal"
F_REBOOTS="$STATE_DIR/guard-reboots"
APT_BK="$STATE_DIR/apt-backup-pre-convert"
F_DOWNGRADE="$STATE_DIR/downgrade.resolved"
F_DOWNGRADE_B="$STATE_DIR/downgrade-b.resolved"   # stage B: the resolved Ubuntu versions of M2U_DOWNGRADE_B (prepare b, hashed into stamp-b)
F_SWITCHED="$STATE_DIR/base-files-switched"   # written BEFORE the base-files downgrade: the point of no return for restore-sources
SIM_A_DOWN="$STATE_DIR/sim-a-downgrade.txt"
SIM_A_INST="$STATE_DIR/sim-a-install.txt"
SIM_B_PURGE="$STATE_DIR/sim-b-purge.txt"
F_AUTOREMOVE_SIM="$LOG_DIR/autoremove-sim.txt"
F_FINISH_RESULT="$LOG_DIR/finish.result"
POLICY_RC_D="${M2U_POLICY_RC_D:-/usr/sbin/policy-rc.d}"
DPKG_STATUS="${M2U_DPKG_STATUS:-/var/lib/dpkg/status}"
F_UPD_CONF="$ETC/initramfs-tools/update-initramfs.conf"
F_MULTIPATH="$ETC/multipath.conf"
F_UBUNTU_SOURCES="$ETC/apt/sources.list.d/ubuntu.sources"
STAMP_MAX_AGE=1800
# Mint's own apt files, by exact name (docker.list, tailscale.list, nosnap.pref and every keyring stay). A Mint entry under any other
# name is caught afterwards by the mint-source-remains check, which fails closed.
M2U_MINT_LISTS=(official-package-repositories.list official-source-repositories.list)
M2U_MINT_PREFS=(official-extra-repositories.pref official-package-repositories.pref)
# The only essential packages the stage B purge may remove (research-host-inventory finding 1): all of them go because of mintsources.
M2U_ESSENTIAL_OK=(mintsources python3-repolib mint-common)
M2U_RDEPEND_GUARD=(network-manager openssh-server wpasupplicant)
# The install sim may remove only what the real Step 1 simulation removes, and may never pull in something that takes over networking.
M2U_INSTALL_REMV_OK=(systemd-coredump)
M2U_NET_OWNERS=(systemd-resolved cloud-init ifupdown netplan.io networkd-dispatcher resolvconf ufw dhcpcd dhcpcd-base open-iscsi)
M2U_MASK_UNITS=(apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service)
# unattended-upgrades origins `finish` sets: Ubuntu's stock set (no -updates, as in the stock file) plus the declared third parties.
# The Docker and Tailscale strings are the apt `Origin:` values from the Step 1 data block; Step 12 confirms them with apt-cache policy.
M2U_ORIGINS_UBUNTU=('${distro_id}:${distro_codename}' '${distro_id}:${distro_codename}-security' '${distro_id}ESMApps:${distro_codename}-apps-security' '${distro_id}ESM:${distro_codename}-infra-security')
M2U_ORIGINS_THIRD=('origin=Docker,codename=${distro_codename}' 'origin=Tailscale')  # Origins-Pattern syntax; Step 9/12 verify with a real unattended-upgrade --dry-run -d

PREP_STAGE=""
PREP_STARTED=0
PREP_DONE=0
PB_PRIOR_FILE=""      # prepare b: the guard-reboots content before the stage entry ("" and PB_PRIOR_HAD=0 when the file was absent)
PB_PRIOR_HAD=0
PB_PRIOR_STAGE="none"
PB_PRIOR_COUNT="0"
GATE_FAILED=()

sha_of() { local h; h="$(sha256sum "$1" 2>/dev/null | awk '{ print $1 }' || true)"; [[ "$h" =~ ^[0-9a-f]{64}$ ]] || return 1; printf '%s' "$h"; }

# Test seam: M2U_FAIL_AFTER=<action> makes prepare fail right after that journaled action (honoured only with M2U_TEST=1).
after() { # <action>
  if [ "${M2U_FAIL_AFTER:-}" = "$1" ]; then log "injected failure after $1 (M2U_FAIL_AFTER)"; chk "injected:$1" 1 "failure injected after $1"; return 1; fi
  return 0
}

step_summary() { # <label>: print the result lines, rc 1 when any is red
  local ids
  res_print
  if res_has_fail; then
    ids="$(res_failed_ids | tr '\n' ' ')"
    printf '%s RED: %s\n' "$1" "$ids"
    log "$1 verdict=RED failed: $ids"
    return 1
  fi
  printf '%s GREEN\n' "$1"
  log "$1 verdict=GREEN"
}

# Rewrite <file> keeping every line, replacing the given keys (appended in argument order when absent). create=0 refuses a missing file.
kv_set_file() { # <file> <mode> <create 0|1> key=value...
  local f="$1" mode="$2" create="$3" kv k line out="" content=""
  shift 3
  declare -A upd=()
  for kv in "$@"; do upd["${kv%%=*}"]="${kv#*=}"; done
  if [ -e "$f" ]; then
    content="$(cat "$f")" || return 1
  elif [ "$create" -ne 1 ]; then
    log "kv: $f is missing"; return 1
  fi
  if [ -n "$content" ]; then
    while IFS= read -r line; do
      k="${line%%=*}"
      if [ -n "${upd[$k]+x}" ]; then out="$out$k=${upd[$k]}"$'\n'; unset "upd[$k]"; else out="$out$line"$'\n'; fi
    done <<<"$content"
  fi
  for kv in "$@"; do
    k="${kv%%=*}"
    if [ -n "${upd[$k]+x}" ]; then out="$out$k=${upd[$k]}"$'\n'; unset "upd[$k]"; fi
  done
  printf '%s' "$out" | atomic_write "$f" "$mode"
}
kv_del_file() { # <file> <mode> key...: drop those keys; an emptied file is removed
  local f="$1" mode="$2" line key out=""
  shift 2
  [ -e "$f" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    key="${line%%=*}"
    if in_list "$key" "$@"; then continue; fi
    out="$out$line"$'\n'
  done <"$f"
  if [ -z "$out" ]; then rm -f "$f"; else printf '%s' "$out" | atomic_write "$f" "$mode"; fi
}
reboots_get() { sed -n "s/^$1=//p" "$F_REBOOTS" 2>/dev/null | head -n 1 || true; }
# guard.state is written by prepare/adopt/restore-sources (this lock) and by guard-tick, so every read-modify-write holds the same
# flock: a lost update would silently drop a mirrored count (Step 2/3/4 review items A-L8 and B-L5).
guard_kv() { # <create 0|1> key=value...
  local create="$1"
  shift
  run_dir_ready || true # created under umask 077 after a reboot: the non-root gate and pull-image must traverse it
  ( flock -w 10 8 || { log "guard.state: lock not acquired in 10 s"; exit 1; }
    kv_set_file "$F_GUARD_STATE" 0644 "$create" "$@" ) 8>"$RUN_DIR/guard-state.lock"
}
guard_mirror() { guard_kv 0 "$@"; } # the non-root view of the stage, counters and stamps
enter_stage() { # <a|b>: stage=<s> and <s>=0 in guard-reboots, mirrored
  kv_set_file "$F_REBOOTS" 0600 1 "stage=$1" "$1=0" || return 1
  guard_mirror "stage=$1" "$1=0"
}
leave_stage() { # <a|b>: remove the stage key this subcommand added and reset its mirror
  kv_del_file "$F_REBOOTS" 0600 stage "$1" || return 1
  guard_mirror stage=none "$1=0" "stamp_${1}_epoch=0"
}

conf_set() { # <file> <key> <value>: replace the key= line (or append it), atomically, keeping the mode
  local f="$1" k="$2" v="$3" m out
  m="$(stat -c %a "$f" 2>/dev/null || echo 644)"
  out="$(awk -v k="$k" -v v="$v" 'BEGIN { d = 0 } index($0, k "=") == 1 { if (!d) { print k "=" v; d = 1 }; next } { print } END { if (!d) print k "=" v }' "$f")" || return 1
  printf '%s\n' "$out" | atomic_write "$f" "$m"
}
conf_unset() { # <file> <key>
  local f="$1" k="$2" m out
  m="$(stat -c %a "$f" 2>/dev/null || echo 644)"
  out="$(awk -v k="$k" 'index($0, k "=") != 1' "$f")" || return 1
  printf '%s\n' "$out" | atomic_write "$f" "$m"
}

# Journal line "<seq> <kind> <name> prior=<v>[ extra] tag=prepare", written BEFORE the action it describes.
journal_add() { # <kind> <name> <prior> [extra]
  local seq
  if [ ! -e "$F_JOURNAL" ]; then { : >"$F_JOURNAL" && chmod 0600 "$F_JOURNAL"; } || return 1; fi
  [[ "$2" =~ ^[A-Za-z0-9._+@:/-]+$ ]] && [[ "$3" =~ ^[A-Za-z0-9._+@:/=-]+$ ]] || { log "journal: refusing an odd name or prior ($2 / $3)"; return 1; }
  seq="$(awk 'BEGIN { m = 0 } $1 + 0 > m { m = $1 + 0 } END { print m + 1 }' "$F_JOURNAL")"
  printf '%s %s %s prior=%s%s tag=prepare\n' "$seq" "$1" "$2" "$3" "${4:+ $4}" >>"$F_JOURNAL"
}

protected_names() { # exact protected names: the fixed set, every window hold and the running kernel image
  local run
  printf '%s\n' "${M2U_PROTECTED[@]}" "${HOLD_BASE[@]}" "${HOLD_KERNEL[@]}"
  run="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  if [ -n "$run" ]; then printf 'linux-image-%s\n' "$run"; fi
}
installed_names() { # installed (ii/hi) package names
  local pk st pkg
  pk="$(ext dpkg-query "$T_SHORT" dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n')" || return 1
  while IFS=' ' read -r st pkg; do
    case "$st" in ii | hi) printf '%s\n' "$pkg" ;; esac
  done <<<"$pk"
}
holds_equal() { # <window|base>: apt-mark showhold equals that expected set exactly
  local out want
  out="$(ext showhold "$T_SHORT" apt-mark showhold 2>/dev/null)" || return 1
  if [ "$1" = base ]; then want="$(printf '%s\n' "${HOLD_BASE[@]}" | sort -u)"; else want="$(printf '%s\n' "${HOLD_BASE[@]}" "${HOLD_KERNEL[@]}" | sort -u)"; fi
  [ "$(printf '%s\n' "$out" | sed '/^$/d' | sort -u)" = "$want" ]
}
root_disk_name() { # the whole-disk kernel name holding / (as image derives it)
  local src pk
  src="$(ext findmnt-source "$T_SHORT" findmnt -no SOURCE / 2>/dev/null | head -n 1 || true)"
  [ -n "$src" ] || return 1
  pk="$(ext lsblk "$T_SHORT" lsblk -no PKNAME "$src" 2>/dev/null | head -n 1 | tr -d '[:space:]' || true)"
  if [ -n "$pk" ]; then printf '%s' "$pk"; else printf '%s' "${src##*/}"; fi
}

# `systemctl mask --now` of an ACTIVE timer leaves it `failed (Result: resources, Unit to trigger vanished)`, which the gate's
# failed-units check reports; unmasking a unit that ended failed leaves that state too. Clear it; rc is logged, never fatal.
reset_failed_units() { # <label> <unit>...
  local label="$1" u rc
  shift
  for u in "$@"; do
    rc=0
    ext reset-failed 30 systemctl reset-failed "$u" >/dev/null 2>&1 || rc=$?
    log "$label: systemctl reset-failed $u rc=$rc"
  done
}
# prepare keeps PackageKit (D-Bus activated by apt's hooks) from lingering: a running packagekitd reds the gate's dpkg-lock check
# until its 300 s idle exit. A RUNTIME mask (gone at the stage reboot; prepare b applies it again) and not undone on purpose.
mask_packagekit() { # <label>
  local st src=0 rc=0
  st="$(ext is-enabled-pk "$T_SHORT" systemctl is-enabled packagekit.service 2>/dev/null)" || src=$?
  st="${st%%$'\n'*}"
  if [ -z "$st" ] && [ "$src" -eq 1 ]; then log "$1: packagekit.service does not exist, not masked"; return 0; fi
  if [ -z "$st" ]; then log "$1: packagekit.service state unknown (is-enabled rc=$src), masking anyway"; st=unknown; fi
  if [ "$st" = masked ]; then log "$1: packagekit.service is already masked"; return 0; fi
  ext mask-pk 60 systemctl mask --runtime --now packagekit.service >/dev/null 2>&1 || rc=$?
  log "$1: systemctl mask --runtime --now packagekit.service rc=$rc (state before: ${st:0:20})"
  reset_failed_units "$1" packagekit.service
  return 0
}

# Run the non-root gate in a child (it reads only world-readable files). 0 = green. With tolerate=1 a result whose only red id is
# gate-root-stale counts as green (run a|b follow a prepare that just proved a fresh gate-root and a stamp bounds the age).
run_gate() { # <expect> [tolerate]
  local expect="$1" tol="${2:-0}" out rc=0 id n_other=0
  GATE_FAILED=()
  if [ ! -x "$INSTALLED" ]; then chk gate-red 1 "$INSTALLED is not executable, cannot run the gate"; return 1; fi
  if [ "$STEP_REHEARSAL" -eq 1 ]; then
    log "gate --expect $expect: run with --rehearsal (the step was started with --rehearsal)"
    out="$(ext "gate-$expect" 900 "$INSTALLED" gate --expect "$expect" --rehearsal 2>&1)" || rc=$?
  else
    out="$(ext "gate-$expect" 900 "$INSTALLED" gate --expect "$expect" 2>&1)" || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then return 0; fi
  if [ "$rc" -ne 1 ]; then GATE_FAILED=("gate-rc$rc"); chk gate-red 1 "gate --expect $expect exited $rc: ${out:0:160}"; return 1; fi
  while IFS= read -r id; do
    if [ -n "$id" ]; then GATE_FAILED+=("$id"); fi
    if [ -n "$id" ] && [ "$id" != gate-root-stale ]; then n_other=$((n_other + 1)); fi
  done < <(sed -n 's/^FAIL \([^ ]*\) .*/\1/p' <<<"$out")
  if [ "$tol" = 1 ] && [ "${#GATE_FAILED[@]}" -gt 0 ] && [ "$n_other" -eq 0 ]; then
    log "gate --expect $expect: only gate-root-stale is red, accepted (the stamp bounds the age)"
    GATE_FAILED=()
    return 0
  fi
  chk gate-red 1 "gate --expect $expect is red: ${GATE_FAILED[*]:-?}"
  local g
  for g in "${GATE_FAILED[@]}"; do
    case "$g" in gate-root*) chk gate-root-red 1 "the gate-root result is red or stale ($g): rerun gate-root --expect $expect"; break ;; esac
  done
  return 1
}

# ---- simulations and their guard --------------------------------------------------------------------------------------------------
run_sim() { # <outfile> <apt-get args...>: apt-get -s into the file; rc != 0 is red
  local out="$1" rc=0 id
  shift
  id="sim-failed:$(basename "$out" .txt)"
  ext apt-sim 900 apt-get -s "$@" >"$out" 2>&1 || rc=$?
  chmod 0600 "$out" 2>/dev/null || true
  if [ "$rc" -ne 0 ]; then chk "$id" 1 "apt-get -s $* exited $rc: $(tail -n 3 "$out" 2>/dev/null | tr '\n' ' ' | cut -c1-160)"; return 1; fi
}
sim_entries() { awk '/^(Inst|Remv|Purg) / { n = $2; sub(/:[A-Za-z0-9-]+$/, "", n); print $1, n }' "$1"; }
sim_essential() { # names in the "essential packages will be removed" warning block
  awk '/^WARNING: The following essential packages will be removed/ { f = 1; next }
       f && /^[0-9]+ upgraded,/ { f = 0 }
       f && /^This should NOT/ { next }
       f { sub(/\(due to .*\)/, ""); for (i = 1; i <= NF; i++) print $i }' "$1"
}
sim_bytes() { # archives to fetch plus additional disk space, in bytes (0 when the sim prints neither line)
  awk 'function tob(s,  q, u, m) { gsub(/,/, "", s); split(s, q, " "); u = q[2]; m = 1
         if (u == "kB") m = 1000; else if (u == "MB") m = 1000000; else if (u == "GB") m = 1000000000; else if (u == "TB") m = 1000000000000; else if (u != "B") m = 1000000000000000
         return q[1] * m }
       /^Need to get / { s = $0; sub(/^Need to get /, "", s); sub(/ of archives.*/, "", s); n = split(s, p, "/"); dl = tob(p[n]) }
       /^After this operation, .* of additional disk space will be used/ { s = $0; sub(/^After this operation, /, "", s); sub(/ of additional.*/, "", s); add = tob(s) }
       END { printf "%.0f\n", dl + add }' "$1"
}
# The simulation guard. kind = downgrade|install|purge. Every guard that is red gets its own id; returns 1 when any is.
sim_guard() { # <kind> <file>
  local kind="$1" f="$2" verb name avail bytes nbad=0 n rdn rline n_inst=0 n_rm=0 sum_inst sum_rm
  local prot=() held=() p_remv=() h_inst=() b_inst=() scope=() ess=() ess_bad=() removed=() rd=()
  mapfile -t prot < <(protected_names)
  held=("${HOLD_BASE[@]}" "${HOLD_KERNEL[@]}")
  if ! grep -qE '^[0-9]+ upgraded, [0-9]+ newly installed' "$f"; then chk "sim-unparsable:$kind" 1 "the $kind simulation has no summary line"; return 1; fi
  while read -r verb name; do
    [ -n "$name" ] || continue
    case "$verb" in
      Remv | Purg)
        if in_list "$name" "${prot[@]}"; then p_remv+=("$name"); fi
        removed+=("$name") ;;
      Inst)
        if in_list "$name" "${held[@]}" && ! in_list "$name" "${M2U_DOWNGRADE[@]}"; then h_inst+=("$name"); fi
        if [[ "$name" =~ ^(grub|shim|linux-|initramfs-tools) ]]; then b_inst+=("$name"); fi ;;
    esac
    case "$kind" in
      downgrade) if ! in_list "$name" "${M2U_DOWNGRADE[@]}"; then scope+=("$name"); fi ;;
      purge) if [ "$verb" != Inst ] && ! in_list "$name" "${M2U_PURGE[@]}"; then scope+=("$name"); fi
             # the stage-B transaction also downgrades the M2U_DOWNGRADE_B names (and installs nothing else)
             if [ "$verb" = Inst ] && ! in_list "$name" "${M2U_DOWNGRADE_B[@]}"; then scope+=("$name"); fi
             # ... and only an INSTALLED one: apt prints "Inst <name> [<old version>]" for a change, no bracket for a fresh install
             if [ "$verb" = Inst ] && ! grep -qF -- "Inst $name [" "$f"; then scope+=("$name"); fi ;;
      grubpurge) if [ "$verb" != Inst ] && ! in_list "$name" "${M2U_GRUB_PURGE[@]}"; then scope+=("$name"); fi # adopt-initramfs: the grub theme packages only
                 if [ "$verb" = Inst ]; then scope+=("$name"); fi ;;
      uu) if [ "$verb" != Inst ]; then scope+=("$name"); fi ;; # finish installs unattended-upgrades and its required deps only: nothing may be removed
      install) if [ "$verb" != Inst ] && ! in_list "$name" "${M2U_INSTALL_REMV_OK[@]}"; then scope+=("$name"); fi
               if [ "$verb" = Inst ] && in_list "$name" "${M2U_NET_OWNERS[@]}"; then scope+=("$name"); fi ;;
    esac
    if [ "$verb" = Inst ]; then n_inst=$((n_inst + 1)); else n_rm=$((n_rm + 1)); fi
  done < <(sim_entries "$f")
  # "N upgraded, M newly installed[, D downgraded][, R reinstalled], K to remove": a stage-B transaction prints the downgraded part
  sum_inst="$(awk '/^[0-9]+ upgraded, [0-9]+ newly installed/ { t = 0; if (match($0, /[0-9]+ upgraded/)) t += substr($0, RSTART, RLENGTH) + 0
    if (match($0, /[0-9]+ newly installed/)) t += substr($0, RSTART, RLENGTH) + 0
    if (match($0, /[0-9]+ downgraded/)) t += substr($0, RSTART, RLENGTH) + 0
    if (match($0, /[0-9]+ reinstalled/)) t += substr($0, RSTART, RLENGTH) + 0
    print t; exit }' "$f")"
  sum_rm="$(awk '/^[0-9]+ upgraded, [0-9]+ newly installed/ { if (match($0, /[0-9]+ to remove/)) { print substr($0, RSTART, RLENGTH) + 0 } else { print "x" }; exit }' "$f")"
  if [ "$n_inst" -eq "$sum_inst" ] && [ "$n_rm" -eq "$sum_rm" ]; then chk "sim-count:$kind" 0 "the $kind sim lists $n_inst Inst and $n_rm Remv/Purg lines, as its summary says"
  else chk "sim-count-mismatch:$kind" 1 "the $kind sim lists $n_inst Inst / $n_rm Remv+Purg lines but its summary says $sum_inst / $sum_rm"; nbad=1; fi
  if [ "${#p_remv[@]}" -eq 0 ]; then chk protected-remv 0 "no protected package is removed or purged ($kind)"; else chk protected-remv 1 "$kind sim removes protected: $(join_by , "${p_remv[@]:0:10}")"; nbad=1; fi
  if [ "${#h_inst[@]}" -eq 0 ]; then chk held-inst 0 "no held package is installed beyond the downgrade names ($kind)"; else chk held-inst 1 "$kind sim installs held: $(join_by , "${h_inst[@]:0:10}")"; nbad=1; fi
  if [ "${#b_inst[@]}" -eq 0 ]; then chk boot-package-inst 0 "no grub/shim/linux/initramfs-tools package is installed ($kind)"; else chk boot-package-inst 1 "$kind sim installs boot packages: $(join_by , "${b_inst[@]:0:10}")"; nbad=1; fi
  if [ "${#scope[@]}" -gt 0 ]; then chk "${kind}-scope" 1 "$kind sim touches names outside its list: $(join_by , "${scope[@]:0:10}")"; nbad=1; fi
  mapfile -t ess < <(sim_essential "$f")
  for n in "${ess[@]}"; do
    [ -n "$n" ] || continue
    if [ "$kind" != purge ] || ! in_list "$n" "${M2U_ESSENTIAL_OK[@]}"; then ess_bad+=("$n"); fi
  done
  if [ "${#ess_bad[@]}" -eq 0 ]; then chk essential 0 "essential removals ($kind) are within the scoped set (${#ess[@]})"; else chk essential-unexpected 1 "$kind sim removes essential packages outside the scoped set: $(join_by , "${ess_bad[@]:0:10}")"; nbad=1; fi
  avail="$(ext df "$T_SHORT" df -B1 --output=avail / 2>/dev/null | tail -n 1 | tr -d '[:space:]' || true)"
  bytes="$(sim_bytes "$f")"
  if ! [[ "$avail" =~ ^[0-9]+$ ]] || ! [[ "$bytes" =~ ^[0-9]+$ ]]; then chk size 1 "cannot compare the $kind sim size ($bytes) with the free space ($avail)"; nbad=1
  elif [ $((bytes * 5)) -lt "$avail" ]; then chk size 0 "$kind sim needs $bytes bytes, under 20% of the $avail free"
  else chk size 1 "$kind sim needs $bytes bytes, 20% or more of the $avail bytes free"; nbad=1; fi
  if [ "$kind" = purge ]; then
    for rdn in "${M2U_RDEPEND_GUARD[@]}"; do
      if ! rline="$(ext rdepends 60 apt-cache rdepends --installed "$rdn" 2>&1)"; then chk rdepend 1 "apt-cache rdepends --installed $rdn failed: ${rline:0:120}"; nbad=1; continue; fi
      mapfile -t rd < <(sed -n '/^Reverse Depends:/,$p' <<<"$rline" | sed '1d; s/^[ |]*//; s/:.*$//; /^$/d')
      for n in "${rd[@]}"; do
        # a reverse dependency whose EXACT name is in M2U_PURGE leaves on purpose; anything else removed stays red.
        # Safe only because every M2U_RDEPEND_GUARD name is also protected (a removed guarded package is red via protected-remv).
        if in_list "$n" "${removed[@]}" && ! in_list "$n" "${M2U_PURGE[@]}"; then chk rdepend 1 "the purge removes $n, a reverse dependency of $rdn"; nbad=1; fi
      done
    done
    if ! res_has_fail_id rdepend; then chk rdepend 0 "no reverse dependency of ${M2U_RDEPEND_GUARD[*]} is removed"; fi
  fi
  return "$nbad"
}
res_has_fail_prefix() { local r; for r in "${RES[@]}"; do [[ "$r" == "FAIL|$1"* ]] && return 0; done; return 1; }
res_has_fail_id() { local r; for r in "${RES[@]}"; do [[ "$r" == "FAIL|$1|"* ]] && return 0; done; return 1; }

# Resolve each M2U_DOWNGRADE name from apt-cache policy: the highest version offered by the Ubuntu archive. Writes downgrade.resolved.
resolve_downgrade() { # <out file> <journal 1|0> <names...>
  local n pol ver out="" nbad=0 outf="$1" jrn="$2"
  shift 2
  for n in "$@"; do
    if ! pol="$(ext apt-cache-policy 60 apt-cache policy "$n" 2>&1)"; then chk "downgrade-policy:$n" 1 "apt-cache policy $n failed: ${pol:0:120}"; nbad=1; continue; fi
    ver="$(awk '/^( \*\*\* |     )[^ ]+ [0-9]+$/ { ver = $(NF - 1); next }
                /^        [0-9]+ / && ver != "" { if ($0 ~ /(archive|security)\.ubuntu\.com\/ubuntu noble(-updates|-security)?\//) { print ver; exit } }' <<<"$pol")"
    if [[ "$ver" =~ ^[A-Za-z0-9.+~:-]+$ ]]; then out="$out$n=$ver"$'\n'; else chk "downgrade-no-candidate:$n" 1 "$n has no candidate from the Ubuntu archive"; nbad=1; fi
  done
  [ "$nbad" -eq 0 ] || return 1
  if [ "$jrn" = 1 ]; then journal_add rm "$outf" absent || return 1; fi
  printf '%s' "$out" | atomic_write "$outf" 0600 || return 1
  chk downgrade-resolved 0 "resolved: $(tr '\n' ' ' <"$outf")"
}

# The one stage-B apt transaction: downgrade the M2U_DOWNGRADE_B names to their resolved Ubuntu versions and purge M2U_PURGE
# (`name-` with --purge). prepare b simulates it, run b re-simulates and runs exactly these arguments. Fills B_ARGS.
B_ARGS=()
build_b_args() {
  local kv n
  B_ARGS=(--allow-remove-essential --allow-downgrades --no-install-recommends --purge install)
  while IFS= read -r kv; do [ -n "$kv" ] && B_ARGS+=("$kv"); done <"$F_DOWNGRADE_B"
  for n in "${M2U_PURGE[@]}"; do B_ARGS+=("$n-"); done
}

# ---- stamps ---------------------------------------------------------------------------------------------------------------------------
stamp_value() { sed -n "s/^$2=//p" "$1" 2>/dev/null | head -n 1 || true; }
stamp_files() { # <s>: key=path pairs the stamp hashes
  if [ "$1" = a ]; then printf '%s\n' "ubuntu_sources=$F_UBUNTU_SOURCES" "downgrade_resolved=$F_DOWNGRADE" "sim_downgrade=$SIM_A_DOWN" "sim_install=$SIM_A_INST" "dpkg_status=$DPKG_STATUS"
  else printf '%s\n' "ubuntu_sources=$F_UBUNTU_SOURCES" "downgrade_b_resolved=$F_DOWNGRADE_B" "sim_purge=$SIM_B_PURGE" "dpkg_status=$DPKG_STATUS"; fi
}
stamp_write() { # <s>
  local s="$1" kv sha out
  out="epoch=$(now)"$'\n'
  while IFS= read -r kv; do
    sha="$(sha_of "${kv#*=}")" || { log "stamp: cannot hash ${kv#*=}"; return 1; }
    out="$out${kv%%=*}=$sha"$'\n'
  done < <(stamp_files "$s")
  printf '%s' "$out" | atomic_write "$STATE_DIR/stamp-$s" 0600
}
stamp_check() { # <s>: 0 when the stamp is fresh and every hash matches
  local s="$1" f="$STATE_DIR/stamp-$1" e kv want got nbad=0
  if [ ! -r "$f" ]; then chk stamp-missing 1 "no stamp-$s: run prepare $s first"; return 1; fi
  e="$(stamp_value "$f" epoch)"
  if ! epoch_age_ok "$e" "$STAMP_MAX_AGE"; then chk stamp-stale 1 "stamp-$s is $(epoch_age "$e")s old (max ${STAMP_MAX_AGE}s): rerun prepare $s"; return 1; fi
  while IFS= read -r kv; do
    want="$(stamp_value "$f" "${kv%%=*}")"; got="$(sha_of "${kv#*=}" || true)"
    if [ -z "$want" ] || [ "$want" != "$got" ]; then chk "stamp-mismatch:${kv%%=*}" 1 "${kv#*=} differs from what prepare $s stamped"; nbad=1; fi
  done < <(stamp_files "$s")
  [ "$nbad" -eq 0 ] || return 1
  chk stamp-ok 0 "stamp-$s is $(epoch_age "$e")s old and every hash matches"
}

# ---- the journal undo (prepare a's rollback; restore-sources uses the same function) -----------------------------------------------
UNDO_UPDATE_FAILED=0
undo_prepare() { # in-process: no lock taken (the caller holds busy.lock). Newest first; rc 1 when a step failed (its journal lines stay)
  local lines=() ln seq kind name rest prior sha rc=0 need_update=0 autos=() unholds=()
  if [ -r "$F_JOURNAL" ]; then mapfile -t lines < <(awk '/ tag=prepare$/' "$F_JOURNAL" | sort -rn -k1,1); fi
  for ln in "${lines[@]}"; do
    [ -n "$ln" ] || continue
    read -r seq kind name rest <<<"$ln"
    prior="${rest#prior=}"; prior="${prior%% *}"
    sha=""; [[ "$rest" =~ sha=([0-9a-f]{64}) ]] && sha="${BASH_REMATCH[1]}"
    log "undo: $seq $kind $name prior=$prior"
    case "$kind" in
      stage) leave_stage "$name" || { log "undo: cannot remove the stage key $name"; rc=1; } ;;
      snapshot) ;;
      mask)
        if [ "$prior" != masked ]; then
          ext unmask 60 systemctl unmask "$name" || { log "undo: unmask $name failed"; rc=1; }
          reset_failed_units undo "$name"
          # `mask --now` also stopped the timer: bring an enabled one back
          if [ "$prior" = enabled ] && [[ "$name" == *.timer ]]; then ext start-timer 60 systemctl start "$name" || { log "undo: start $name failed"; reset_failed_units undo "$name"; rc=1; }; fi
        fi ;;
      manual) autos+=("$name") ;;
      hold) unholds+=("$name") ;;
      conf)
        if [ "$prior" = absent ]; then conf_unset "$ETC/$name" update_initramfs || rc=1; else conf_set "$ETC/$name" update_initramfs "$prior" || rc=1; fi ;;
      blacklist)
        if [ "$prior" = absent ]; then rm -f "$F_MULTIPATH" || rc=1
        elif ! cp -a -- "$APT_BK/etc/multipath.conf" "$F_MULTIPATH"; then log "undo: cannot restore multipath.conf"; rc=1; fi ;;
      move)
        need_update=1
        if [ ! -e "$ETC/$name" ]; then
          if ! cp -a -- "$APT_BK/etc/$name" "$ETC/$name"; then log "undo: cannot restore $name from $APT_BK"; rc=1; continue; fi
        fi
        if [ -n "$sha" ] && [ "$(sha_of "$ETC/$name" || true)" != "$sha" ]; then log "undo: $name differs from its journaled hash"; rc=1; fi ;;
      rm) rm -f -- "$name" || rc=1 ;;
      update) need_update=1 ;;
      *) log "undo: unknown journal kind $kind"; rc=1 ;;
    esac
  done
  if [ "${#autos[@]}" -gt 0 ]; then ext apt-mark-auto 120 apt-mark auto "${autos[@]}" >/dev/null || { log "undo: apt-mark auto failed"; rc=1; }; fi
  if [ "${#unholds[@]}" -gt 0 ]; then ext apt-mark-unhold 120 apt-mark unhold "${unholds[@]}" >/dev/null || { log "undo: apt-mark unhold failed"; rc=1; }; fi
  if [ "$need_update" -eq 1 ]; then
    ext apt-update 600 apt-get update >/dev/null 2>&1 || { log "undo: apt-get update failed (the sources are restored; the package lists stay stale until the next update)"; UNDO_UPDATE_FAILED=1; }
  fi
  if [ "$rc" -eq 0 ] && [ -e "$F_JOURNAL" ]; then
    awk '!/ tag=prepare$/' "$F_JOURNAL" | atomic_write "$F_JOURNAL" 0600 || rc=1
  fi
  return "$rc"
}

# ---- prepare a ---------------------------------------------------------------------------------------------------------------------
take_apt_backup() {
  local rel
  if [ -e "$APT_BK/.complete" ]; then log "prepare: reusing the one-time $APT_BK"; return 0; fi
  rm -rf "$APT_BK"
  mkdir -p "$APT_BK/etc" && chmod 0700 "$APT_BK" || return 1
  for rel in apt os-release lsb-release issue issue.net linuxmint initramfs-tools/update-initramfs.conf multipath.conf multipath; do
    if [ ! -e "$ETC/$rel" ] && [ ! -L "$ETC/$rel" ]; then continue; fi
    mkdir -p "$APT_BK/etc/$(dirname "$rel")" || return 1
    ext cp-apt-backup 120 cp -a -- "$ETC/$rel" "$APT_BK/etc/$rel" || { log "prepare: backup of $rel failed"; return 1; }
  done
  if [ -d "$KEYRINGS" ]; then ext cp-keyrings-backup 60 cp -a -- "$KEYRINGS" "$APT_BK/keyrings" || return 1; fi
  : >"$APT_BK/.complete"
}

ubuntu_sources_text() {
  printf '%s\n' \
    'Types: deb' 'URIs: http://archive.ubuntu.com/ubuntu/' 'Suites: noble noble-updates noble-backports' \
    'Components: main restricted universe multiverse' 'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg' '' \
    'Types: deb' 'URIs: http://security.ubuntu.com/ubuntu/' 'Suites: noble-security' \
    'Components: main restricted universe multiverse' 'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg'
}

# Mint entries left in any active apt source after the move (fail closed: a Mint list under an unexpected name is red here)
mint_source_remains() {
  local f hits=() body
  for f in "$ETC/apt/sources.list" "$ETC/apt/sources.list.d"/*; do
    [ -f "$f" ] || continue
    body="$(grep -v '^[[:space:]]*#' "$f" || true)"
    if grep -qiE 'linuxmint\.com' <<<"$body"; then hits+=("${f##*/}"); fi
  done
  if [ "${#hits[@]}" -gt 0 ]; then chk mint-source-remains 1 "Mint entries remain in: $(join_by , "${hits[@]}")"; return 1; fi
}

prepare_a_checks() { # every refusal, with no action taken; fills RES
  local bp l k
  declare -A G=()
  if ! run_gate pre; then :; fi
  if [ -r "$F_GATE_ROOT" ] && grep -qE '^SKIP (boot-hash-prebootprep|saved-entry-prebootprep)' "$F_GATE_ROOT"; then
    chk gate-root-skipped 1 "gate-root.result is green only through the SKIP ids (bootprep has not run): run bootprep, then gate-root --expect pre"
  fi
  if [ ! -r "$F_BOOTPREP" ]; then chk bootprep-not-run 1 "$F_BOOTPREP is absent: run bootprep first"
  else
    bp=0
    grep -qx 'rc=0' "$F_BOOTPREP" || bp=1
    if grep -qE '^FAIL( |$)' "$F_BOOTPREP"; then bp=1; fi
    l="$(sed '/^$/d' "$F_BOOTPREP" | tail -n 1)"
    [ "$l" = END ] || bp=1
    if [ "$bp" -eq 0 ]; then chk bootprep 0 "bootprep.result is green"; else chk bootprep-red 1 "bootprep.result is red (needs rc=0, no FAIL line, a terminating END)"; fi
  fi
  kv_load "$F_GUARD_STATE" G || true
  if [ "${G[mode]:-}" = armed ]; then chk guard-armed 0 "m2u-guard is armed"; else chk guard-not-armed 1 "m2u-guard mode is '${G[mode]:-unknown}', must be armed (not observe)"; fi
  k="$(reboots_get stage)"
  if [ -n "$k" ]; then chk stage-already-set 1 "guard-reboots already has stage=$k: restore-sources first"; fi
  if [ -e "$F_UBUNTU_SOURCES" ]; then chk ubuntu-sources-exists 1 "$F_UBUNTU_SOURCES already exists"; fi
  if [ ! -r "$KEYRINGS/ubuntu-archive-keyring.gpg" ]; then chk ubuntu-keyring-missing 1 "$KEYRINGS/ubuntu-archive-keyring.gpg is missing"; fi
  if ! grep -q '^update_initramfs=' "$F_UPD_CONF" 2>/dev/null; then chk freeze-conf-missing 1 "$F_UPD_CONF has no update_initramfs= line"; fi
  if ! root_disk_name >/dev/null; then chk root-disk 1 "cannot derive the whole-disk name holding /"; fi
  [ -e "$F_JOURNAL" ] && grep -q ' tag=prepare$' "$F_JOURNAL" && chk journal-dirty 1 "undo.journal still holds prepare lines: run restore-sources" || true
}

prepare_a_actions() {
  local u st p held run_disk f rel sha out dl
  local masks=() want=() autos=() prot=() inst=() auto_all=() ver_line masked_now=()
  PREP_STARTED=1
  # 1. stage
  journal_add stage a absent || return 1
  enter_stage a || { chk stage-entry 1 "cannot enter stage a"; return 1; }
  after stage || return 1
  # 2. the one-time apt backup (taken before any change below, so it is the undo source)
  journal_add snapshot apt-backup-pre-convert "$([ -e "$APT_BK/.complete" ] && echo present || echo absent)" || return 1
  take_apt_backup || { chk apt-backup 1 "cannot take $APT_BK"; return 1; }
  after backup || return 1
  # 3. mask the apt timers and any mintupdate timer
  masks=("${M2U_MASK_UNITS[@]}")
  while read -r u _; do if [[ "$u" =~ ^mintupdate[A-Za-z0-9._@-]*\.timer$ ]]; then masks+=("$u"); fi; done < <(ext list-unit-files "$T_SHORT" systemctl list-unit-files 'mintupdate*.timer' --no-legend --plain --no-pager 2>/dev/null || true)
  for u in "${masks[@]}"; do
    st="$(ext is-enabled "$T_SHORT" systemctl is-enabled "$u" 2>/dev/null | head -n 1 || true)"
    if [ -z "$st" ]; then log "prepare: $u does not exist, not masked"; continue; fi
    [[ "$st" =~ ^[a-z-]+$ ]] || st=unknown
    journal_add mask "$u" "$st" || return 1
    if [ "$st" != masked ]; then ext mask 60 systemctl mask --now "$u" >/dev/null 2>&1 || { chk mask 1 "systemctl mask $u failed"; return 1; }; masked_now+=("$u"); fi
  done
  if [ "${#masked_now[@]}" -gt 0 ]; then reset_failed_units "prepare a" "${masked_now[@]}"; fi
  after masks || return 1
  # 4. the window holds must be there (backup applies them); add any missing one
  held="$(ext showhold "$T_SHORT" apt-mark showhold 2>/dev/null)" || return 1
  for p in "${HOLD_BASE[@]}" "${HOLD_KERNEL[@]}"; do
    if grep -qxF -- "$p" <<<"$held"; then continue; fi
    journal_add hold "$p" unheld || return 1
    ext apt-mark-hold 60 apt-mark hold "$p" >/dev/null || { chk hold 1 "apt-mark hold $p failed"; return 1; }
  done
  after holds || return 1
  # 5. mark the installed protected names manual (journal which were auto)
  mapfile -t prot < <(protected_names | sort -u)
  mapfile -t inst < <(installed_names)
  mapfile -t auto_all < <(ext showauto 60 apt-mark showauto 2>/dev/null || true)
  for p in "${prot[@]}"; do
    if in_list "$p" "${inst[@]}" && in_list "$p" "${auto_all[@]}"; then autos+=("$p"); fi
  done
  for p in "${autos[@]}"; do journal_add manual "$p" auto || return 1; done
  if [ "${#autos[@]}" -gt 0 ]; then ext apt-mark-manual 120 apt-mark manual "${autos[@]}" >/dev/null || { chk manual 1 "apt-mark manual failed"; return 1; }; fi
  after manual || return 1
  # 6. freeze initramfs updates
  st="$(sed -n 's/^update_initramfs=//p' "$F_UPD_CONF")"
  st="${st%%$'\n'*}"
  journal_add conf "${F_UPD_CONF#"$ETC"/}" "${st:-absent}" || return 1
  conf_set "$F_UPD_CONF" update_initramfs no || { chk freeze 1 "cannot set update_initramfs=no"; return 1; }
  after freeze || return 1
  # 7. multipath blacklist for the root disk
  run_disk="$(root_disk_name)" || return 1
  [[ "$run_disk" =~ ^[A-Za-z0-9._-]+$ ]] || { chk root-disk 1 "odd root disk name"; return 1; }
  journal_add blacklist multipath.conf "$([ -e "$F_MULTIPATH" ] && echo present || echo absent)" || return 1
  printf '# m2u: keep multipath-tools off the root disk\nblacklist {\n    devnode "^%s$"\n}\n' "$run_disk" | atomic_write "$F_MULTIPATH" 0644 || { chk blacklist 1 "cannot write $F_MULTIPATH"; return 1; }
  after blacklist || return 1
  # 8. move Mint's lists and pins into the backup (it already holds a byte copy; the journal keeps the hash)
  for rel in "${M2U_MINT_LISTS[@]/#/apt/sources.list.d/}" "${M2U_MINT_PREFS[@]/#/apt/preferences.d/}"; do
    [ -e "$ETC/$rel" ] || continue
    sha="$(sha_of "$ETC/$rel")" || return 1
    [ "$(sha_of "$APT_BK/etc/$rel" || true)" = "$sha" ] || { chk apt-backup 1 "the backup copy of $rel does not match"; return 1; }
    journal_add move "$rel" moved "sha=$sha" || return 1
    rm -f -- "$ETC/$rel" || return 1
  done
  mint_source_remains || return 1
  after sources-move || return 1
  # 9. ubuntu.sources
  journal_add rm "$F_UBUNTU_SOURCES" absent || return 1
  ubuntu_sources_text | atomic_write "$F_UBUNTU_SOURCES" 0644 || { chk ubuntu-sources 1 "cannot write $F_UBUNTU_SOURCES"; return 1; }
  after ubuntu-sources || return 1
  # 10. apt-get update: rc 0 and no Err: line
  journal_add update apt-get absent || return 1
  out="$(ext apt-update 600 apt-get update 2>&1)" || { chk apt-update 1 "apt-get update failed: $(printf '%s' "$out" | tail -n 2 | tr '\n' ' ' | cut -c1-160)"; return 1; }
  if grep -q '^Err:' <<<"$out"; then chk apt-update-err 1 "apt-get update reported: $(grep -m2 '^Err:' <<<"$out" | tr '\n' ' ' | cut -c1-160)"; return 1; fi
  chk apt-update 0 "apt-get update rc 0, no Err: line"
  after update || return 1
  # 11. resolve the downgrade versions
  resolve_downgrade "$F_DOWNGRADE" 1 "${M2U_DOWNGRADE[@]}" || return 1
  after resolve || return 1
  # 12. the simulations and their guard
  while IFS= read -r ver_line; do dl="${dl:-}${ver_line%%=*}=${ver_line#*=} "; done <"$F_DOWNGRADE"
  journal_add rm "$SIM_A_DOWN" absent || return 1
  journal_add rm "$SIM_A_INST" absent || return 1
  # shellcheck disable=SC2086 # dl is a list of name=version words
  run_sim "$SIM_A_DOWN" -y --allow-downgrades --no-install-recommends install $dl || return 1
  run_sim "$SIM_A_INST" -y --no-install-recommends install "${M2U_INSTALL_SET[@]}" || return 1
  after sims || return 1
  sim_guard downgrade "$SIM_A_DOWN" || return 1
  sim_guard install "$SIM_A_INST" || return 1
  mask_packagekit "prepare a"
  return 0
}

prepare_a() {
  prepare_a_checks
  if res_has_fail; then return 1; fi
  prepare_a_actions || return 1
  # 13. the stamp (journaled first), mirrored
  journal_add rm "$STATE_DIR/stamp-a" absent || return 1
  stamp_write a || { chk stamp 1 "cannot write stamp-a"; return 1; }
  guard_mirror "stamp_a_epoch=$(stamp_value "$STATE_DIR/stamp-a" epoch)" || { chk stamp 1 "cannot mirror stamp_a_epoch"; return 1; }
  chk stamp 0 "stamp-a written, valid for ${STAMP_MAX_AGE}s: run prepare's next step (run a)"
}

# ---- prepare b ---------------------------------------------------------------------------------------------------------------------
prepare_b_restore() { # a red after the stage entry: put guard-reboots and its mirror back exactly as they were
  if [ "$PB_PRIOR_HAD" -eq 1 ]; then printf '%s' "$PB_PRIOR_FILE" | atomic_write "$F_REBOOTS" 0600 || log "prepare b: cannot restore $F_REBOOTS"
  else rm -f "$F_REBOOTS"; fi
  guard_mirror "stage=$PB_PRIOR_STAGE" "b=$PB_PRIOR_COUNT" || log "prepare b: cannot restore the guard.state mirror"
}
prepare_b() {
  local st g
  declare -A G=()
  rm -f "$SIM_B_PURGE"
  run_gate a-post || true
  st="$(reboots_get stage)"
  case "$st" in a | b) ;; *) chk stage-not-a 1 "guard-reboots stage is '${st:-none}', prepare b needs stage a (or a rerun at b)" ;; esac
  if [ ! -r "$F_UBUNTU_SOURCES" ]; then chk ubuntu-sources-missing 1 "$F_UBUNTU_SOURCES is missing: stage A has not run"; fi
  if res_has_fail; then return 1; fi
  rm -f "$F_DOWNGRADE_B"
  resolve_downgrade "$F_DOWNGRADE_B" 0 "${M2U_DOWNGRADE_B[@]}" || return 1
  build_b_args
  run_sim "$SIM_B_PURGE" -y "${B_ARGS[@]}" || return 1
  sim_guard purge "$SIM_B_PURGE" || return 1
  mask_packagekit "prepare b"
  # only now enter stage b: a red above never held reboot authority
  if [ -e "$F_REBOOTS" ]; then PB_PRIOR_HAD=1; PB_PRIOR_FILE="$(cat "$F_REBOOTS"; printf x)"; PB_PRIOR_FILE="${PB_PRIOR_FILE%x}"; else PB_PRIOR_HAD=0; PB_PRIOR_FILE=""; fi
  kv_load "$F_GUARD_STATE" G || true
  PB_PRIOR_STAGE="${G[stage]:-none}"; PB_PRIOR_COUNT="${G[b]:-0}"
  PREP_STARTED=1
  enter_stage b || { chk stage-entry 1 "cannot enter stage b"; return 1; }
  after stage-b || return 1
  stamp_write b || { chk stamp 1 "cannot write stamp-b"; return 1; }
  guard_mirror "stamp_b_epoch=$(stamp_value "$STATE_DIR/stamp-b" epoch)" || { chk stamp 1 "cannot mirror stamp_b_epoch"; return 1; }
  chk stamp 0 "stamp-b written, valid for ${STAMP_MAX_AGE}s"
}

prepare_cleanup() { # a red (or an abnormal exit) in prepare: undo what this run did
  if [ "$PREP_STAGE" = a ]; then
    if [ "$PREP_STARTED" -eq 1 ]; then
      log "prepare a: red, undoing the journaled actions"
      if undo_prepare; then chk undo 0 "prepare a undone: the box is back in the pre state"; else chk undo-failed 1 "the undo failed: run restore-sources (the journal keeps its lines)"; fi
    fi
  else
    if [ "$PREP_STARTED" -eq 1 ]; then log "prepare b: red after the stage entry, restoring guard-reboots"; prepare_b_restore; fi
    if [ -e "$STATE_DIR/stamp-b" ]; then rm -f "$STATE_DIR/stamp-b"; guard_mirror stamp_b_epoch=0 || true; fi
    rm -f "$SIM_B_PURGE" "$F_DOWNGRADE_B"
  fi
}
prepare_exit() { # EXIT trap: an abnormal end (signal, set -e abort) undoes like a red
  local rc=$?
  trap - EXIT
  # a dropped ssh session sends HUP then TERM: the undo must run to its end, and a dead pty must not kill it (stdout/stderr go to the log)
  trap '' INT TERM HUP PIPE
  exec >>"$LOG_DIR/host-mint-convert.log" 2>&1 || true
  if [ "$PREP_DONE" -eq 0 ]; then log "prepare $PREP_STAGE: ended abnormally (rc=$rc)"; prepare_cleanup; fi
}

cmd_prepare() {
  local s="${1:-}" rc=0
  case "$s" in a | b) ;; *) err "usage: prepare a|b"; return 2 ;; esac
  if [ "$#" -eq 2 ] && [ "$2" = --rehearsal ]; then STEP_REHEARSAL=1; elif [ "$#" -ne 1 ]; then err "usage: prepare a|b"; return 2; fi
  host_preflight || return 2
  require_root prepare || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  chmod 0700 "$STATE_DIR"
  take_busy_lock || return 1
  RES=()
  PREP_STAGE="$s"; PREP_STARTED=0; PREP_DONE=0
  trap 'exit 1' INT TERM HUP
  trap '' PIPE
  trap prepare_exit EXIT
  "prepare_$s" || rc=$?
  if [ "$rc" -ne 0 ]; then prepare_cleanup; fi
  PREP_DONE=1
  trap - EXIT INT TERM HUP
  step_summary "prepare $s$([ "$STEP_REHEARSAL" -eq 1 ] && echo ' (rehearsal)')" || rc=1
  return "$rc"
}

# ---- run a|b and its unit -----------------------------------------------------------------------------------------------------------
cmd_run() {
  local s="${1:-}" want_stage gexp unit_flag=() rtag=""
  case "$s" in a | b) ;; *) err "usage: run a|b"; return 2 ;; esac
  if [ "$#" -eq 2 ] && [ "$2" = --rehearsal ]; then STEP_REHEARSAL=1; unit_flag=(--rehearsal); rtag=" (rehearsal)"; elif [ "$#" -ne 1 ]; then err "usage: run a|b"; return 2; fi
  host_preflight || return 2
  require_root run || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  take_busy_lock || return 1
  RES=()
  if [ "$s" = a ]; then gexp=pre; else gexp="a-post"; fi
  want_stage="$(reboots_get stage)"
  if [ "$want_stage" != "$s" ]; then chk stage-mismatch 1 "guard-reboots stage is '${want_stage:-none}', not $s: run prepare $s"; fi
  stamp_check "$s" || true
  if ! res_has_fail; then run_gate "$gexp" 1 || true; fi
  if [ "$(unit_state "m2u-run-$s")" = active ]; then chk unit-active 1 "m2u-run-$s is already active"; fi
  if [ -x "$INSTALLED" ]; then :; else chk installed 1 "$INSTALLED is not executable"; fi
  if res_has_fail; then step_summary "run $s$rtag" || true; return 1; fi
  if ! ext systemd-run "$T_SHORT" systemd-run --unit="m2u-run-$s" --collect --description="m2u conversion stage $s" \
    --property=OOMScoreAdjust=-900 --setenv=DEBIAN_FRONTEND=noninteractive --setenv=APT_LISTCHANGES_FRONTEND=none --setenv=NEEDRESTART_SUSPEND=1 \
    "$INSTALLED" _run-unit "$s" ${unit_flag[@]+"${unit_flag[@]}"}; then
    chk systemd-run 1 "systemd-run failed"; step_summary "run $s$rtag" || true; return 1
  fi
  exec 9>&- # hand the lock to the unit at once
  printf 'unit m2u-run-%s started (log %s/m2u-run-%s.log, result %s/run-%s.result); it never reboots. Watch: make host-mint-convert ARGS=status\n' "$s" "$LOG_DIR" "$s" "$LOG_DIR" "$s"
}

RUN_S=""
RUN_RC=1
RUN_RES_WRITTEN=0
run_write_result() {
  local tmp
  [ "$RUN_RES_WRITTEN" -eq 0 ] || return 0
  RUN_RES_WRITTEN=1
  {
    printf 'epoch=%s\nstep=%s\nrc=%s\n' "$(now)" "$RUN_S" "$RUN_RC"
    if [ "$STEP_REHEARSAL" -eq 1 ]; then printf 'rehearsal=yes\n'; fi
    res_print
    printf 'END\n'
  } | atomic_write "$LOG_DIR/run-$RUN_S.result" 0644 || log "run: cannot write run-$RUN_S.result"
  res_print
  tmp="$RUN_RC"; log "run $RUN_S: result written rc=$tmp"
}
remove_policy_rc() { if [ -e "$POLICY_RC_D" ] && grep -q '^# m2u' "$POLICY_RC_D" 2>/dev/null; then rm -f "$POLICY_RC_D"; fi; }
run_unit_exit() {
  local rc=$?
  trap - EXIT
  remove_policy_rc
  if [ "$RUN_RES_WRITTEN" -eq 0 ]; then chk run-aborted 1 "the unit ended before its post-checks (rc=$rc)"; RUN_RC=1; run_write_result; fi
}
boot_frozen() { # /boot (-xdev) still equals the set bootprep recorded (grub/grubenv excluded)
  local want cur
  [ -r "$STATE_DIR/boot-expected.sha256" ] || return 1
  want="$(set_filter "grub/grubenv" "" <"$STATE_DIR/boot-expected.sha256")"
  cur="$(boot_hash_set)" || return 1
  cur="$(set_filter "grub/grubenv" "" <<<"$cur")"
  [ "$(sort <<<"$want")" = "$(sort <<<"$cur")" ]
}
run_post_checks() { # <s>
  local s="$1" p os left=() inst=() prot=() missing=() st
  os="$(os_val ID)"
  if [ "$s" = a ]; then
    if [ "$os" = ubuntu ]; then chk os-release-ubuntu 0 "os-release ID=ubuntu"; else chk os-release-ubuntu 1 "os-release ID is '$os', expected ubuntu"; fi
  fi
  mapfile -t inst < <(installed_names)
  if [ "$s" = a ]; then
    if in_list ubuntu-server "${inst[@]}"; then chk ubuntu-server-installed 0 "ubuntu-server is installed"; else chk ubuntu-server-installed 1 "ubuntu-server is not installed"; fi
    local dn dv dgot
    while IFS='=' read -r dn dv; do
      [ -n "$dn" ] || continue
      dgot="$(ext dpkg-query-version "$T_SHORT" dpkg-query -W -f='${Version}' "$dn" 2>/dev/null || true)"
      if [ "$dgot" = "$dv" ]; then chk "version:$dn" 0 "$dn is at $dv"; else chk "version:$dn" 1 "$dn is at '$dgot', expected $dv"; fi
    done <"$F_DOWNGRADE"
  else
    if [ "$(unit_state NetworkManager)" = active ]; then chk networkmanager-active 0 "NetworkManager is active"; else chk networkmanager-active 1 "NetworkManager is not active after the purge"; fi
    for p in "${M2U_PURGE[@]}"; do if in_list "$p" "${inst[@]}"; then left+=("$p"); fi; done
    if [ "${#left[@]}" -eq 0 ]; then chk purge-gone 0 "no M2U_PURGE package is installed"; else chk purge-gone 1 "still installed: $(join_by , "${left[@]:0:10}")"; fi
    local bn bv bgot
    while IFS='=' read -r bn bv; do
      [ -n "$bn" ] || continue
      bgot="$(ext dpkg-query-version "$T_SHORT" dpkg-query -W -f='${Version}' "$bn" 2>/dev/null || true)"
      if [ "$bgot" = "$bv" ]; then chk "version:$bn" 0 "$bn is at $bv"; else chk "version:$bn" 1 "$bn is at '$bgot', expected $bv"; fi
    done <"$F_DOWNGRADE_B"
  fi
  mapfile -t prot < <(protected_names | sort -u)
  for p in "${prot[@]}"; do if ! in_list "$p" "${inst[@]}"; then missing+=("$p"); fi; done
  # a protected name that was not installed before is not required now: compare with the baseline selections
  local still=()
  if [ ! -r "$BACKUP_DIR/baseline/state/dpkg-selections.txt" ]; then still=("baseline-selections-unreadable"); fi
  for p in "${missing[@]}"; do
    if awk -v p="$p" '$1 == p && $2 == "install" { f = 1 } END { exit !f }' "$BACKUP_DIR/baseline/state/dpkg-selections.txt" 2>/dev/null; then still+=("$p"); fi
  done
  if [ "${#still[@]}" -eq 0 ]; then chk protected-installed 0 "every protected package that was installed still is"; else chk protected-installed 1 "protected packages gone: $(join_by , "${still[@]:0:10}")"; fi
  if holds_equal window; then chk held-intact 0 "apt-mark showhold equals the window set"; else chk held-intact 1 "apt-mark showhold differs from the window set"; fi
  if boot_frozen; then chk boot-frozen 0 "/boot (-xdev) equals boot-expected.sha256"; else chk boot-frozen 1 "/boot differs from boot-expected.sha256 (or it cannot be read)"; fi
  st="$(ext dpkg-audit 60 dpkg --audit 2>&1 || true)"
  if [ -z "$st" ]; then chk dpkg-audit 0 "dpkg --audit is empty"; else chk dpkg-audit 1 "dpkg --audit reports: ${st:0:120}"; fi
}

# Re-simulate right before the real call: the guard must be green and the Inst/Remv/Purg set equal to the one prepare stamped
# (anything that changed apt/dpkg state in between turns it red and nothing runs).
resim_matches() { # <new sim file> <stamped sim file> <kind> <apt-get args...>
  local nsimf="$1" osimf="$2" kind="$3" sa sb
  shift 3
  run_sim "$nsimf" "$@" || return 1
  sim_guard "$kind" "$nsimf" || return 1
  sa="$(sim_entries "$nsimf" | sort)"; sb="$(sim_entries "$osimf" | sort)"
  if [ "$sa" != "$sb" ]; then chk "resim-differs:$kind" 1 "the $kind re-simulation differs from the stamped one (apt/dpkg state changed since prepare)"; return 1; fi
  chk "resim:$kind" 0 "the $kind re-simulation equals the stamped one"
}

cmd_run_unit() { # internal: the body of m2u-run-a|b
  local s="${1:-}" kv pkgs=() rc=0 f
  case "$s" in a | b) ;; *) err "_run-unit needs a or b"; return 2 ;; esac
  if [ "$#" -eq 2 ] && [ "$2" = --rehearsal ]; then STEP_REHEARSAL=1; elif [ "$#" -ne 1 ]; then err "_run-unit needs a or b"; return 2; fi
  host_preflight || return 2
  require_root run || return 2
  umask 077
  RUN_S="$s"; RUN_RC=1; RUN_RES_WRITTEN=0; RES=()
  mkdir -p "$LOG_DIR" || return 1
  exec >>"$LOG_DIR/m2u-run-$s.log" 2>&1
  trap run_unit_exit EXIT
  trap 'exit 1' INT TERM HUP
  log "run $s: unit started"
  # cmd_run may still hold the lock for a moment after systemd-run returned: retry for ~10 s
  local tries=0
  until take_busy_lock 2>/dev/null; do
    tries=$((tries + 1))
    if [ "$tries" -ge 20 ]; then chk busy 1 "busy.lock is held by another mutating subcommand"; return 1; fi
    sleep 0.5
  done
  if ! stamp_check "$s"; then return 1; fi
  # consume the stamp: a second run needs a fresh prepare
  rm -f "$STATE_DIR/stamp-$s"
  guard_mirror "stamp_${s}_epoch=0" || log "run $s: cannot reset the stamp mirror"
  if [ -e "$POLICY_RC_D" ] && ! grep -q '^# m2u' "$POLICY_RC_D" 2>/dev/null; then chk policy-rc-d 1 "$POLICY_RC_D exists and is not ours"; return 1; fi
  printf '#!/bin/sh\n# m2u\nexit 101\n' >"$POLICY_RC_D" && chmod 0755 "$POLICY_RC_D" || { chk policy-rc-d 1 "cannot write $POLICY_RC_D"; return 1; }
  export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none NEEDRESTART_SUSPEND=1
  local apt_opts=(-y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)
  if [ "$s" = a ]; then
    while IFS= read -r kv; do [ -n "$kv" ] && pkgs+=("$kv"); done <"$F_DOWNGRADE"
    printf 'started=%s\n' "$(now)" | atomic_write "$F_SWITCHED" 0600 || { chk switched-marker 1 "cannot write $F_SWITCHED"; return 1; }
    rc=0
    if resim_matches "$LOG_DIR/run-a-down-resim.txt" "$SIM_A_DOWN" downgrade -y --allow-downgrades --no-install-recommends install "${pkgs[@]}"; then
      ext run-a-downgrade 1800 apt-get "${apt_opts[@]}" --allow-downgrades --no-install-recommends install "${pkgs[@]}" 9>&- || rc=$?
    else rc=97; fi
    if [ "$rc" -ne 0 ]; then chk apt-downgrade 1 "apt-get downgrade ${pkgs[*]} exited $rc (97 = the re-simulation differs from the stamped one: nothing ran)"
    else
      chk apt-downgrade 0 "downgraded ${pkgs[*]}"
      f="$LOG_DIR/run-a-install-resim.txt"
      if run_sim "$f" -y --no-install-recommends install "${M2U_INSTALL_SET[@]}" && sim_guard install "$f"; then
        rc=0; ext run-a-install 3600 apt-get "${apt_opts[@]}" --no-install-recommends install "${M2U_INSTALL_SET[@]}" 9>&- || rc=$?
        if [ "$rc" -eq 0 ]; then chk apt-install 0 "installed ${M2U_INSTALL_SET[*]}"; else chk apt-install 1 "apt-get install exited $rc"; fi
      else
        chk apt-install 1 "the post-downgrade install simulation is red: nothing installed"
      fi
    fi
  else
    rc=0
    build_b_args
    if resim_matches "$LOG_DIR/run-b-purge-resim.txt" "$SIM_B_PURGE" purge -y "${B_ARGS[@]}"; then
      ext run-b-purge 1800 apt-get "${apt_opts[@]}" "${B_ARGS[@]}" 9>&- || rc=$?
    else rc=97; fi
    if [ "$rc" -eq 0 ]; then chk apt-purge 0 "purged the ${#M2U_PURGE[@]} Mint and desktop packages and downgraded ${#M2U_DOWNGRADE_B[@]} Mint builds to Ubuntu"; else chk apt-purge 1 "the stage-B apt-get (downgrade + purge) exited $rc (97 = the re-simulation differs from the stamped one: nothing ran)"; fi
    rc=0; ext run-b-autoremove-sim 600 apt-get -s autoremove >"$F_AUTOREMOVE_SIM" 2>&1 || rc=$?
    chmod 0644 "$F_AUTOREMOVE_SIM" 2>/dev/null || true
    if [ "$rc" -eq 0 ]; then chk autoremove-sim 0 "autoremove simulation recorded in $F_AUTOREMOVE_SIM (never run)"; else chk autoremove-sim 1 "apt-get -s autoremove exited $rc"; fi
  fi
  run_post_checks "$s"
  remove_policy_rc
  if res_has_fail; then RUN_RC=1; else RUN_RC=0; fi
  run_write_result
  return "$RUN_RC"
}

# ---- restore-sources ------------------------------------------------------------------------------------------------------------------
cmd_restore_sources() {
  local abandon=0 rc=0 backup_holds=() id
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --abandon) abandon=1; shift ;;
      *) err "unknown argument: $1 (usage: restore-sources [--abandon])"; return 2 ;;
    esac
  done
  host_preflight || return 2
  require_root restore-sources || return 2
  umask 077
  take_busy_lock || return 1
  RES=()
  id="$(os_val ID)"
  local bfv="" switched=0
  bfv="$(ext dpkg-query-version "$T_SHORT" dpkg-query -W -f='${Version}' base-files 2>/dev/null || true)"
  # switched = os-release is not Mint, or the unit started the downgrade and the installed base-files is not (provably) the Mint one
  if [ "$id" != linuxmint ]; then switched=1; fi
  if [ -e "$F_SWITCHED" ] && [[ "$bfv" != *linuxmint* ]]; then switched=1; fi
  log "restore-sources: os-release ID=$id base-files=${bfv:-unreadable} marker=$([ -e "$F_SWITCHED" ] && echo present || echo absent) switched=$switched"
  if [ "$switched" -eq 1 ]; then
    chk base-files-switched 1 "base-files was switched (os-release ID=$id, base-files '${bfv:-unreadable}', marker $F_SWITCHED): restore-sources refuses and changes nothing"
    printf 'Manual recovery: reinstall the Mint base-files from the backed-up Mint source (%s/etc/apt/sources.list.d/official-package-repositories.list), then run restore-sources again.\n' "$APT_BK" >&2
    step_summary "restore-sources" || true
    return 1
  fi
  if [ -e "$STATE_DIR/stamp-b" ] || [ "$(reboots_get stage)" = b ]; then chk stage-b 1 "stage b was entered: restore-sources only undoes prepare a"; step_summary "restore-sources" || true; return 1; fi
  if undo_prepare; then chk undo 0 "prepare a undone (sources, masks, marks, freeze, blacklist, stage key)"; else chk undo-failed 1 "the undo failed: the journal keeps its lines"; rc=1; fi
  if [ "$UNDO_UPDATE_FAILED" -eq 1 ]; then chk apt-update 1 "apt-get update failed after the sources were restored: rerun it by hand"; rc=1; fi
  rm -f "$STATE_DIR/stamp-a" "$SIM_A_DOWN" "$SIM_A_INST" "$F_DOWNGRADE" "$F_SWITCHED"
  guard_mirror stamp_a_epoch=0 || true
  if [ "$abandon" -eq 1 ] && [ "$rc" -eq 0 ]; then
    if [ -r "$F_JOURNAL" ]; then mapfile -t backup_holds < <(awk '$2 == "hold" && / tag=backup$/ { print $3 }' "$F_JOURNAL"); fi
    if [ "${#backup_holds[@]}" -gt 0 ]; then
      if ext apt-mark-unhold 120 apt-mark unhold "${backup_holds[@]}" >/dev/null; then
        awk '!($2 == "hold" && / tag=backup$/)' "$F_JOURNAL" | atomic_write "$F_JOURNAL" 0600 || rc=1
        chk abandon 0 "released the ${#backup_holds[@]} holds backup applied (bootprep artifacts are kept on purpose)"
      else chk abandon 1 "apt-mark unhold failed"; rc=1; fi
    else chk abandon 0 "no backup-tagged hold to release"; fi
  fi
  step_summary "restore-sources" || rc=1
  return "$rc"
}

# ---- finish ---------------------------------------------------------------------------------------------------------------------------
effective_origins() { # unattended-upgrades Allowed-Origins as apt sees them (apt-config dump), one per line
  local out
  if ! out="$(ext apt-config 60 apt-config dump 2>&1)"; then log "finish: apt-config dump failed: ${out:0:200}"; return 1; fi
  # Allowed-Origins (Origin:Suite items) and Origins-Pattern (key=value items) are unioned by unattended-upgrades
  sed -n 's/^Unattended-Upgrade::\(Allowed-Origins\|Origins-Pattern\)::\{0,1\} *"\(.*\)";$/\2/p' <<<"$out" | sed '/^$/d'
}
dropin_restore() { # <file> <exists 0|1> <prior bytes>: put a drop-in back exactly as it was (or remove it)
  if [ "$2" -eq 1 ]; then printf '%s' "$3" | atomic_write "$1" 0644 || log "finish: cannot restore $1"; else rm -f "$1"; fi
}
finish_red() { # a red finish always leaves a red finish.result (never a stale or absent one)
  {
    printf 'epoch=%s\nstep=finish\nrc=1\n' "$(now)"
    if [ "$STEP_REHEARSAL" -eq 1 ]; then printf 'rehearsal=yes\n'; fi
    res_print
    printf 'END\n'
  } | atomic_write "$F_FINISH_RESULT" 0644 || err "cannot write $F_FINISH_RESULT"
  step_summary "finish$([ "$STEP_REHEARSAL" -eq 1 ] && echo ' (rehearsal)')" || true
}
finish_install_uu() { # install unattended-upgrades (no Recommends) after a guarded simulation; 0 when it is installed afterwards
  local f="$LOG_DIR/finish-uu-sim.txt" rc=0 names
  names="$(installed_names)" || names=""
  if grep -qxF unattended-upgrades <<<"$names"; then chk uu-installed 0 "unattended-upgrades is already installed"; return 0; fi
  if ! run_sim "$f" -y --no-install-recommends install unattended-upgrades; then return 1; fi
  if ! sim_guard uu "$f"; then log "finish: the unattended-upgrades simulation is red (see $f)"; return 1; fi
  export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none NEEDRESTART_SUSPEND=1
  ext finish-install-uu 1800 apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold --no-install-recommends install unattended-upgrades 9>&- || rc=$?
  if [ "$rc" -ne 0 ]; then chk uu-install 1 "apt-get install unattended-upgrades exited $rc"; return 1; fi
  names="$(installed_names)" || names=""
  if ! grep -qxF unattended-upgrades <<<"$names"; then chk uu-install 1 "unattended-upgrades is not installed after apt-get returned 0"; return 1; fi
  chk uu-install 0 "installed unattended-upgrades (no Recommends)"
}
finish_periodic() { # 20auto-upgrades: make the periodic update and unattended upgrade run (only written when apt does not already see both as "1")
  local f="$ETC/apt/apt.conf.d/20auto-upgrades" dump
  if ! dump="$(ext apt-config-periodic 60 apt-config dump 2>&1)"; then chk periodic 1 "apt-config dump failed: ${dump:0:120}"; return 1; fi
  if grep -qE '^APT::Periodic::Update-Package-Lists "1";' <<<"$dump" && grep -qE '^APT::Periodic::Unattended-Upgrade "1";' <<<"$dump"; then chk periodic 0 "APT::Periodic Update-Package-Lists and Unattended-Upgrade are already 1"; return 0; fi
  printf '// m2u: run the package-list update and unattended-upgrades daily\nAPT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' | atomic_write "$f" 0644 || { chk periodic 1 "cannot write $f"; return 1; }
  if ! dump="$(ext apt-config-periodic 60 apt-config dump 2>&1)"; then chk periodic 1 "apt-config dump failed after writing $f: ${dump:0:120}"; return 1; fi
  if grep -qE '^APT::Periodic::Update-Package-Lists "1";' <<<"$dump" && grep -qE '^APT::Periodic::Unattended-Upgrade "1";' <<<"$dump"; then chk periodic 0 "wrote $f; both APT::Periodic keys are 1"; return 0; fi
  chk periodic 1 "APT::Periodic keys are still not 1 after writing $f (a later file overrides them)"; return 1
}
# The dry run is made cheap by a transient strict whitelist of ONE package (Step 10 finding 52): with the freeze holds in place,
# unattended-upgrade rewinds its whole cache for every held-and-upgradable package ("pkg X is on hold" then "sanity check failed"),
# about 100 s each late in the run, so the unrestricted dry run never finished inside 900 s on the VM (it took 683 s even with no holds).
# One whitelisted package still parses the configuration and the origins ("Allowed origins are:") and runs the real sanity path.
F_DRYRUN_WL="$ETC/apt/apt.conf.d/52m2u-dryrun-whitelist"
uu_whitelist_regex() { # <package name>: an anchored regex for one Debian package name ('.' and '+' as character classes, no backslashes for apt.conf)
  local n="$1"
  n="${n//./[.]}"
  n="${n//+/[+]}"
  printf '^%s$' "$n"
}
finish_pick_name() { # the first upgradable, unheld package (sorted, C locale) from `apt-get -s upgrade` whose upgrade pulls in no other package; unattended-upgrades when there is none
  # A strict whitelist refuses the dependencies of its one package ("pkg libaccountsservice0 package is not whitelisted"), and a relaxed one
  # still ran past 900 s on the VM, so the pick must be a package that upgrades alone (apt-get -s install --only-upgrade shows one Inst line).
  # Only a candidate in an allowed origin (noble, noble-security, the ESM pockets; the finish drop-in does not allow noble-updates) counts:
  # unattended-upgrade ignores the rest, so the dry run would never list it.
  local f="$LOG_DIR/finish-upgrade-sim.txt" held name picked="" one tries=0 max="${M2U_UU_PICK_TRIES:-40}" seen=0 cands t0
  local -a held_l=()
  case "$max" in ''|*[!0-9]*) max=40 ;; esac # a non-numeric cap would silently disable the cap
  t0="$(date +%s)"
  if ! run_sim "$f" upgrade; then return 1; fi
  # foreign-arch entries (name:i386) are skipped: python-apt names them name:arch, the whitelist regex cannot match them as a bare name
  if ! cands="$(awk '$1 == "Inst" && $2 !~ /:/ && $0 ~ /\/noble(-security|-apps-security|-infra-security)?(,| \[)/ { print $2 }' "$f" | LC_ALL=C sort -u)"; then chk uu-whitelist 1 "cannot read the candidates from $f"; return 1; fi
  if ! held="$(ext apt-mark-showhold "$T_SHORT" apt-mark showhold 2>&1)"; then chk uu-whitelist 1 "apt-mark showhold failed: ${held:0:120}"; return 1; fi
  mapfile -t held_l <<<"$held"
  log "finish: picking the whitelist package (up to $max candidates, 120s each)"
  while read -r name; do
    [ -n "$name" ] || continue
    if in_list "$name" "${held_l[@]}"; then continue; fi
    seen=$((seen + 1))
    if [ "$tries" -ge "$max" ]; then log "finish: no self-contained upgrade among the first $max unheld candidates"; break; fi
    tries=$((tries + 1))
    if ! one="$(ext uu-pick 120 apt-get -s install --only-upgrade "$name" 2>&1 </dev/null)"; then log "finish: apt-get -s install --only-upgrade $name failed: ${one:0:120}"; continue; fi
    if [ "$(grep -c '^Inst ' <<<"$one" || true)" -eq 1 ] && grep -qF "Inst $name " <<<"$one" && ! grep -qE '^(Remv|Purg) ' <<<"$one"; then picked="$name"; break; fi
    log "finish: $name is not a self-contained upgrade (other packages come with it), next candidate"
  done <<<"$cands"
  if [ -z "$picked" ]; then
    picked=unattended-upgrades; UU_WL_REAL=0
    if [ "$seen" -eq 0 ]; then UU_WL_NOTE="fallback, nothing pending in an allowed origin"; else UU_WL_NOTE="fallback, none of $seen candidate(s) upgrades alone (the pending upgrades were not exercised)"; fi
  else UU_WL_REAL=1; UU_WL_NOTE="first upgradable unheld package that upgrades alone"; fi
  UU_WL_NAME="$picked"
  log "finish: whitelist pick took $(( $(date +%s) - t0 ))s: $picked ($UU_WL_NOTE)"
}
finish_dry_run() { # unattended-upgrade --dry-run -d must run clean against the new configuration (one-package strict whitelist, see above)
  local out rc=0 t0 line
  UU_WL_NAME=""; UU_WL_REAL=0; UU_WL_NOTE=""
  rm -f "$F_DRYRUN_WL" "$F_DRYRUN_WL".tmp.* # a stale one from a killed run must never narrow the real unattended-upgrades
  if [ -e "$F_DRYRUN_WL" ]; then chk uu-dry-run 1 "cannot remove the stale $F_DRYRUN_WL"; return 1; fi
  if ! finish_pick_name; then return 1; fi
  log "finish: the dry run whitelists $UU_WL_NAME ($UU_WL_NOTE)"
  # a signal during the dry run must not leave the one-package whitelist behind for the real unattended-upgrades
  trap 'rm -f "$F_DRYRUN_WL"; exit 1' INT TERM HUP
  { printf '// m2u: finish dry run only (removed right after it): one package, so the held-package rewinds do not run\n'
    printf 'Unattended-Upgrade::Package-Whitelist-Strict "true";\nUnattended-Upgrade::Package-Whitelist {\n        "%s";\n};\n' "$(uu_whitelist_regex "$UU_WL_NAME")"
  } | atomic_write "$F_DRYRUN_WL" 0644 || { rm -f "$F_DRYRUN_WL"; trap - INT TERM HUP; chk uu-dry-run 1 "cannot write $F_DRYRUN_WL"; return 1; }
  t0="$(date +%s)"
  out="$(ext uu-dry-run "$T_UU_DRYRUN" unattended-upgrade --dry-run -d 2>&1)" || rc=$?
  rm -f "$F_DRYRUN_WL" # on every path, and before finish releases the holds
  trap - INT TERM HUP
  if [ -e "$F_DRYRUN_WL" ]; then chk uu-dry-run 1 "cannot remove $F_DRYRUN_WL after the dry run"; return 1; fi
  log "finish: unattended-upgrade --dry-run -d rc=$rc after $(( $(date +%s) - t0 ))s (bound ${T_UU_DRYRUN}s, whitelist $UU_WL_NAME): $(tail -n 5 <<<"$out" | tr '\n' ' ' | cut -c1-300)"
  if [ "$rc" -ne 0 ]; then chk uu-dry-run 1 "unattended-upgrade --dry-run -d exited $rc: $(tail -n 3 <<<"$out" | tr '\n' ' ' | cut -c1-160)"; return 1; fi
  if grep -qE 'Traceback \(most recent call last\)|^ERROR|[Cc]onfiguration error|Invalid (origin|pattern)|Unable to parse' <<<"$out"; then chk uu-dry-run 1 "unattended-upgrade --dry-run -d reported a configuration error"; return 1; fi
  if ! grep -q 'Allowed origins are:' <<<"$out"; then chk uu-dry-run 1 "unattended-upgrade --dry-run -d never printed its 'Allowed origins are:' line (the origin list was not parsed)"; return 1; fi
  if [ "$UU_WL_REAL" -eq 1 ]; then
    line="$(grep 'Packages that will be upgraded:' <<<"$out" | tr '\n' ' ' || true)"
    if [[ " ${line#*Packages that will be upgraded:} " != *" $UU_WL_NAME "* ]]; then chk uu-dry-run 1 "the dry run did not select the whitelisted package $UU_WL_NAME for upgrade: ${line:-no 'Packages that will be upgraded' line}"; return 1; fi
  fi
  chk uu-dry-run 0 "unattended-upgrade --dry-run -d ran clean for ${UU_WL_NAME} in $(( $(date +%s) - t0 ))s [${UU_WL_NOTE}] (the Docker/Tailscale pattern strings still need the real-host confirmation at Step 9/12)"
}
cmd_finish() {
  local rc=0 f p eff want got leftovers=() u masked=() unholds=() seq kind name rest prior out
  local f_nr f_or nr_had=0 or_had=0 nr_old="" or_old=""
  if [ "$#" -eq 1 ] && [ "$1" = --rehearsal ]; then STEP_REHEARSAL=1; elif [ "$#" -ne 0 ]; then err "usage: finish [--rehearsal]"; return 2; fi
  host_preflight || return 2
  require_root finish || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  take_busy_lock || return 1
  RES=()
  rm -f "$F_FINISH_RESULT" # a stale green result must never outlive a failed run
  mask_packagekit finish # apt's hooks D-Bus-activate PackageKit, and a running packagekitd reds the gate dpkg-lock check (packagekit stays installed since finding 29)
  if ! run_gate c-window; then finish_red; return 1; fi
  chk gate-c-window 0 "gate --expect c-window is green with a gate-root result under ${MAX_ROOT_RESULT_AGE}s old"
  # 0. unattended-upgrades must be installed (window holds are still in place, so the guarded simulation also protects the kernel and boot set)
  if ! finish_install_uu; then finish_red; return 1; fi
  # 1. the two drop-ins (restored to their prior bytes, or removed, when the effective origins are wrong)
  f_nr="$ETC/apt/apt.conf.d/52m2u-no-reboot"
  f_or="$ETC/apt/apt.conf.d/52m2u-origins"
  # the trailing x keeps the final newline through the command substitution
  if [ -e "$f_nr" ]; then nr_had=1; nr_old="$(cat "$f_nr"; printf x)"; nr_old="${nr_old%x}"; fi
  if [ -e "$f_or" ]; then or_had=1; or_old="$(cat "$f_or"; printf x)"; or_old="${or_old%x}"; fi
  printf '// m2u: unattended-upgrades never reboots the box\nUnattended-Upgrade::Automatic-Reboot "false";\n' | atomic_write "$f_nr" 0644 || { chk dropin-no-reboot 1 "cannot write $f_nr"; finish_red; return 1; }
  {
    printf '// m2u: replaces the Mint-era origins with the Ubuntu set (Allowed-Origins) plus the declared third parties (Origins-Pattern; Step 9/12 confirm the strings)\n'
    printf '#clear Unattended-Upgrade::Allowed-Origins;\nUnattended-Upgrade::Allowed-Origins {\n'
    for p in "${M2U_ORIGINS_UBUNTU[@]}"; do printf '        "%s";\n' "$p"; done
    printf '};\n#clear Unattended-Upgrade::Origins-Pattern;\nUnattended-Upgrade::Origins-Pattern {\n'
    for p in "${M2U_ORIGINS_THIRD[@]}"; do printf '        "%s";\n' "$p"; done
    printf '};\n'
  } | atomic_write "$f_or" 0644 || { chk dropin-origins 1 "cannot write $f_or"; dropin_restore "$f_nr" "$nr_had" "$nr_old"; dropin_restore "$f_or" "$or_had" "$or_old"; finish_red; return 1; }
  if ! eff="$(effective_origins)"; then
    chk origins-effective 1 "apt-config dump failed"; dropin_restore "$f_nr" "$nr_had" "$nr_old"; dropin_restore "$f_or" "$or_had" "$or_old"; finish_red; return 1
  fi
  want="$(printf '%s\n' "${M2U_ORIGINS_UBUNTU[@]}" "${M2U_ORIGINS_THIRD[@]}" | sort -u)"
  got="$(sort -u <<<"$eff")"
  log "finish: effective origins: $(tr '\n' ' ' <<<"$got" | cut -c1-400)"
  if grep -qiE 'linux ?mint' <<<"$eff"; then chk origins-mint 1 "a Mint origin is still effective"; dropin_restore "$f_nr" "$nr_had" "$nr_old"; dropin_restore "$f_or" "$or_had" "$or_old"; finish_red; return 1; fi
  if [ "$got" != "$want" ]; then chk origins-effective 1 "effective origins differ from the expected set: $(tr '\n' ' ' <<<"$got" | cut -c1-200)"; dropin_restore "$f_nr" "$nr_had" "$nr_old"; dropin_restore "$f_or" "$or_had" "$or_old"; finish_red; return 1; fi
  chk dropins 0 "52m2u-no-reboot and 52m2u-origins written; effective origins are the Ubuntu set plus the third parties"
  # 1b. periodic runs on, then prove unattended-upgrade accepts the configuration (user decision 2026-12-23: finish installs unattended-upgrades)
  if ! finish_periodic; then dropin_restore "$f_nr" "$nr_had" "$nr_old"; dropin_restore "$f_or" "$or_had" "$or_old"; finish_red; return 1; fi
  if ! finish_dry_run; then dropin_restore "$f_nr" "$nr_had" "$nr_old"; dropin_restore "$f_or" "$or_had" "$or_old"; finish_red; return 1; fi
  # 2. release the window holds, leaving the base set
  mapfile -t unholds < <(printf '%s\n' "${HOLD_KERNEL[@]}")
  if ext apt-mark-unhold 120 apt-mark unhold "${unholds[@]}" >/dev/null && holds_equal base; then chk holds-released 0 "holds equal the base set"; else chk holds-released 1 "apt-mark showhold is not the base set after the release"; rc=1; fi
  # 3. unmask what prepare a masked (and was not masked before), from the journal
  if [ -r "$F_JOURNAL" ]; then
    while read -r seq kind name rest; do
      [ "$kind" = mask ] || continue
      prior="${rest#prior=}"; prior="${prior%% *}"
      [ "$prior" = masked ] || masked+=("$name")
    done < <(awk '/ tag=prepare$/' "$F_JOURNAL")
  else
    masked=("${M2U_MASK_UNITS[@]}")
  fi
  log "finish: unmasking ${#masked[@]} unit(s): ${masked[*]:-none} (journal $([ -r "$F_JOURNAL" ] && echo present || echo absent))"
  for u in "${masked[@]}"; do
    if out="$(ext unmask 60 systemctl unmask "$u" 2>&1)"; then reset_failed_units finish "$u"; else chk "unmask:$u" 1 "systemctl unmask $u failed: ${out:0:120}"; rc=1; fi
  done
  if ! res_has_fail_prefix unmask:; then chk timers-unmasked 0 "unmasked ${#masked[@]} unit(s)"; fi
  # 4. initramfs updates back on, policy-rc.d gone
  if grep -q '^update_initramfs=no' "$F_UPD_CONF" 2>/dev/null; then
    if conf_set "$F_UPD_CONF" update_initramfs yes; then chk initramfs-updates 0 "update_initramfs=yes"; else chk initramfs-updates 1 "cannot restore update_initramfs=yes"; rc=1; fi
  else chk initramfs-updates 0 "update_initramfs is not frozen"; fi
  remove_policy_rc
  if [ -e "$POLICY_RC_D" ] && grep -q '^# m2u' "$POLICY_RC_D" 2>/dev/null; then chk policy-rc-d 1 "$POLICY_RC_D is still there"; rc=1; fi
  # 5. leftovers
  mapfile -t leftovers < <(ext find-dpkg-leftovers 120 find "$ETC" -xdev \( -name '*.dpkg-dist' -o -name '*.dpkg-old' -o -name '*.dpkg-new' -o -name '*.dpkg-bak' -o -name '*.dpkg-tmp' \) -print 2>/dev/null | sort || true)
  chk leftovers 0 "${#leftovers[@]} .dpkg-* leftover(s) under $ETC (listed in finish.result)"
  {
    printf 'epoch=%s\nstep=finish\nrc=%s\n' "$(now)" "$rc"
    if [ "$STEP_REHEARSAL" -eq 1 ]; then printf 'rehearsal=yes\n'; fi
    res_print
    for p in "${leftovers[@]}"; do printf 'leftover=%s\n' "$p"; done
    printf 'END\n'
  } | atomic_write "$F_FINISH_RESULT" 0644 || { err "cannot write $F_FINISH_RESULT"; rc=1; }
  step_summary "finish$([ "$STEP_REHEARSAL" -eq 1 ] && echo ' (rehearsal)')" || rc=1
  return "$rc"
}

# ---- root half, part 3 (Step 5): the safety units, bootprep, adopt-initramfs, confirm-boot ------------------------------------------
SYSTEMD_DIR="${M2U_SYSTEMD_DIR:-$ETC/systemd/system}"
DEV_WATCHDOG="${M2U_DEV_WATCHDOG:-/dev/watchdog}"
BOOT_ID_FILE="${M2U_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"
LOADAVG="${M2U_LOADAVG:-/proc/loadavg}"
MODULES_DIR="${M2U_MODULES_DIR:-/lib/modules}"
WATCH_MAX_BYTES="${M2U_WATCH_MAX_BYTES:-20971520}"   # watch.log is rotated at 20 MB
WEBHOOK_FILE="${M2U_WEBHOOK_FILE:-$ETC/platform/cloudflared.webhook}"
T_PROBE="${M2U_T_PROBE:-4}"                           # every health/watch probe: a hung one cannot stall a tick (a few probes, well under 30 s)
F_GUARD_ENV="$STATE_DIR/guard.env"
F_STREAK="$STATE_DIR/guard.streak"
F_BOOT_EXPECTED="$STATE_DIR/boot-expected.sha256"
F_BOOT_STAGE_B="$STATE_DIR/boot-expected.stage-b"
F_BOOT_ENV="$STATE_DIR/boot.env"
F_KNOWN_GOOD="$STATE_DIR/known-good.sha256"           # "<sha>  <name>" for the two files in /boot/m2u-good (the adopt-initramfs preflight reads it)
F_ADOPT_RESULT="$LOG_DIR/adopt.result"
F_WATCH_LOG="$LOG_DIR/watch.log"
GRUB_CFG="$BOOT/grub/grub.cfg"
GOOD_DIR="$BOOT/m2u-good"
GRUB_DROPIN="$ETC/default/grub.d/60-m2u.cfg"
GRUB_CUSTOM="$ETC/grub.d/40_custom"
WATCHDOG_DROPIN="$ETC/systemd/system.conf.d/60-m2u-watchdog.conf"
MINT_ADJ_UNIT="ubuntu-system-adjustments.service"      # Mint's: its start and stop both rewrite grub.cfg in place (menu title, --class, $vt_handoff)
MINT_ADJ_FILE="${M2U_MINT_ADJ_FILE:-/lib/systemd/system/$MINT_ADJ_UNIT}"
NETPLAN_DIR="$ETC/netplan"
NETPLAN_MOVED="$STATE_DIR/netplan-moved"
TMPFILES_CONF="$ETC/tmpfiles.d/m2u.conf"
WEBHOOK_PREFIX="[m2u giovanni-mbookair]"
STREAK_UNHEALTHY_REPEAT=5   # rung 1 repeats every 5 unhealthy checks (10 min at the 2 min tick)
RUNG2_AT=4                  # local checks (counted from the first local one)
RUNG3_AT=9

# One line per menu entry of grub.cfg, tab separated: qualified id (<submenu id>><entry id> inside a submenu), id, index of the top-level
# item holding it, the linux path, the initrd path. Brace depth is the net braces per line (every `${...}` in a cfg is balanced).
# With an argument (a qualified id) it instead prints that entry's body lines, its linux/initrd lines replaced by $GL and $GI.
grub_entries() { # [qualified id]
  [ -r "$GRUB_CFG" ] || return 1
  awk -v want="${1:-}" '
    function delta(s,  t, o, c) { t = s; o = gsub(/\{/, "", t); t = s; c = gsub(/\}/, "", t); return o - c }
    BEGIN { d = 0; top = -1; sub_id = ""; cur = 0; q1 = "\047"; gl_done = 0; gi_done = 0 }
    {
      line = $0; dl = delta(line); opening = 0
      if (line ~ /^[ \t]*(menuentry|submenu)[ \t]/) {
        id = ""
        if (match(line, /--id[ \t]+[^ \t{]+/)) { id = substr(line, RSTART, RLENGTH); sub(/^--id[ \t]+/, "", id); gsub(q1, "", id) }
        else if (match(line, "menuentry_id_option[ \t]+" q1 "[^" q1 "]*" q1)) { id = substr(line, RSTART, RLENGTH); sub("^[^" q1 "]*" q1, "", id); sub(q1 "$", "", id) }
        if (d == 0) top++
        if (line ~ /^[ \t]*submenu[ \t]/) { if (d == 0) sub_id = id }
        else { cq = (d >= 1 && sub_id != "") ? sub_id ">" id : id; cid = id; ctop = top; cdepth = d; lin = ""; ini = ""; cur = 1; opening = 1 }
      } else if (cur) {
        if ($1 ~ /^linux(efi|16)?$/ && lin == "") lin = $2
        else if ($1 ~ /^initrd(efi|16)?$/ && ini == "") ini = $2
      }
      if (want != "" && cur && !opening && cq == want && (d + dl) > cdepth) {
        if ($1 ~ /^linux(efi|16)?$/) { if (!gl_done) { print ENVIRON["GL"]; gl_done = 1 } }
        else if ($1 ~ /^initrd(efi|16)?$/) { if (!gi_done) { print ENVIRON["GI"]; gi_done = 1 } }
        else print line
      }
      d += dl
      if (cur && d <= cdepth) { if (want == "") printf "%s\t%s\t%d\t%s\t%s\n", cq, cid, ctop, lin, ini; cur = 0 }
      if (d <= 0) { d = 0; sub_id = "" }
    }' "$GRUB_CFG"
}

# The value grub.cfg gives `set default=` (the next_entry branch skipped): "${saved_entry}", an index or an entry id.
grub_default_spec() {
  local v
  [ -r "$GRUB_CFG" ] || return 1
  v="$(awk '/^[ \t]*set[ \t]+default=/ && $0 !~ /next_entry/ { sub(/^[ \t]*set[ \t]+default=/, ""); print; exit }' "$GRUB_CFG")" || return 1
  [ -n "$v" ] || return 1
  v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
  printf '%s' "$v"
}

# <spec> <entries>: the entry line a default/saved_entry value names (an index counts the top-level items); rc 1 when none
grub_resolve_spec() {
  local spec="$1" ents="$2" saved line
  # shellcheck disable=SC2016 # the literal grub variable reference
  if [ "$spec" = '${saved_entry}' ]; then saved="$(grub_saved_entry || true)"; spec="${saved:-0}"; fi
  if [[ "$spec" =~ ^[0-9]+$ ]]; then
    line="$(awk -F'\t' -v n="$spec" '$3 == n && index($1, ">") == 0 { print; exit }' <<<"$ents")"
  else
    line="$(awk -F'\t' -v s="$spec" '$1 == s { print; exit }' <<<"$ents")"
  fi
  [ -n "$line" ] || return 1
  printf '%s\n' "$line"
}

linux_version() { # <linux path> -> the kernel version in its vmlinuz-<ver> name
  local b="${1##*/}"
  case "$b" in vmlinuz-?*) printf '%s' "${b#vmlinuz-}" ;; *) return 1 ;; esac
}

# <version> <entries>: the first entry booting that kernel (never m2u-known-good or a copy under m2u-good/), top-level preferred
entry_for_version() {
  awk -F'\t' -v v="vmlinuz-$1" -v kg="$KNOWN_GOOD_ENTRY" '{
      n = split($4, p, "/")
      if (p[n] != v || $2 == kg || index($4, "/m2u-good/") > 0) next
      if (index($1, ">") == 0) { if (t == "") t = $1 } else if (x == "") x = $1 }
    END { if (t != "") print t; else if (x != "") print x }' <<<"$2"
}

# Is the running boot a known-good one? Stated once (plan, Boot-path hardening): the token OR a BOOT_IMAGE under m2u-good/.
# rc 0 = known-good boot, 1 = a normal boot, 2 = /proc/cmdline unreadable (callers refuse on 0 and on 2).
known_good_boot() {
  local cmdline
  cmdline="$(cat "$PROC_CMDLINE" 2>/dev/null)" || return 2
  case " $cmdline " in *" m2u_entry=good "*) return 0 ;; esac
  [[ "$cmdline" =~ BOOT_IMAGE=[^[:space:]]*m2u-good/ ]] && return 0
  return 1
}

# Refuse on an unsupported /boot/grub filesystem (grubenv must be writable by GRUB): ext2/3/4 or FAT, never LVM, btrfs or mdraid.
boot_grub_fs_ok() {
  local out fstype src
  out="$(ext findmnt-grub "$T_SHORT" findmnt -no FSTYPE,SOURCE -T "$BOOT/grub" 2>/dev/null | head -n 1 || true)"
  read -r fstype src <<<"$out"
  case "$fstype" in ext2 | ext3 | ext4 | vfat) ;; *) BP_FS_WHY="/boot/grub is on '${fstype:-unknown}', GRUB can only write grubenv to ext2/3/4 or FAT"; return 1 ;; esac
  case "$src" in /dev/mapper/* | /dev/md* | /dev/dm-*) BP_FS_WHY="/boot/grub is on $src (LVM or mdraid): grubenv is not writable there"; return 1 ;; esac
  BP_FS_WHY="/boot/grub is on $fstype"
}
BP_FS_WHY=""

# ---- health (standalone: guard-tick, bootprep --refresh and confirm-boot all call it; it needs no timer, no guard.env, no /run/m2u) ----
H_CLASS=""    # healthy | degraded | no-link | ping-only | local (degraded: wired link down, Wi-Fi path fully up; the guard treats it as healthy and never acts)
H_REASON=""
H_ROUTE_DEVS=()
H_ROUTE_GW=""
declare -A H_ROUTE_GWS=()   # device -> gateway of its default route
declare -A HG=()

probe_unit_state() { ext is-active "$T_PROBE" systemctl is-active "$1" 2>/dev/null || true; }
h_route() { # default routes: devices in H_ROUTE_DEVS, the first one's gateway in H_ROUTE_GW; rc 1 when there is none
  local out line dev
  H_ROUTE_DEVS=(); H_ROUTE_GW=""; H_ROUTE_GWS=()
  out="$(ext ip-route "$T_PROBE" ip -4 route show default 2>/dev/null)" || return 1
  while IFS= read -r line; do
    [[ "$line" == default* ]] || continue
    dev=""
    if [[ "$line" =~ dev[[:space:]]+([^[:space:]]+) ]]; then dev="${BASH_REMATCH[1]}"; fi
    H_ROUTE_DEVS+=("$dev")
    # the gateway of each device's own default route (the first route per device wins)
    if [ -n "$dev" ] && [ -z "${H_ROUTE_GWS[$dev]+x}" ] && [[ "$line" =~ via[[:space:]]+([0-9.]+) ]]; then H_ROUTE_GWS[$dev]="${BASH_REMATCH[1]}"; fi
    if [ -z "$H_ROUTE_GW" ] && [[ "$line" =~ via[[:space:]]+([0-9.]+) ]]; then H_ROUTE_GW="${BASH_REMATCH[1]}"; fi
  done <<<"$out"
  [ "${#H_ROUTE_DEVS[@]}" -gt 0 ]
}
h_listening_22() { ext ss "$T_PROBE" ss -ltn 2>/dev/null | awk '$4 ~ /:22$/ { f = 1 } END { exit !f }'; }
h_ping() { [[ "$1" =~ ^[0-9.]+$ ]] && ext ping "$T_PROBE" ping -c 1 -W 2 "$1" >/dev/null 2>&1; }

# health [env file]: sets H_CLASS and H_REASON. The inputs come from guard.env when it exists, else they are derived live.
health() {
  local envf="${1:-$F_GUARD_ENV}" rc=0 live=0 tsreq=yes gw="" i car out ok
  local ifaces=() carrier_ifs=() missing=() local_fail=() ping_bad=0 naddr=0 on_route=0 d use_gw="" degraded=0
  H_CLASS=healthy; H_REASON=""
  kv_load "$envf" HG || rc=$?
  case "$rc" in
    0)
      IFS=, read -r -a ifaces <<<"${HG[ifaces]:-}"
      tsreq="${HG[tailscale_required]:-yes}"; gw="${HG[gateway]:-}"
      if [ "${#ifaces[@]}" -eq 0 ] || [ -z "$gw" ]; then H_CLASS=local; H_REASON="guard.env lacks ifaces or gateway"; return 0; fi ;;
    1) live=1 ;;
    *) H_CLASS=local; H_REASON="guard.env is unparsable"; return 0 ;;
  esac
  if [ "$live" -eq 1 ]; then
    if ! h_route; then H_CLASS=local; H_REASON="no default route"; return 0; fi
    gw="$H_ROUTE_GW"
    ifaces=("${H_ROUTE_DEVS[@]}")
    out="$(ext list-unit-files "$T_PROBE" systemctl list-unit-files tailscaled.service --no-legend --no-pager 2>/dev/null || true)"
    if [ -n "$out" ]; then tsreq=yes; else tsreq=no; fi
    [ -n "$gw" ] || local_fail+=("no gateway in the default route")
  else
    for i in "${ifaces[@]}"; do
      if [[ ! "$i" =~ ^[A-Za-z0-9._-]+$ ]] || [ ! -e "$SYS_NET/$i" ]; then missing+=("$i"); continue; fi
      car="$(cat "$SYS_NET/$i/carrier" 2>/dev/null || true)"
      [ "$car" = 1 ] && carrier_ifs+=("$i")
    done
    if [ "${#missing[@]}" -gt 0 ]; then H_CLASS=local; H_REASON="accepted interface missing: $(join_by , "${missing[@]}")"; return 0; fi
    if [ "${#carrier_ifs[@]}" -eq 0 ]; then H_CLASS=no-link; H_REASON="no carrier on any accepted interface ($(join_by , "${ifaces[@]}"))"; return 0; fi
    # The wired interface is the first accepted name (the guard.state contract). With its carrier up the checks are about the WIRED
    # link (its address, its own default route, its own gateway), never the first default route in the table (a Wi-Fi fallback
    # route can sort first). With the wired carrier down but another accepted link up, the checks are about that link and the
    # result is "degraded" at best: path A (Wi-Fi) is reachable, so the guard must not act on it.
    local wired="${ifaces[0]}" chk_ifs=()
    if in_list "$wired" "${carrier_ifs[@]}"; then chk_ifs=("$wired"); else chk_ifs=("${carrier_ifs[@]}"); degraded=1; fi
    for i in "${chk_ifs[@]}"; do
      out="$(ext ip-addr "$T_PROBE" ip -4 -o addr show dev "$i" 2>/dev/null || true)"
      [ -n "$out" ] && naddr=$((naddr + 1))
    done
    [ "$naddr" -gt 0 ] || local_fail+=("carrier but no IPv4 address")
    if h_route; then
      for d in "${H_ROUTE_DEVS[@]}"; do
        if in_list "$d" "${chk_ifs[@]}"; then
          on_route=1
          if [ -z "$use_gw" ] && [ -n "${H_ROUTE_GWS[$d]+x}" ]; then use_gw="${H_ROUTE_GWS[$d]}"; fi
        fi
      done
    fi
    if [ "$on_route" -ne 1 ]; then
      if [ "$degraded" -eq 1 ]; then local_fail+=("wired $wired has no carrier and no default route via another accepted interface")
      else local_fail+=("no default route via the wired interface $wired"); fi
    fi
    if [ "$degraded" -eq 1 ]; then gw="$use_gw"; [ -n "$gw" ] || local_fail+=("no gateway on the fallback link")
    elif [ -n "$use_gw" ]; then gw="$use_gw"; fi
  fi
  h_listening_22 || local_fail+=(":22 is not listening")
  if [ "$tsreq" = yes ]; then
    ok="$(probe_unit_state tailscaled)"
    [ "$ok" = active ] || local_fail+=("tailscaled is ${ok:-unknown}")
  fi
  h_ping "$gw" || ping_bad=1
  if [ "${#local_fail[@]}" -gt 0 ]; then H_CLASS=local; H_REASON="$(join_by '; ' "${local_fail[@]}")"
  elif [ "$ping_bad" -eq 1 ]; then H_CLASS=ping-only; H_REASON="gateway ${gw:-?} does not answer ping"
  elif [ "$live" -eq 0 ] && [ "$degraded" -eq 1 ]; then H_CLASS=degraded; H_REASON="wired ${ifaces[0]} has no carrier; the fallback link answers"
  fi
  return 0
}

# ---- webhook (the URL never reaches argv, a temp file or the log; same shape as lib/drift-alerts.sh post_webhook) ----------------------
post_webhook() { # <message>
  local url text err rc=0
  if [ ! -r "$WEBHOOK_FILE" ]; then log "webhook: $WEBHOOK_FILE is not readable, not posted"; return 1; fi
  url="$(head -n 1 "$WEBHOOK_FILE" 2>/dev/null | tr -d '\r\n')"
  if [ -z "$url" ]; then log "webhook: no url in $WEBHOOK_FILE"; return 1; fi
  if [ $((8#$(stat -c %a "$WEBHOOK_FILE" 2>/dev/null || echo 777) & 8#077)) -ne 0 ]; then log "webhook: $WEBHOOK_FILE is accessible to group or others (need 0600)"; return 1; fi
  if [[ ! $url =~ ^https://[A-Za-z0-9._~:/?#@!\&\'\(\)*+,\;=%-]+$ ]]; then log "webhook: the url is not a plain https url"; return 1; fi
  text="$(printf '%s' "$WEBHOOK_PREFIX $1" | tr -cd 'A-Za-z0-9 .,:;_/=()[]+~-')"
  err="$(printf 'url = "%s"\nheader = "Content-Type: application/json"\ndata = "{\\"content\\":\\"%s\\"}"\n' "$url" "${text:0:1500}" \
    | timeout -k "$KILL_GRACE" 10 curl -sS --fail --proto '=https' --max-time 8 -o /dev/null -K - 2>&1)" || rc=$?
  err="${err//"$url"/***}"
  log "webhook: rc=$rc err=${err:-none}"
  return "$rc"
}

# ---- guard ----------------------------------------------------------------------------------------------------------------------------
BUSY_WHY=""
guard_busy() { # rc 0 = busy (BUSY_WHY says why): a dpkg lock, an m2u-run-* unit or busy.lock
  local u st
  BUSY_WHY=""
  if [ -e "$DPKG_LOCK" ]; then
    local lrc=0
    dpkg_lock_probe "$T_PROBE" || lrc=$?
    case "$lrc" in
      0) ;;
      1) BUSY_WHY="dpkg lock held"; return 0 ;;
      *) BUSY_WHY="dpkg lock probe error ($DPKG_PROBE_WHY)"; return 0 ;; # fail closed: an unprovable lock defers the ladder
    esac
  fi
  for u in m2u-run-a m2u-run-b; do
    st="$(probe_unit_state "$u")"
    case "$st" in active | activating | reloading) BUSY_WHY="$u is $st"; return 0 ;; esac
  done
  if [ -e "$RUN_DIR/busy.lock" ] && ! ( flock -n 8 ) 8<"$RUN_DIR/busy.lock" 2>/dev/null; then BUSY_WHY="busy.lock held"; return 0; fi
  return 1
}

# Strict reads of guard-reboots: a stage key must be a|b|c and a count must be an integer; anything else means "no reboot".
reboots_stage() { local s; s="$(reboots_get stage)"; case "$s" in a | b | c) printf '%s' "$s" ;; *) return 1 ;; esac; }
reboots_count() { local n; n="$(reboots_get "$1")"; [[ "$n" =~ ^[0-9]+$ ]] || return 1; printf '%s' "$n"; }

# Re-derive the mirrored fields (stage, the three counts, the two stamp epochs) from the root files into guard.state.
guard_derive_mirror() {
  local st n a b c ea eb
  st="$(reboots_stage || true)"; st="${st:-none}"
  a="$(reboots_count a || true)"; b="$(reboots_count b || true)"; c="$(reboots_count c || true)"
  ea="$(stamp_value "$STATE_DIR/stamp-a" epoch)"; eb="$(stamp_value "$STATE_DIR/stamp-b" epoch)"
  [[ "$ea" =~ ^[0-9]+$ ]] || ea=0
  [[ "$eb" =~ ^[0-9]+$ ]] || eb=0
  n="stage=$st"
  guard_kv 1 "$n" "a=${a:-0}" "b=${b:-0}" "c=${c:-0}" "stamp_a_epoch=$ea" "stamp_b_epoch=$eb"
}

streak_load() { # STREAK_* globals; a missing or corrupt file starts a fresh streak
  local -A S=()
  STREAK_UNHEALTHY=0; STREAK_LOCAL_SEEN=no; STREAK_LOCAL_COUNT=0; STREAK_RUNG2=no
  if kv_load "$F_STREAK" S; then
    if [[ "${S[unhealthy]:-}" =~ ^[0-9]+$ ]] && [[ "${S[local_count]:-}" =~ ^[0-9]+$ ]] \
      && [[ "${S[local_seen]:-}" =~ ^(yes|no)$ ]] && [[ "${S[rung2_done]:-}" =~ ^(yes|no)$ ]]; then
      # a streak from an earlier boot is stale: a reboot (the guard's own, a package run's) restarts the ladder at rung 1
      if [ "${S[boot_id]:-}" != "$(streak_boot_id)" ]; then log "guard.streak is from another boot: starting a fresh streak"; return 0; fi
      STREAK_UNHEALTHY="${S[unhealthy]}"; STREAK_LOCAL_SEEN="${S[local_seen]}"; STREAK_LOCAL_COUNT="${S[local_count]}"; STREAK_RUNG2="${S[rung2_done]}"
      return 0
    fi
    log "guard.streak is corrupt: starting a fresh streak"
  fi
  return 0
}
streak_boot_id() { local b; b="$(tr -d '\n' <"$BOOT_ID_FILE" 2>/dev/null || true)"; printf '%s' "${b:-unknown}"; }
streak_save() {
  printf 'boot_id=%s\nunhealthy=%s\nlocal_seen=%s\nlocal_count=%s\nrung2_done=%s\n' "$(streak_boot_id)" "$STREAK_UNHEALTHY" "$STREAK_LOCAL_SEEN" "$STREAK_LOCAL_COUNT" "$STREAK_RUNG2" | atomic_write "$F_STREAK" 0600
}
STREAK_UNHEALTHY=0; STREAK_LOCAL_SEEN=no; STREAK_LOCAL_COUNT=0; STREAK_RUNG2=no

foreign_netplan() { # yaml files in /etc/netplan that the backup does not have (by name), one path per line
  local f base="$BACKUP_DIR/baseline/files/etc/netplan"
  # no baseline means no way to tell foreign from original: fail closed for the move action (never mass-move every yaml)
  if [ ! -d "$base" ]; then log "guard: no baseline $base: the netplan move-away is skipped (no baseline, nothing is moved)"; return 0; fi
  for f in "$NETPLAN_DIR"/*.yaml; do
    [ -e "$f" ] || continue
    [ -e "$base/${f##*/}" ] && continue
    # NetworkManager's own netplan files (Ubuntu stores NM connections as 90-NM-<uuid>.yaml) are never foreign
    if [[ "${f##*/}" == 90-NM-*.yaml ]] && grep -q -E '^[[:space:]]*renderer:[[:space:]]*NetworkManager[[:space:]]*$' "$f" 2>/dev/null; then continue; fi
    printf '%s\n' "$f"
  done
}

GT_LADDER=""         # the last ladder step this tick took (empty: none); only a ladder step moves last_ladder
GT_LAST_ACTION=""    # the last event of this tick: a ladder step, deferred or upstream
guard_note() { # <netplan-moveaway|rung1|rung2|rung3|deferred|upstream> <what>: log it and remember it for guard.state
  log "guard: $2"
  GT_LAST_ACTION="$1"
  case "$1" in deferred | upstream) ;; *) GT_LADDER="$1" ;; esac
}

guard_rung1() { # the restarts; each under its own timeout, rc logged
  local prof="${HG_PROFILE:-}" ts="${HG_TS:-yes}" rc
  rc=0; ext g-nm-restart 60 systemctl restart NetworkManager || rc=$?; log "guard: rung 1 restart NetworkManager rc=$rc"
  if [ -n "$prof" ] && [[ "$prof" =~ ^[0-9a-fA-F-]+$ ]]; then
    rc=0; ext g-nmcli 60 nmcli con up uuid "$prof" >/dev/null 2>&1 || rc=$?; log "guard: rung 1 nmcli con up rc=$rc"
  fi
  rc=0; ext g-ssh 60 systemctl restart ssh.socket || rc=$?; log "guard: rung 1 restart ssh.socket rc=$rc"
  if [ "$ts" = yes ]; then rc=0; ext g-ts 60 systemctl restart tailscaled || rc=$?; log "guard: rung 1 restart tailscaled rc=$rc"; fi
}
guard_release_links() { # after a netplan move-away: networkd keeps a link configured from the removed yaml and NetworkManager leaves it unmanaged
  local -a links=(); local i rc out
  IFS=, read -r -a links <<<"${HG[ifaces]:-}"
  if have networkctl; then
    rc=0; ext g-networkctl-reload 30 networkctl reload || rc=$?; log "guard: networkctl reload rc=$rc"
  else log "guard: networkctl is absent: the networkd link release is skipped"; fi
  for i in "${links[@]}"; do
    [[ "$i" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { log "guard: odd interface name skipped in the link release"; continue; }
    if have networkctl; then rc=0; ext g-networkctl-reconf 30 networkctl reconfigure "$i" || rc=$?; log "guard: networkctl reconfigure $i rc=$rc"; fi
    if have nmcli; then
      rc=0; out="$(ext g-nmcli-managed 30 nmcli dev set "$i" managed yes 2>&1)" || rc=$?
      log "guard: nmcli dev set $i managed yes rc=$rc${out:+ ($(cut -c1-160 <<<"${out%%$'\n'*}"))}"
    else log "guard: nmcli is absent: $i is not set managed"; fi
  done
}
guard_rung2_restore() { # restore /etc/NetworkManager and /etc/sysctl.d from the backup (files are overwritten, nothing is deleted), restart NM
  local base="$BACKUP_DIR/baseline/files/etc" d rc=0
  for d in NetworkManager sysctl.d; do
    if [ -d "$base/$d" ]; then
      rc=0; ext g-restore 60 cp -a -- "$base/$d/." "$ETC/$d/" || rc=$?
      log "guard: rung 2 restore $ETC/$d from the backup rc=$rc"
    else
      log "guard: rung 2 has no backup of $d ($base/$d), skipped"
    fi
  done
  rc=0; ext g-nm-restart 60 systemctl restart NetworkManager || rc=$?; log "guard: rung 2 restart NetworkManager rc=$rc"
  if [ -n "${HG_PROFILE:-}" ] && [[ "$HG_PROFILE" =~ ^[0-9a-fA-F-]+$ ]]; then rc=0; ext g-nmcli 60 nmcli con up uuid "$HG_PROFILE" >/dev/null 2>&1 || rc=$?; log "guard: rung 2 nmcli con up rc=$rc"; fi
}

cmd_guard_tick() { # internal: the body of m2u-guard.service
  local -A GST=()
  local mode class reason prev_unhealthy local_now=0 foreign=() f dest observe=0 busy=0 rung2_start r1=0 rc stage cnt
  umask 077
  require_root guard-tick || return 2
  mkdir -p "$LOG_DIR" "$STATE_DIR" || return 1
  GT_LADDER=""; GT_LAST_ACTION=""
  kv_load "$F_GUARD_STATE" GST || true
  mode="${GST[mode]:-off}"
  case "$mode" in armed) ;; observe) observe=1 ;; *) log "guard-tick: mode=$mode, nothing to do"; return 0 ;; esac
  guard_kv 1 "epoch=$(now)" || log "guard-tick: cannot write the starting epoch"
  guard_derive_mirror || log "guard-tick: cannot re-derive the mirror"
  kv_load "$F_GUARD_ENV" HG || true
  HG_PROFILE="${HG[wired_profile]:-}"; HG_TS="${HG[tailscale_required]:-yes}"
  streak_load
  prev_unhealthy="$STREAK_UNHEALTHY"; rung2_start="$STREAK_RUNG2"
  health || true
  class="$H_CLASS"; reason="$H_REASON"
  mapfile -t foreign < <(foreign_netplan)
  if [ "$class" = healthy ] || [ "$class" = degraded ]; then
    [ "$class" = degraded ] && log "guard: degraded, no action: $reason"
    if [ "$prev_unhealthy" -gt 0 ]; then
      log "guard: healthy again after $prev_unhealthy unhealthy checks (streak reset)"
      post_webhook "guard: healthy again after $prev_unhealthy unhealthy checks" || true
    else
      log "guard: tick healthy"
    fi
    STREAK_UNHEALTHY=0; STREAK_LOCAL_SEEN=no; STREAK_LOCAL_COUNT=0; STREAK_RUNG2=no
    streak_save || log "guard-tick: cannot write guard.streak"
    guard_kv 1 "epoch=$(now)" || true
    return 0
  fi
  # unhealthy: classify (a foreign netplan yaml is always local), then update the streak counts before anything acts
  STREAK_UNHEALTHY=$((STREAK_UNHEALTHY + 1))
  if [ "${#foreign[@]}" -gt 0 ] && [ -n "${foreign[0]}" ]; then class=local; reason="foreign netplan yaml: ${foreign[*]##*/}"; fi
  if [ "$class" = local ]; then local_now=1; fi
  if [ "$local_now" -eq 1 ] && [ "$STREAK_LOCAL_SEEN" = no ]; then STREAK_LOCAL_SEEN=yes; STREAK_LOCAL_COUNT=1
  elif [ "$local_now" -eq 1 ]; then STREAK_LOCAL_COUNT=$((STREAK_LOCAL_COUNT + 1))
  elif [ "$STREAK_LOCAL_SEEN" = yes ]; then
    # A4: an upstream check ends the local segment. Fail-safe: only consecutive local checks count toward rungs 2 and 3, so one
    # early local check followed by a long outage can never reach the 9th-check reboot (a stricter reading of the contract's
    # "from the first local check"; the cost is a slower reboot when local and upstream checks alternate).
    log "guard: upstream check ends the local segment (local_count was $STREAK_LOCAL_COUNT): rungs 2 and 3 restart their count"
    STREAK_LOCAL_SEEN=no; STREAK_LOCAL_COUNT=0; STREAK_RUNG2=no
  fi
  log "guard: unhealthy check class=$class reason=\"$reason\" unhealthy=$STREAK_UNHEALTHY local_seen=$STREAK_LOCAL_SEEN local_count=$STREAK_LOCAL_COUNT mode=$mode"
  streak_save || log "guard-tick: cannot write guard.streak" # counts first: a tick killed mid-ladder must not lose them
  guard_busy && busy=1 || true
  # item 0: the netplan move-away, on every unhealthy check, also while busy
  if [ "${#foreign[@]}" -gt 0 ] && [ -n "${foreign[0]}" ]; then
    if [ "$observe" -eq 1 ]; then log "guard: observe: would move away ${foreign[*]##*/} from $NETPLAN_DIR, then release the guarded links (networkctl reload and reconfigure, nmcli dev set managed yes)"
    else
      mkdir -p "$NETPLAN_MOVED" || true
      for f in "${foreign[@]}"; do
        dest="$NETPLAN_MOVED/${f##*/}.$(now)"
        rc=0; ext g-netplan-mv 30 mv -f -- "$f" "$dest" || rc=$?
        guard_note netplan-moveaway "netplan move-away of ${f##*/} to $dest rc=$rc"
      done
      if have netplan; then rc=0; ext g-netplan-gen 60 netplan generate || rc=$?; log "guard: netplan generate rc=$rc"; fi
      guard_release_links
    fi
  fi
  # rung 1: the first check, every 5th check after it and the first local check of a streak
  if [ "$STREAK_UNHEALTHY" -eq 1 ] || [ $(((STREAK_UNHEALTHY - 1) % STREAK_UNHEALTHY_REPEAT)) -eq 0 ] || { [ "$local_now" -eq 1 ] && [ "$STREAK_LOCAL_COUNT" -eq 1 ]; }; then r1=1; fi
  if [ "$r1" -eq 1 ]; then
    if [ "$observe" -eq 1 ]; then log "guard: observe: would run rung 1 (restart NetworkManager, nmcli con up, ssh.socket, tailscaled)"
    else guard_note rung1 "rung 1 (unhealthy=$STREAK_UNHEALTHY)"; guard_rung1; fi
  fi
  if [ "$STREAK_LOCAL_SEEN" = yes ]; then
    # rung 2: local only, from the 4th local check, once per streak; deferred while busy
    if [ "$STREAK_LOCAL_COUNT" -ge "$RUNG2_AT" ] && [ "$STREAK_RUNG2" != yes ]; then
      if [ "$observe" -eq 1 ]; then log "guard: observe: would run rung 2 (restore /etc/NetworkManager and /etc/sysctl.d)"; STREAK_RUNG2=yes
      elif [ "$busy" -eq 1 ]; then guard_note deferred "deferred: package run ($BUSY_WHY): rung 2 restore waits"
      else STREAK_RUNG2=yes; streak_save || log "guard-tick: cannot write guard.streak" # recorded before the restore, which may hang
        guard_note rung2 "rung 2 (local_count=$STREAK_LOCAL_COUNT)"; guard_rung2_restore
        post_webhook "guard: rung 2 restored /etc/NetworkManager and /etc/sysctl.d" || true; fi
    fi
    # rung 3: local only, from the 9th local check, never on the tick that ran rung 2 (rung2_done is read at the start of the tick)
    if [ "$STREAK_LOCAL_COUNT" -ge "$RUNG3_AT" ] && [ "$rung2_start" = yes ]; then
      if [ "$observe" -eq 1 ]; then log "guard: observe: would reboot once if the stage key allows it"
      elif [ "$busy" -eq 1 ]; then guard_note deferred "deferred: package run ($BUSY_WHY): the reboot waits, the counter is unchanged"
      else
        if ! stage="$(reboots_stage)"; then log "guard: no reboot: stage key missing"
        elif ! cnt="$(reboots_count "$stage")"; then log "guard: no reboot: stage key $stage has no valid count"
        elif [ "$cnt" -ge 1 ]; then log "guard: no reboot: stage $stage already used its reboot (count=$cnt)"
        elif guard_busy; then guard_note deferred "deferred: package run ($BUSY_WHY) started during the ladder: the reboot waits, the counter is unchanged"
        else
          # the counter goes to disk (and the mirror) BEFORE the reboot call, so a reboot loop is impossible
          if kv_set_file "$F_REBOOTS" 0600 0 "$stage=$((cnt + 1))"; then
            guard_mirror "$stage=$((cnt + 1))" || log "guard: cannot mirror the counter"
            guard_note rung3 "rung 3: rebooting (stage=$stage count=$((cnt + 1)))"
            post_webhook "guard: rung 3 rebooting (stage $stage)" || true
            rc=0; ext g-reboot 60 systemctl reboot || rc=$?; log "guard: systemctl reboot rc=$rc"
            if [ "$rc" -ne 0 ]; then rc=0; ext g-reboot-force 60 systemctl --force reboot || rc=$?; log "guard: systemctl --force reboot rc=$rc"; fi # the counter is spent: do not strand the box
          else log "guard: no reboot: cannot write the counter"; fi
        fi
      fi
    fi
  else
    # upstream: only rung 1 repeats; rungs 2 and 3 never run
    guard_note upstream "upstream unreachable ($class: $reason): rung 1 only, no restore, no reboot"
  fi
  streak_save || log "guard-tick: cannot write guard.streak"
  # the first-unhealthy post goes out after the repairs: during an outage a slow curl is dead time before the action
  if [ "$prev_unhealthy" -eq 0 ]; then post_webhook "guard: unhealthy ($class): $reason" || true; fi
  local kv=("epoch=$(now)")
  if [ "$observe" -eq 0 ]; then
    if [ -n "$GT_LAST_ACTION" ]; then kv+=("last_action=$GT_LAST_ACTION" "last_action_epoch=$(now)"); fi
    if [ -n "$GT_LADDER" ]; then kv+=("last_ladder=$GT_LADDER" "last_ladder_epoch=$(now)"); fi
  fi
  guard_kv 1 "${kv[@]}" || log "guard-tick: cannot write guard.state"
  return 0
}

# ---- guard arm|observe|disarm, watch on|off, watch-tick ------------------------------------------------------------------------------
JOURNAL_DIR="${M2U_JOURNAL_DIR:-/var/log/journal}"

unit_install() { printf '%s' "$2" | atomic_write "$SYSTEMD_DIR/$1" 0644; } # <unit file name> <text>

guard_units_write() {
  mkdir -p "$SYSTEMD_DIR" || return 1
  unit_install m2u-guard.service "[Unit]
Description=m2u guard: one network health check and its repair ladder
[Service]
Type=oneshot
TimeoutStartSec=600
ExecStart=$INSTALLED guard-tick
" || return 1
  unit_install m2u-guard.timer "[Unit]
Description=m2u guard timer
[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
AccuracySec=5s
[Install]
WantedBy=timers.target
"
}

guard_off_files() { # remove the guard's timer, service and inputs (logs and guard.state stay); mode=off
  ext g-disable "$T_SHORT" systemctl disable --now m2u-guard.timer >/dev/null 2>&1 || log "guard: disable m2u-guard.timer returned $? (not installed or already off)"
  rm -f "$SYSTEMD_DIR/m2u-guard.timer" "$SYSTEMD_DIR/m2u-guard.service" "$F_GUARD_ENV" "$F_GUARD_ENV.cand" "$F_STREAK"
  ext g-reload "$T_SHORT" systemctl daemon-reload || log "guard: daemon-reload returned $?"
  guard_kv 1 mode=off "epoch=$(now)"
}

guard_arm() { # <arm|observe> --iface <name>[,<name>] [--no-tailscale]
  local sub="$1" mode ifs="" tsreq=yes i wired gw="" prof="" out arr=() k
  local -A OLD=()
  shift
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --iface) [ "$#" -ge 2 ] || { err "missing value for --iface"; return 2; }; ifs="$2"; shift 2 ;;
      --no-tailscale) tsreq=no; shift ;;
      *) err "unknown argument: $1"; return 2 ;;
    esac
  done
  [ -n "$ifs" ] || { err "usage: guard $sub --iface <name>[,<name>] [--no-tailscale]"; return 2; }
  IFS=, read -r -a arr <<<"$ifs"
  if [ "${#arr[@]}" -lt 1 ] || [ "${#arr[@]}" -gt 2 ]; then err "--iface takes one or two interface names"; return 2; fi
  if [ "$sub" = arm ]; then mode=armed; else mode=observe; fi
  RES=()
  for i in "${arr[@]}"; do
    if [[ "$i" =~ ^[A-Za-z0-9._-]+$ ]] && [ -e "$SYS_NET/$i" ]; then chk "iface:$i" 0 "interface $i exists"; else chk "iface:$i" 1 "interface '$i' does not exist in $SYS_NET"; fi
  done
  if res_has_fail; then step_summary "guard $sub" || true; return 1; fi
  wired="${arr[0]}"
  if [ -e "$SYS_NET/$wired/wireless" ]; then chk wired-first 1 "the first --iface ($wired) is wireless: the wired interface must be named first"; else chk wired-first 0 "$wired is not wireless"; fi
  if h_route && [[ "${H_ROUTE_GWS[$wired]:-}" =~ ^[0-9.]+$ ]]; then gw="${H_ROUTE_GWS[$wired]}"; chk gateway 0 "gateway $gw read from the default route via $wired"; else chk gateway 1 "cannot read the gateway of the default route via $wired (ip -4 route show default)"; fi
  out="$(ext nmcli "$T_SHORT" nmcli -t -g GENERAL.CON-UUID device show "$wired" 2>/dev/null | head -n 1 || true)"
  if [[ "$out" =~ ^[0-9a-fA-F-]{36}$ ]]; then prof="$out"; chk wired-profile 0 "NetworkManager profile $prof is active on $wired"; else chk wired-profile 1 "no active NetworkManager profile on $wired"; fi
  if res_has_fail; then step_summary "guard $sub" || true; return 1; fi
  printf 'ifaces=%s\ntailscale_required=%s\ngateway=%s\nwired_profile=%s\n' "$ifs" "$tsreq" "$gw" "$prof" | atomic_write "$F_GUARD_ENV.cand" 0600 || { chk guard-env 1 "cannot write the candidate guard.env"; step_summary "guard $sub" || true; return 1; }
  health "$F_GUARD_ENV.cand" || true
  if [ "$H_CLASS" != healthy ]; then
    rm -f "$F_GUARD_ENV.cand"
    chk healthy 1 "the box is not healthy right now ($H_CLASS: $H_REASON): nothing was installed"
    step_summary "guard $sub" || true; return 1
  fi
  chk healthy 0 "health is green with these inputs"
  mv -f "$F_GUARD_ENV.cand" "$F_GUARD_ENV" || { chk guard-env 1 "cannot move guard.env into place"; step_summary "guard $sub" || true; return 1; }
  printf 'unhealthy=0\nlocal_seen=no\nlocal_count=0\nrung2_done=no\n' | atomic_write "$F_STREAK" 0600 || { chk guard-streak 1 "cannot write guard.streak"; step_summary "guard $sub" || true; return 1; }
  kv_load "$F_GUARD_STATE" OLD || true
  local kv=("mode=$mode" "ifaces=$ifs" "tailscale_required=$tsreq" "epoch=$(now)")
  for k in last_action=none last_action_epoch=0 last_ladder=none last_ladder_epoch=0; do
    if [ -z "${OLD[${k%%=*}]+x}" ]; then kv+=("$k"); fi
  done
  if ! guard_kv 1 "${kv[@]}" || ! guard_derive_mirror; then chk guard-state 1 "cannot write $F_GUARD_STATE"; guard_off_files || true; step_summary "guard $sub" || true; return 1; fi
  if ! guard_units_write || ! ext g-reload "$T_SHORT" systemctl daemon-reload || ! ext g-enable "$T_SHORT" systemctl enable --now m2u-guard.timer; then
    chk guard-units 1 "cannot install or start m2u-guard.timer: the guard is switched off again"
    guard_off_files || true; step_summary "guard $sub" || true; return 1
  fi
  chk guard-units 0 "m2u-guard.timer installed and started (mode=$mode, ifaces=$ifs, tailscale_required=$tsreq)"
  step_summary "guard $sub"
}

cmd_guard() {
  local sub="${1:-}" rc=0
  case "$sub" in arm | observe | disarm) shift ;; *) err "usage: guard arm|observe --iface <name>[,<name>] [--no-tailscale] | guard disarm"; return 2 ;; esac
  host_preflight || return 2
  require_root guard || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  chmod 0700 "$STATE_DIR"
  take_busy_lock || return 1
  if [ "$sub" = disarm ]; then
    [ "$#" -eq 0 ] || { err "usage: guard disarm"; return 2; }
    guard_off_files || rc=$?
    log "guard disarmed (mode=off, rc=$rc); logs are kept"
    return "$rc"
  fi
  guard_arm "$sub" "$@" || rc=$?
  return "$rc"
}

watch_units_write() {
  mkdir -p "$SYSTEMD_DIR" "$(dirname "$TMPFILES_CONF")" || return 1
  unit_install m2u-watch.service "[Unit]
Description=m2u watch: one health line to the journal and $F_WATCH_LOG
[Service]
Type=oneshot
TimeoutStartSec=45
ExecStart=$INSTALLED watch-tick
" || return 1
  unit_install m2u-watch.timer "[Unit]
Description=m2u watch timer
[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
AccuracySec=1s
[Install]
WantedBy=timers.target
" || return 1
  # /run is tmpfs: the dir and the (empty = unparsable = fail closed) lanwatch.state that the monitor overwrites in place come back every boot
  printf 'd /run/m2u 0755 owner owner -\nf /run/m2u/lanwatch.state 0644 owner owner -\n' | atomic_write "$TMPFILES_CONF" 0644 || return 1
  ext w-tmpfiles "$T_SHORT" systemd-tmpfiles --create "$TMPFILES_CONF"
}

cmd_watch() {
  local sub="${1:-}" rc=0
  case "$sub" in on | off) ;; *) err "usage: watch on|off"; return 2 ;; esac
  [ "$#" -eq 1 ] || { err "usage: watch on|off"; return 2; }
  host_preflight || return 2
  require_root watch || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  take_busy_lock || return 1
  RES=()
  if [ "$sub" = on ]; then
    if watch_units_write && ext w-reload "$T_SHORT" systemctl daemon-reload && ext w-enable "$T_SHORT" systemctl enable --now m2u-watch.timer; then
      chk watch-units 0 "m2u-watch.timer installed and started; $TMPFILES_CONF written"
    else
      chk watch-units 1 "cannot install or start m2u-watch.timer"
    fi
    if [ -d "$JOURNAL_DIR" ]; then chk journal-persistent 0 "$JOURNAL_DIR exists: the watch lines survive a reboot in the journal"
    else skip journal-persistent "$JOURNAL_DIR is absent: the journal is volatile, $F_WATCH_LOG is the durable copy"; fi
  else
    ext w-disable "$T_SHORT" systemctl disable --now m2u-watch.timer >/dev/null 2>&1 || log "watch: disable m2u-watch.timer returned $? (not installed or already off)"
    rm -f "$SYSTEMD_DIR/m2u-watch.timer" "$SYSTEMD_DIR/m2u-watch.service" "$TMPFILES_CONF"
    if ext w-reload "$T_SHORT" systemctl daemon-reload; then chk watch-off 0 "m2u-watch removed (logs kept)"; else chk watch-off 1 "daemon-reload failed after removing the watch units"; fi
  fi
  step_summary "watch $sub" || rc=1
  return "$rc"
}

# the body of m2u-watch.service: one key=value line (journald via logger, and $F_WATCH_LOG); every external call is under timeout
cmd_watch_tick() {
  local ts ep boot dev="none" metric="-" gw="" gwrc="none" ssh ts_st nm failed m2u load line out l best=999999 d m size
  umask 022
  require_root watch-tick || return 2
  mkdir -p "$LOG_DIR" || return 1
  mkdir -p "$RUN_DIR" || return 1
  ext w-chown "$T_PROBE" chown owner:owner "$RUN_DIR" || log "watch-tick: chown of $RUN_DIR failed"
  chmod 0755 "$RUN_DIR" || true
  if [ ! -e "$F_LANWATCH" ]; then # the tmpfiles entry normally made it; the monitor needs an existing owner-owned file to write in place
    : >"$F_LANWATCH" && chmod 0644 "$F_LANWATCH" && ext w-chown "$T_PROBE" chown owner:owner "$F_LANWATCH" || log "watch-tick: cannot create $F_LANWATCH"
  fi
  ts="$(utc)"; ep="$(now)"
  boot="$(tr -d '\n' <"$BOOT_ID_FILE" 2>/dev/null || true)"; boot="${boot:-unknown}"
  out="$(ext w-route "$T_PROBE" ip -4 route show default 2>/dev/null || true)"
  while IFS= read -r l; do
    [[ "$l" == default* ]] || continue
    d=""; m=0
    if [[ "$l" =~ dev[[:space:]]+([^[:space:]]+) ]]; then d="${BASH_REMATCH[1]}"; fi
    if [[ "$l" =~ metric[[:space:]]+([0-9]+) ]]; then m="${BASH_REMATCH[1]}"; fi
    if [ "$m" -lt "$best" ]; then best="$m"; dev="${d:-none}"; metric="$m"; gw=""; [[ "$l" =~ via[[:space:]]+([0-9.]+) ]] && gw="${BASH_REMATCH[1]}"; fi
  done <<<"$out"
  if [ -n "$gw" ]; then gwrc=0; h_ping "$gw" || gwrc=$?; fi
  ssh="$(probe_unit_state ssh.socket)"; ts_st="$(probe_unit_state tailscaled)"; nm="$(probe_unit_state NetworkManager)"
  failed="$(ext w-failed "$T_PROBE" systemctl --failed --no-legend --plain --no-pager 2>/dev/null | sed '/^$/d' | wc -l || true)"
  m2u="$(ext w-units "$T_PROBE" systemctl list-units 'm2u-*' --all --no-legend --plain --no-pager 2>/dev/null | awk 'NF >= 3 { printf "%s%s=%s", (n++ ? "," : ""), $1, $3 }' || true)"
  load="$(awk '{ printf "%s,%s,%s", $1, $2, $3 }' "$LOADAVG" 2>/dev/null || true)"
  line="ts=$ts epoch=$ep boot_id=${boot} route_dev=$dev route_metric=$metric gw_ping_rc=$gwrc ssh_socket=${ssh:-unknown} tailscaled=${ts_st:-unknown} networkmanager=${nm:-unknown} failed_units=${failed// /} m2u_units=${m2u:-none} load=${load:-unknown}"
  ext w-logger "$T_PROBE" logger -t m2u-watch -- "$line" || log "watch-tick: logger failed rc=$?"
  if [ -f "$F_WATCH_LOG" ]; then
    size="$(stat -c %s "$F_WATCH_LOG" 2>/dev/null || echo 0)"
    if [ "$size" -ge "$WATCH_MAX_BYTES" ]; then mv -f "$F_WATCH_LOG" "$F_WATCH_LOG.1" || log "watch-tick: cannot rotate $F_WATCH_LOG"; fi
  fi
  printf '%s\n' "$line" >>"$F_WATCH_LOG" || { log "watch-tick: cannot append to $F_WATCH_LOG"; return 1; }
  chmod 0644 "$F_WATCH_LOG" || true
}

# ---- bootprep [--refresh] -------------------------------------------------------------------------------------------------------------
BP_RUN=""
BP_NORMAL=""
BP_ENTS=""
BP_LINUX=""
BP_UUID=""
BP_WHY=""
BP_REFRESH=0
BP_MUT=0
BP_DONE=0
BP_HAD_CUSTOM=0
BP_HAD_DROPIN=0
BP_STEP="bootprep"
BP_SAVED="$STATE_DIR/bootprep.saved"   # rollback copies of what bootprep rewrites (a directory)

ent_f() { awk -F'\t' -v n="$2" '{ print $n; exit }' <<<"$1"; } # <entry line> <field number>

# The kernel command line of the known-good entry: root=UUID= from findmnt, the rest from /proc/cmdline, panic=30 ensured, the token added.
bp_cmdline_args() { # <uuid>
  local cmdline tok out="" toks=()
  cmdline="$(cat "$PROC_CMDLINE" 2>/dev/null)" || { BP_WHY="cannot read $PROC_CMDLINE"; return 1; }
  read -r -a toks <<<"$cmdline"
  for tok in "${toks[@]}"; do
    case "$tok" in BOOT_IMAGE=* | root=* | m2u_entry=* | panic=*) continue ;; esac
    [[ "$tok" =~ ^[A-Za-z0-9._,:=/@+-]+$ ]] || { BP_WHY="odd kernel command line token '$tok'"; return 1; }
    out="$out $tok"
  done
  printf 'root=UUID=%s%s panic=30 m2u_entry=good' "$1" "$out"
}

# The 40_custom text between the m2u markers: the default entry's own body (insmod, search, ...) with its linux and initrd lines
# replaced by the known-good copies in /boot/m2u-good/ (a subdirectory: 10_linux's /boot/vmlinuz-* scan never sees them).
bp_entry_block() { # <default entry's qualified id> <version> <uuid>
  local args body gl gi kdir
  args="$(bp_cmdline_args "$3")" || return 1
  kdir="${BP_LINUX%/*}"
  gl=$'\tlinux\t'"$kdir/m2u-good/vmlinuz-$2 $args"
  gi=$'\tinitrd\t'"$kdir/m2u-good/initrd.img-$2"
  body="$(GL="$gl" GI="$gi" grub_entries "$1")" || { BP_WHY="cannot read the body of entry $1"; return 1; }
  case "$body" in *"/m2u-good/vmlinuz-"*) ;; *) BP_WHY="entry $1 has no linux line to clone"; return 1 ;; esac
  printf '# BEGIN m2u (written by host-mint-convert.sh bootprep; do not edit)\nmenuentry %s --id %s {\n%s\n}\n# END m2u\n' "'m2u known-good (last proven kernel and initramfs)'" "$KNOWN_GOOD_ENTRY" "$body"
}

bp_custom_text() { # <block>: the 40_custom file with its m2u block replaced (or appended)
  local block="$1"
  if [ -e "$GRUB_CUSTOM" ]; then
    awk '/^# BEGIN m2u/ { skip = 1 } !skip { print } /^# END m2u/ { skip = 0 }' "$GRUB_CUSTOM"
  else
    printf '#!/bin/sh\nexec tail -n +3 $0\n# This file provides an easy way to add custom menu entries.  Simply type the\n# menu entries you want to add after this comment.  Be careful not to change\n# the exec tail line above.\n'
  fi
  printf '%s\n' "$block"
}
bp_current_block() { [ -e "$GRUB_CUSTOM" ] && awk '/^# BEGIN m2u/ { f = 1 } f { print } /^# END m2u/ { f = 0 }' "$GRUB_CUSTOM" || true; }

bp_dropin_text() {
  printf '%s\n' '# m2u: written by host-mint-convert.sh bootprep (never edit /etc/default/grub for these)' \
    'GRUB_DEFAULT=saved' 'GRUB_SAVEDEFAULT=false' \
    'case " $GRUB_CMDLINE_LINUX_DEFAULT " in *" panic=30 "*) ;; *) GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT panic=30" ;; esac' \
    'GRUB_RECORDFAIL_TIMEOUT=5'
}

# The two known-good copies: temp names first, hash-verified against the running files, then an atomic mv over the final names.
bp_record_good() { # <version>: rewrite the hash record from the files that exist now
  local ver="$1" f h out=""
  for f in "vmlinuz-$ver" "initrd.img-$ver"; do
    if [ -e "$GOOD_DIR/$f" ]; then h="$(sha_of "$GOOD_DIR/$f")" || return 1; out="$out$h  $f"$'\n'; fi
  done
  printf '%s' "$out" | atomic_write "$F_KNOWN_GOOD" 0600
}
bp_copy_good() { # <version>
  local ver="$1" f src want got need=0 avail kind
  declare -A WANT=()
  mkdir -p "$GOOD_DIR" || { chk known-good-copies 1 "cannot create $GOOD_DIR"; return 1; }
  chmod 0755 "$GOOD_DIR" || true
  for f in "vmlinuz-$ver" "initrd.img-$ver"; do need=$((need + $(stat -c %s "$BOOT/$f" 2>/dev/null || echo 0))); done
  avail="$(df -Pk "$BOOT" 2>/dev/null | awk 'NR == 2 { print $4 * 1024 }')"
  if [[ "$avail" =~ ^[0-9]+$ ]] && [ "$avail" -lt $((need + 20 * 1024 * 1024)) ]; then chk boot-space 1 "$BOOT has $avail bytes free, the copies need $need plus a margin"; return 1; fi
  for f in "vmlinuz-$ver" "initrd.img-$ver"; do
    src="$BOOT/$f"
    WANT[$f]="$(sha_of "$src")" || { chk known-good-copies 1 "cannot hash $src"; return 1; }
    if ! ext cp-good 300 cp -- "$src" "$GOOD_DIR/$f.new"; then chk known-good-copies 1 "cannot copy $src"; return 1; fi
    got="$(sha_of "$GOOD_DIR/$f.new" || true)"
    if [ "$got" != "${WANT[$f]}" ]; then rm -f "$GOOD_DIR/$f.new"; chk known-good-copies 1 "the temp copy of $f does not match its source hash: the old copies are untouched"; return 1; fi
  done
  after good-temp || return 1
  for f in "vmlinuz-$ver" "initrd.img-$ver"; do
    if ! mv -f "$GOOD_DIR/$f.new" "$GOOD_DIR/$f"; then chk known-good-copies 1 "cannot move $f.new into place"; return 1; fi
    bp_record_good "$ver" || { chk known-good-copies 1 "cannot record the copy hashes"; return 1; }
    case "$f" in vmlinuz-*) kind=kernel ;; *) kind=initrd ;; esac
    after "good-mv-$kind" || return 1
  done
  chk known-good-copies 0 "known-good copies of vmlinuz-$ver and initrd.img-$ver in $GOOD_DIR match the running files"
}

# the read-only part: every refusal, no action taken
bp_checks() {
  local spec line ver ini uuid want
  BP_RUN="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  if [ -z "$BP_RUN" ]; then chk running-kernel 1 "uname -r is empty"; return 1; fi
  if boot_grub_fs_ok; then chk grub-fs 0 "$BP_FS_WHY"; else chk grub-fs 1 "$BP_FS_WHY"; fi
  if [ ! -r "$GRUB_CFG" ]; then chk grub-cfg 1 "cannot read $GRUB_CFG"; return 1; fi
  if ! BP_ENTS="$(grub_entries)" || [ -z "$BP_ENTS" ]; then chk grub-cfg 1 "$GRUB_CFG lists no menu entry"; return 1; fi
  if ! spec="$(grub_default_spec)"; then chk default-entry 1 "$GRUB_CFG has no set default= line"; return 1; fi
  if ! line="$(grub_resolve_spec "$spec" "$BP_ENTS")"; then chk default-entry 1 "the default '$spec' names no top-level menuentry (a submenu default is refused)"; return 1; fi
  BP_NORMAL="$(ent_f "$line" 1)"; BP_LINUX="$(ent_f "$line" 4)"; ini="$(ent_f "$line" 5)"
  if [ "$(ent_f "$line" 2)" = "$KNOWN_GOOD_ENTRY" ]; then chk default-entry 1 "the default entry is $KNOWN_GOOD_ENTRY"; return 1; fi
  ver="$(linux_version "$BP_LINUX" || true)"
  if [ "$ver" = "$BP_RUN" ]; then chk default-is-running 0 "the default entry $BP_NORMAL boots $ver, the running kernel"; else chk default-is-running 1 "the default entry $BP_NORMAL boots '${ver:-?}', not the running kernel $BP_RUN: reboot first"; fi
  if [ "${ini##*/}" = "initrd.img-$BP_RUN" ]; then chk default-initrd 0 "its initrd is $ini"; else chk default-initrd 1 "its initrd is '${ini:-none}', expected .../initrd.img-$BP_RUN"; fi
  if [ -f "$BOOT/vmlinuz-$BP_RUN" ] && [ -f "$BOOT/initrd.img-$BP_RUN" ]; then chk boot-files 0 "$BOOT has vmlinuz-$BP_RUN and initrd.img-$BP_RUN"; else chk boot-files 1 "$BOOT lacks vmlinuz-$BP_RUN or initrd.img-$BP_RUN"; fi
  uuid="$(ext findmnt-uuid "$T_SHORT" findmnt -no UUID / 2>/dev/null | head -n 1 || true)"
  if [[ "$uuid" =~ ^[A-Za-z0-9-]+$ ]]; then
    BP_UUID="$uuid"
    want="$(cat "$BACKUP_DIR/baseline/state/root-uuid.txt" 2>/dev/null || true)"
    if [ -n "$want" ] && [ "$want" != "$uuid" ]; then chk root-uuid 1 "root UUID '$uuid' differs from the backup's '$want'"; else chk root-uuid 0 "root=UUID=$uuid"; fi
  else chk root-uuid 1 "no root filesystem UUID from findmnt"; fi
  if known_good_boot; then chk known-good-boot 1 "this is a known-good boot (m2u_entry=good token or BOOT_IMAGE under m2u-good/): reboot into the normal entry first"
  else
    case "$?" in 2) chk known-good-boot 1 "cannot read $PROC_CMDLINE" ;; *) chk known-good-boot 0 "this is a normal boot" ;; esac
  fi
  return 0
}

# The expected /boot set as text: the -xdev hash set minus grub/grubenv; rc 1 cannot hash, rc 2 an efi/ path leaked in.
bp_expected_text() {
  local cur
  cur="$(boot_hash_set)" || return 1
  cur="$(set_filter "grub/grubenv" "" <<<"$cur")"
  if grep -q '^[0-9a-f]\{64\}  efi/' <<<"$cur"; then return 2; fi
  printf '%s\n' "$cur"
}
bp_write_expected() {
  local cur rc=0
  cur="$(bp_expected_text)" || rc=$?
  case "$rc" in
    0) ;;
    2) chk expected-set 1 "an efi/ path is in the /boot hash set (the ESP must stay outside it)"; return 1 ;;
    *) chk expected-set 1 "cannot hash $BOOT (find -xdev or sha256sum failed)"; return 1 ;;
  esac
  printf '%s\n' "$cur" | atomic_write "$F_BOOT_EXPECTED" 0600 || { chk expected-set 1 "cannot write $F_BOOT_EXPECTED"; return 1; }
  chk expected-set 0 "$(basename "$F_BOOT_EXPECTED") written ($(grep -c . <<<"$cur" || true) files, grub/grubenv excluded, no efi/ path)"
}

# set saved_entry to <entry> and read it back
bp_set_default() { # <entry>
  local sv
  if ! ext grub-set-default "$T_SHORT" grub-set-default "$1"; then chk saved-entry 1 "grub-set-default $1 failed"; return 1; fi
  sv="$(grub_saved_entry || true)"
  if [ "$sv" != "$1" ]; then chk saved-entry 1 "grub-editenv list shows saved_entry '${sv:-none}', expected '$1'"; return 1; fi
  chk saved-entry 0 "saved_entry=$1 (read back from grub-editenv)"
}

bp_save_for_rollback() {
  rm -rf "$BP_SAVED" # a leftover from an earlier run must never be restored by this one
  mkdir -p "$BP_SAVED" || return 1
  cp -p "$GRUB_CFG" "$BP_SAVED/grub.cfg" || return 1
  if [ -e "$GRUB_CUSTOM" ]; then BP_HAD_CUSTOM=1; cp -p "$GRUB_CUSTOM" "$BP_SAVED/40_custom" || return 1; else BP_HAD_CUSTOM=0; fi
  if [ -e "$GRUB_DROPIN" ]; then BP_HAD_DROPIN=1; cp -p "$GRUB_DROPIN" "$BP_SAVED/60-m2u.cfg" || return 1; else BP_HAD_DROPIN=0; fi
  local f
  for f in "$F_BOOT_EXPECTED" "$F_BOOT_ENV" "$F_KNOWN_GOOD"; do
    if [ -e "$f" ]; then cp -p "$f" "$BP_SAVED/${f##*/}" || return 1; fi
  done
}
# Mint's ubuntu-system-adjustments.service rewrites grub.cfg at every start and stop (adjust-grub-title), so a grub.cfg hashed into the
# expected set changed again at the next shutdown. Stop it now (its ExecStop runs one last time, before update-grub) and mask it.
BP_MASKED=0 # 1 when this run did the mask (a rollback undoes only that)
bp_neutralize_mint_adjuster() {
  local st act
  BP_MASKED=0
  if [ ! -e "$MINT_ADJ_FILE" ]; then skip mint-grub-adjuster "$MINT_ADJ_UNIT is not installed ($MINT_ADJ_FILE is absent): nothing rewrites grub.cfg"; return 0; fi
  st="$(ext is-enabled "$T_SHORT" systemctl is-enabled "$MINT_ADJ_UNIT" 2>/dev/null | head -n 1 || true)"
  act="$(unit_state "$MINT_ADJ_UNIT")"; act="${act%%$'\n'*}"
  if [ "$st" = masked ] && [ "$act" != active ] && [ "$act" != activating ] && [ "$act" != deactivating ]; then
    chk mint-grub-adjuster 0 "$MINT_ADJ_UNIT was already masked and is $act: nothing to do"; return 0
  fi
  if ! ext adj-stop 60 systemctl stop "$MINT_ADJ_UNIT" >/dev/null 2>&1; then chk mint-grub-adjuster 1 "systemctl stop $MINT_ADJ_UNIT failed"; return 1; fi
  if [ "$st" != masked ]; then
    if ! ext adj-mask 60 systemctl mask "$MINT_ADJ_UNIT" >/dev/null 2>&1; then chk mint-grub-adjuster 1 "systemctl mask $MINT_ADJ_UNIT failed"; return 1; fi
    BP_MASKED=1
  fi
  st="$(ext is-enabled "$T_SHORT" systemctl is-enabled "$MINT_ADJ_UNIT" 2>/dev/null | head -n 1 || true)"
  act="$(unit_state "$MINT_ADJ_UNIT")"; act="${act%%$'\n'*}"
  if [ "$st" != masked ]; then chk mint-grub-adjuster 1 "$MINT_ADJ_UNIT is '${st:-unknown}' after the mask, not masked"; return 1; fi
  case "$act" in active | activating | deactivating) chk mint-grub-adjuster 1 "$MINT_ADJ_UNIT is still $act after the stop"; return 1 ;; esac
  chk mint-grub-adjuster 0 "$MINT_ADJ_UNIT stopped (its last grub.cfg rewrite ran now) and masked: it can no longer rewrite grub.cfg at shutdown"
}
bp_restore_file() { # <saved name> <dest>
  if [ -e "$BP_SAVED/$1" ]; then cp -p "$BP_SAVED/$1" "$2.m2u-tmp" && mv -f "$2.m2u-tmp" "$2"; else rm -f "$2"; fi
}
bp_rollback() {
  if [ "$BP_MASKED" -eq 1 ]; then # this run's mask: undo it (the unit is not restarted: a started adjuster would rewrite grub.cfg again)
    BP_MASKED=0
    if ext adj-unmask 60 systemctl unmask "$MINT_ADJ_UNIT" >/dev/null 2>&1; then log "bootprep: rollback unmasked $MINT_ADJ_UNIT"; else log "bootprep: ROLLBACK cannot unmask $MINT_ADJ_UNIT"; fi
  fi
  [ "$BP_MUT" -eq 1 ] || return 0
  BP_MUT=0
  log "bootprep: rolling back grub.cfg, 40_custom and the drop-in (the known-good copies stay: they are outside the grub glob)"
  cp -p "$BP_SAVED/grub.cfg" "$GRUB_CFG.m2u-tmp" && mv -f "$GRUB_CFG.m2u-tmp" "$GRUB_CFG" || log "bootprep: ROLLBACK of $GRUB_CFG FAILED, copy is in $BP_SAVED"
  if [ "$BP_HAD_CUSTOM" -eq 1 ]; then bp_restore_file 40_custom "$GRUB_CUSTOM" || log "bootprep: cannot restore $GRUB_CUSTOM"; else rm -f "$GRUB_CUSTOM"; fi
  if [ "$BP_HAD_DROPIN" -eq 1 ]; then bp_restore_file 60-m2u.cfg "$GRUB_DROPIN" || log "bootprep: cannot restore $GRUB_DROPIN"; else rm -f "$GRUB_DROPIN"; fi
  bp_restore_file "${F_BOOT_EXPECTED##*/}" "$F_BOOT_EXPECTED" || true
  bp_restore_file "${F_BOOT_ENV##*/}" "$F_BOOT_ENV" || true
  bp_restore_file "${F_KNOWN_GOOD##*/}" "$F_KNOWN_GOOD" || true
  rm -f "$GOOD_DIR"/*.new
  if [ "$BP_REFRESH" -eq 0 ]; then
    rm -f "$GOOD_DIR"/vmlinuz-* "$GOOD_DIR"/initrd.img-* "$F_KNOWN_GOOD"
    rmdir "$GOOD_DIR" 2>/dev/null || true
  elif grep -q "m2u-good/vmlinuz-$BP_RUN" "$GRUB_CUSTOM" 2>/dev/null; then
    # an unchanged-version refresh: the final-name copies may be the new ones, so the restored records must describe them
    bp_record_good "$BP_RUN" || log "bootprep: cannot re-record the copy hashes after the rollback"
    bp_write_expected >/dev/null 2>&1 || log "bootprep: cannot rewrite the expected set after the rollback"
  fi
}
bootprep_exit() {
  local rc=$?
  trap - EXIT
  if [ "$BP_DONE" -eq 0 ]; then log "bootprep: ended abnormally (rc=$rc): rolling back"; bp_rollback; fi
}

bp_watchdog() {
  if [ -e "$DEV_WATCHDOG" ]; then
    mkdir -p "$(dirname "$WATCHDOG_DROPIN")" || { chk watchdog 1 "cannot create $(dirname "$WATCHDOG_DROPIN")"; return 1; }
    printf '[Manager]\nRuntimeWatchdogSec=60s\nRebootWatchdogSec=10min\n' | atomic_write "$WATCHDOG_DROPIN" 0644 || { chk watchdog 1 "cannot write $WATCHDOG_DROPIN"; return 1; }
    chk watchdog 0 "$DEV_WATCHDOG exists: $WATCHDOG_DROPIN written (takes effect at the next boot)"
  else
    skip watchdog "no hardware watchdog ($DEV_WATCHDOG is absent): no watchdog drop-in written"
  fi
}

bootprep_run() {
  local block cur_block ents2 line f spec old plines
  export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none NEEDRESTART_SUSPEND=1
  RES=()
  if [ "$BP_REFRESH" -eq 0 ]; then
    if [ -r "$F_BOOTPREP" ] && grep -qx 'rc=0' "$F_BOOTPREP" && ! grep -qE '^FAIL( |$)' "$F_BOOTPREP"; then
      chk bootprep-done 1 "bootprep already ran (bootprep.result is green): use bootprep --refresh to re-point the known-good copies"; return 1
    fi
    rm -f "$F_BOOTPREP" # a red or stale result: until this run writes one, pre is back in the not-yet-run state
  fi
  rm -f "$GOOD_DIR"/*.new # a stale temp copy from an interrupted run
  bp_checks || true
  if [ "$BP_REFRESH" -eq 1 ]; then
    local sv normal
    normal="$(sed -n 's/^normal_entry=//p' "$F_BOOT_ENV" 2>/dev/null | head -n 1 || true)"
    sv="$(grub_saved_entry || true)"
    if [ -z "$normal" ]; then chk boot-env 1 "$F_BOOT_ENV has no normal_entry: run bootprep first"
    elif [ "$sv" != "$normal" ]; then chk saved-entry-normal 1 "saved_entry '${sv:-none}' is not the normal entry '$normal'"
    else chk saved-entry-normal 0 "saved_entry is the normal entry $normal"; fi
    [ -r "$F_KNOWN_GOOD" ] && [ -d "$GOOD_DIR" ] || chk known-good-record 1 "no known-good copies or hash record: run bootprep first"
    health || true
    if [ "$H_CLASS" = healthy ]; then chk health 0 "health is green"; else chk health 1 "health is $H_CLASS: $H_REASON"; fi
  fi
  if res_has_fail; then return 1; fi
  # 0. before anything is saved or regenerated: the rollback copy of grub.cfg is then the one the adjuster's last stop left
  bp_neutralize_mint_adjuster || return 1
  after mint-adjuster || return 1
  bp_save_for_rollback || { chk rollback-copies 1 "cannot save the rollback copies in $BP_SAVED"; return 1; }
  BP_MUT=1
  # 1. the known-good copies
  bp_copy_good "$BP_RUN" || return 1
  after known-good-copies || return 1
  # 2. the entry and the drop-in
  block="$(bp_entry_block "$BP_NORMAL" "$BP_RUN" "$BP_UUID")" || { chk known-good-entry 1 "cannot build the $KNOWN_GOOD_ENTRY entry: $BP_WHY"; return 1; }
  cur_block="$(bp_current_block)"
  if [ "$BP_REFRESH" -eq 1 ] && [ "$cur_block" = "${block%$'\n'}" ]; then
    chk known-good-entry 0 "the $KNOWN_GOOD_ENTRY entry already names these paths: unchanged"
  else
    mkdir -p "$(dirname "$GRUB_CUSTOM")" || return 1
    bp_custom_text "$block" | atomic_write "$GRUB_CUSTOM" 0755 || { chk known-good-entry 1 "cannot write $GRUB_CUSTOM"; return 1; }
    chk known-good-entry 0 "the $KNOWN_GOOD_ENTRY entry is in $GRUB_CUSTOM (linux and initrd under $GOOD_DIR, token m2u_entry=good, panic=30)"
  fi
  if [ "$BP_REFRESH" -eq 0 ]; then
    mkdir -p "$(dirname "$GRUB_DROPIN")" || return 1
    bp_dropin_text | atomic_write "$GRUB_DROPIN" 0644 || { chk grub-dropin 1 "cannot write $GRUB_DROPIN"; return 1; }
    chk grub-dropin 0 "$GRUB_DROPIN sets GRUB_DEFAULT=saved, panic=30 and GRUB_RECORDFAIL_TIMEOUT=5"
  fi
  after grub-config || return 1
  # 3. update-grub, grub-script-check
  if ! ext update-grub 300 update-grub >/dev/null 2>&1; then chk update-grub 1 "update-grub failed"; return 1; fi
  chk update-grub 0 "update-grub ran"
  after update-grub || return 1
  if ! ext grub-script-check 120 grub-script-check "$GRUB_CFG"; then chk grub-script-check 1 "grub-script-check $GRUB_CFG failed"; return 1; fi
  chk grub-script-check 0 "grub-script-check passed"
  # 4. the regenerated menu: exactly one entry uses the copies, the normal entry survives, the default follows saved_entry
  ents2="$(grub_entries)" || { chk grub-menu 1 "cannot read the regenerated $GRUB_CFG"; return 1; }
  line="$(awk -F'\t' -v kg="$KNOWN_GOOD_ENTRY" 'index($4, "/m2u-good/") > 0 { n++; if ($2 != kg) bad = 1 } END { print n + 0, bad + 0 }' <<<"$ents2")"
  if [ "$line" != "1 0" ]; then chk grub-menu 1 "the regenerated menu must hold exactly one entry on /m2u-good/ and it must be $KNOWN_GOOD_ENTRY (n bad: $line)"; return 1; fi
  if ! grub_resolve_spec "$BP_NORMAL" "$ents2" >/dev/null; then chk grub-menu 1 "the normal entry $BP_NORMAL is gone from the regenerated menu"; return 1; fi
  spec="$(grub_default_spec || true)"
  # shellcheck disable=SC2016 # the literal grub variable reference
  if [ "$spec" != '${saved_entry}' ]; then chk grub-menu 1 "the regenerated menu's default is '$spec', not \${saved_entry}"; return 1; fi
  # the failed-boot reboot is the point of the drop-in: the regenerated normal entry must still carry panic=30
  plines="$(grep -E "^[[:space:]]*linux[[:space:]]+[^[:space:]]*/vmlinuz-$BP_RUN([[:space:]]|\$)" "$GRUB_CFG" || true)"
  plines="$(grep -v '/m2u-good/' <<<"$plines" || true)"
  if ! grep -q 'panic=30' <<<"$plines"; then
    chk grub-panic 1 "the regenerated normal entry for $BP_RUN has no panic=30 on its linux line (another GRUB_CMDLINE_LINUX_DEFAULT override?)"; return 1
  fi
  chk grub-menu 0 "one $KNOWN_GOOD_ENTRY entry on /m2u-good/, normal entry $BP_NORMAL present, default follows saved_entry, panic=30 on the normal entry"
  # 5. saved_entry is the normal entry
  bp_set_default "$BP_NORMAL" || return 1
  after set-default || return 1
  # 6. the expected set and boot.env
  bp_write_expected || return 1
  printf 'normal_entry=%s\n' "$BP_NORMAL" | atomic_write "$F_BOOT_ENV" 0600 || { chk boot-env 1 "cannot write $F_BOOT_ENV"; return 1; }
  chk boot-env 0 "boot.env records normal_entry=$BP_NORMAL"
  after expected-written || return 1
  if [ "$BP_REFRESH" -eq 0 ]; then bp_watchdog || return 1; fi
  # 7. refresh: the previous version's copies go last (a rollback before this point still finds the old entry's files), only when the version changed
  if [ "$BP_REFRESH" -eq 1 ]; then
    BP_MUT=0 # the commit point: from here the new entry stays (a rollback would re-point it at the copies removed below)
    for f in "$GOOD_DIR"/vmlinuz-* "$GOOD_DIR"/initrd.img-*; do
      [ -e "$f" ] || continue
      case "${f##*/}" in "vmlinuz-$BP_RUN" | "initrd.img-$BP_RUN") ;; *) old="${f##*/}"; rm -f "$f" && log "bootprep: removed the previous version's copy $old" ;; esac
    done
    bp_record_good "$BP_RUN" || log "bootprep: cannot record the copy hashes after the removal"
    bp_write_expected || log "bootprep: cannot rewrite the expected set after the removal: rerun bootprep --refresh" # the removed copies must leave it too
  fi
  return 0
}

bp_write_result() { # <rc>
  {
    printf 'epoch=%s\nrc=%s\nstep=%s\n' "$(now)" "$1" "$BP_STEP"
    res_print
    printf 'END\n'
  } | atomic_write "$F_BOOTPREP" 0644
}

cmd_bootprep() {
  local rc=0
  case "${1:-}" in
    "") BP_REFRESH=0 ;;
    --refresh) BP_REFRESH=1; shift ;;
    *) err "usage: bootprep [--refresh]"; return 2 ;;
  esac
  [ "$#" -eq 0 ] || { err "usage: bootprep [--refresh]"; return 2; }
  host_preflight || return 2
  require_root bootprep || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  chmod 0700 "$STATE_DIR"
  take_busy_lock || return 1
  BP_MUT=0; BP_DONE=0; BP_MASKED=0
  if [ "$BP_REFRESH" -eq 1 ]; then BP_STEP="bootprep --refresh"; else BP_STEP="bootprep"; fi
  trap 'exit 1' INT TERM HUP
  trap '' PIPE
  trap bootprep_exit EXIT
  bootprep_run || rc=$?
  if [ "$rc" -ne 0 ]; then bp_rollback; fi
  BP_DONE=1
  trap - EXIT INT TERM HUP
  if [ "$rc" -eq 0 ] && res_has_fail; then rc=1; fi
  if [ "$rc" -eq 0 ]; then rm -rf "$BP_SAVED"; fi
  if [ "$rc" -ne 0 ] && ! res_has_fail; then chk bootprep-aborted 1 "$BP_STEP stopped (rc=$rc) without naming a cause: see the log"; fi
  # the result is written last and only for a green run: a red bootprep (rolled back) leaves no result, so pre stays "not yet run";
  # a refused or failed --refresh keeps the previous green result, which still describes the last real bootprep
  if [ "$rc" -eq 0 ]; then
    bp_write_result 0 || { err "cannot write $F_BOOTPREP"; rc=1; }
  fi
  step_summary "$BP_STEP" || rc=1
  return "$rc"
}

# ---- adopt-initramfs --------------------------------------------------------------------------------------------------------------
# <module> <lsinitramfs listing file> <running version>: 0 when the module is in the initramfs or built into the kernel
ad_has_module() {
  local modname="$1" listing="$2" kver="$3"
  grep -Eq "(^|/)${modname}\.ko" "$listing" 2>/dev/null && return 0
  grep -Eq "(^|/)${modname}\.ko" "$MODULES_DIR/$kver/modules.builtin" 2>/dev/null
}

ad_checks() { # the read-only preflight: nothing is changed until every line here is green
  local run normal sv want rec f h dsk
  run="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  [ -n "$run" ] || { chk running-kernel 1 "uname -r is empty"; return 1; }
  if known_good_boot; then chk known-good-boot 1 "this is a known-good boot: adopt-initramfs runs from the normal entry"
  else
    case "$?" in 2) chk known-good-boot 1 "cannot read $PROC_CMDLINE" ;; *) chk known-good-boot 0 "this is a normal boot" ;; esac
  fi
  EXPECT="b-post"
  EXPECT_IDX="$(phase_index b-post)"
  rchk_boot
  rchk_storage
  run_gate b-post || true
  normal="$(sed -n 's/^normal_entry=//p' "$F_BOOT_ENV" 2>/dev/null | head -n 1 || true)"
  sv="$(grub_saved_entry || true)"
  if [ -z "$normal" ]; then chk boot-env 1 "$F_BOOT_ENV has no normal_entry: run bootprep first"
  elif [ "$sv" = "$normal" ] || { [ "$sv" = "$KNOWN_GOOD_ENTRY" ] && [ -e "$F_BOOT_STAGE_B" ]; }; then chk saved-entry-normal 0 "saved_entry '$sv' is the normal entry (or the stage C rerun state)"
  else chk saved-entry-normal 1 "saved_entry '${sv:-none}' is not the normal entry '$normal'"; fi
  AD_NORMAL="$normal"
  # the known-good copies exist and match the hashes recorded by bootprep
  if [ ! -r "$F_KNOWN_GOOD" ]; then chk known-good-copies 1 "$F_KNOWN_GOOD is missing: run bootprep first"
  else
    local badcopies=""
    for f in "vmlinuz-$run" "initrd.img-$run"; do
      rec="$(awk -v n="$f" '$2 == n { print $1; exit }' "$F_KNOWN_GOOD")"
      h="$(sha_of "$GOOD_DIR/$f" || true)"
      if [ -z "$rec" ] || [ -z "$h" ] || [ "$rec" != "$h" ]; then badcopies="$badcopies $f"; fi
    done
    if [ -z "$badcopies" ]; then chk known-good-copies 0 "the known-good copies of vmlinuz-$run and initrd.img-$run match their recorded hashes"
    else chk known-good-copies 1 "known-good copy missing or changed:$badcopies"; fi
  fi
  # the known-good entry exists in the live menu and names exactly the copies: saved_entry is pointed at it before anything else changes
  local kents kl
  if kents="$(grub_entries)" && kl="$(grub_resolve_spec "$KNOWN_GOOD_ENTRY" "$kents")" \
    && [[ "$(ent_f "$kl" 4)" == */m2u-good/vmlinuz-$run ]] && [[ "$(ent_f "$kl" 5)" == */m2u-good/initrd.img-$run ]]; then
    chk known-good-entry 0 "the live menu has $KNOWN_GOOD_ENTRY on the m2u-good copies of $run"
  else chk known-good-entry 1 "the live $GRUB_CFG has no $KNOWN_GOOD_ENTRY entry on m2u-good/vmlinuz-$run and initrd.img-$run: run bootprep --refresh"; fi
  # the multipath blacklist for the root disk exists on the root filesystem
  dsk="$(root_disk_name || true)"
  if [ -z "$dsk" ]; then chk multipath-blacklist 1 "cannot name the root disk"
  elif grep -q 'blacklist[[:space:]]*{' "$F_MULTIPATH" 2>/dev/null && grep -Fq "devnode \"^$dsk\$\"" "$F_MULTIPATH" 2>/dev/null; then chk multipath-blacklist 0 "$F_MULTIPATH blacklists the root disk $dsk"
  else chk multipath-blacklist 1 "$F_MULTIPATH has no blacklist { devnode \"^$dsk\$\" } for the root disk"; fi
}

ad_purge() { # the grub theme packages (none on the real host: the list is empty)
  local sim="$STATE_DIR/sim-grubpurge.txt" names=() n
  [ "${#M2U_GRUB_PURGE[@]}" -gt 0 ] || { skip grub-purge "no grub theme package to purge"; return 0; }
  local inst; inst="$(installed_names || true)"
  for n in "${M2U_GRUB_PURGE[@]}"; do if grep -qx "$n" <<<"$inst"; then names+=("$n"); fi; done
  [ "${#names[@]}" -gt 0 ] || { skip grub-purge "none of ${M2U_GRUB_PURGE[*]} is installed"; return 0; }
  run_sim "$sim" purge "${names[@]}" || return 1
  sim_guard grubpurge "$sim" || return 1
  if ! ext apt-purge 900 apt-get -y purge "${names[@]}" >/dev/null 2>&1; then chk grub-purge 1 "apt-get purge ${names[*]} failed"; return 1; fi
  chk grub-purge 0 "purged ${names[*]}"
}

adopt_run() {
  local run list drv fstype normal ents2 nn mp
  export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none NEEDRESTART_SUSPEND=1
  AD_NORMAL=""
  ad_checks || true
  if res_has_fail; then return 1; fi
  run="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  normal="$AD_NORMAL"
  # 1. the first action: saved_entry -> the known-good entry, so a failed boot after this falls back to the proven kernel
  bp_set_default "$KNOWN_GOOD_ENTRY" || return 1
  after adopt-set-default || return 1
  # 2. the stage B /boot set is kept once, then stage c starts
  if [ ! -e "$F_BOOT_STAGE_B" ]; then
    cp -p "$F_BOOT_EXPECTED" "$F_BOOT_STAGE_B.tmp" && mv -f "$F_BOOT_STAGE_B.tmp" "$F_BOOT_STAGE_B" || { chk stage-b-set 1 "cannot copy $F_BOOT_EXPECTED to $F_BOOT_STAGE_B"; return 1; }
  fi
  chk stage-b-set 0 "$(basename "$F_BOOT_STAGE_B") holds the proven stage B /boot set"
  if [ "$(reboots_stage || true)" != c ]; then enter_stage c || { chk stage-c 1 "cannot enter stage c"; return 1; }; fi
  chk stage-c 0 "stage c entered (guard-reboots c=$(reboots_count c || echo ?))"
  after adopt-stage || return 1
  # 3. purge, then regenerate the initramfs
  ad_purge || return 1
  log "adopt-initramfs: update_initramfs was '$(sed -n 's/^update_initramfs=//p' "$F_UPD_CONF" 2>/dev/null | head -n 1)' in $F_UPD_CONF, setting it to yes (not rolled back by a later failure)"
  if grep -q '^update_initramfs=' "$F_UPD_CONF" 2>/dev/null; then conf_set "$F_UPD_CONF" update_initramfs yes || { chk update-initramfs-conf 1 "cannot set update_initramfs=yes"; return 1; }; fi
  if ! ext update-initramfs 900 update-initramfs -u -k "$run" >/dev/null 2>&1; then chk update-initramfs 1 "update-initramfs -u -k $run failed"; return 1; fi
  chk update-initramfs 0 "update-initramfs -u -k $run ran"
  after adopt-initramfs || return 1
  # 4. the regenerated initramfs holds the root driver and cdc_ncm (a multipath blacklist only when multipath is in it)
  list="$STATE_DIR/lsinitramfs.txt"
  if ! ext lsinitramfs 120 lsinitramfs "$BOOT/initrd.img-$run" >"$list" 2>&1; then chk lsinitramfs 1 "lsinitramfs initrd.img-$run failed"; return 1; fi
  fstype="$(ext findmnt-fstype "$T_SHORT" findmnt -no FSTYPE / 2>/dev/null | head -n 1 || true)"
  drv="${fstype:-ext4}"
  if ad_has_module "$drv" "$list" "$run"; then chk initramfs-root-driver 0 "the root filesystem driver $drv is in the initramfs or built in"; else chk initramfs-root-driver 1 "the root filesystem driver $drv is not in the initramfs"; fi
  if ad_has_module cdc_ncm "$list" "$run"; then chk initramfs-cdc-ncm 0 "cdc_ncm is in the initramfs or built in"; else chk initramfs-cdc-ncm 1 "cdc_ncm is not in the initramfs"; fi
  # multipath is "in the initramfs" when a hook, script or binary is listed (a bare dm-multipath.ko module is not a hook).
  # kpartx is deliberately not matched: the kpartx-boot hook ships usr/sbin/kpartx in every initramfs of this image (Step 10 finding 38).
  mp=0; grep -Eq '(^|/)(multipath|multipathd)$|(hooks|scripts/[a-z-]+)/multipath' "$list" && mp=1
  if [ "$mp" -eq 1 ]; then
    if grep -q 'etc/multipath.conf' "$list"; then chk initramfs-multipath 0 "multipath is in the initramfs together with multipath.conf (the blacklist)"
    else chk initramfs-multipath 1 "multipath is in the initramfs but the blacklist (etc/multipath.conf) is not"; fi
  else
    if [ -e "$F_MULTIPATH" ] && [ -z "$(ext multipath-ll "$T_SHORT" multipath -ll 2>/dev/null || true)" ]; then chk initramfs-multipath 0 "multipath is not in the initramfs, the blacklist is on the root fs and multipath -ll is empty"
    else chk initramfs-multipath 1 "multipath is not in the initramfs and the blacklist or an empty multipath -ll cannot be shown"; fi
  fi
  res_has_fail && return 1
  # 5. grub.cfg, the saved_entry again, and the one-shot boot
  if ! ext update-grub 300 update-grub >/dev/null 2>&1; then chk update-grub 1 "update-grub failed"; return 1; fi
  if ! ext grub-script-check 120 grub-script-check "$GRUB_CFG"; then chk grub-script-check 1 "grub-script-check failed"; return 1; fi
  chk grub-config 0 "update-grub and grub-script-check passed"
  after adopt-update-grub || return 1
  bp_set_default "$KNOWN_GOOD_ENTRY" || return 1
  ents2="$(grub_entries)" || { chk grub-menu 1 "cannot read the regenerated $GRUB_CFG"; return 1; }
  nn="$(entry_for_version "$run" "$ents2")"
  if [ -z "$nn" ] || [ "$nn" != "$normal" ]; then chk normal-entry 1 "the regenerated normal entry is '${nn:-none}', boot.env says '$normal'"; return 1; fi
  if ! grub_resolve_spec "$KNOWN_GOOD_ENTRY" "$ents2" >/dev/null; then chk grub-menu 1 "$KNOWN_GOOD_ENTRY is gone from the regenerated menu"; return 1; fi
  chk normal-entry 0 "the regenerated normal entry is $nn, as boot.env records"
  res_has_fail && return 1
  # grub-reboot is called only when every check above passed
  if ! ext grub-reboot "$T_SHORT" grub-reboot "$nn"; then chk grub-reboot 1 "grub-reboot $nn failed"; return 1; fi
  chk grub-reboot 0 "grub-reboot $nn: the next boot tries the regenerated normal entry once"
  return 0
}

cmd_adopt_initramfs() {
  local rc=0
  if [ "$#" -eq 1 ] && [ "$1" = --rehearsal ]; then STEP_REHEARSAL=1; elif [ "$#" -ne 0 ]; then err "usage: adopt-initramfs [--rehearsal]"; return 2; fi
  host_preflight || return 2
  require_root adopt-initramfs || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" || return 1
  chmod 0700 "$STATE_DIR"
  take_busy_lock || return 1
  RES=()
  mask_packagekit adopt-initramfs # packagekit stays installed (finding 29): keep apt's hooks from leaving a packagekitd that reds the dpkg-lock check
  adopt_run || rc=$?
  if [ "$rc" -eq 0 ] && res_has_fail; then rc=1; fi
  if [ "$rc" -ne 0 ] && ! res_has_fail; then chk adopt-aborted 1 "adopt-initramfs stopped (rc=$rc) without naming a cause: see the log"; fi
  {
    printf 'epoch=%s\nrc=%s\nstep=adopt-initramfs\n' "$(now)" "$rc"
    if [ "$STEP_REHEARSAL" -eq 1 ]; then printf 'rehearsal=yes\n'; fi
    res_print
    printf 'END\n'
  } | atomic_write "$F_ADOPT_RESULT" 0644 || { err "cannot write $F_ADOPT_RESULT"; rc=1; }
  step_summary "adopt-initramfs$([ "$STEP_REHEARSAL" -eq 1 ] && echo ' (rehearsal)')" || rc=1
  return "$rc"
}

# ---- confirm-boot ---------------------------------------------------------------------------------------------------------------------
confirm_run() {
  local run ents line nn
  if known_good_boot; then chk known-good-boot 1 "this is a known-good boot: confirm-boot only runs after a normal boot"
  else
    case "$?" in 2) chk known-good-boot 1 "cannot read $PROC_CMDLINE" ;; *) chk known-good-boot 0 "this is a normal boot" ;; esac
  fi
  health || true
  if [ "$H_CLASS" = healthy ]; then chk health 0 "health is green"; else chk health 1 "health is $H_CLASS: $H_REASON"; fi
  run="$(ext uname "$T_SHORT" uname -r 2>/dev/null || true)"
  [ -n "$run" ] || chk running-kernel 1 "uname -r is empty"
  if res_has_fail; then return 1; fi
  ents="$(grub_entries)" || { chk grub-cfg 1 "cannot read $GRUB_CFG"; return 1; }
  nn="$(entry_for_version "$run" "$ents")"
  if [ -z "$nn" ]; then chk normal-entry 1 "no normal menu entry boots the running kernel $run"; return 1; fi
  chk normal-entry 0 "the running kernel $run is menu entry $nn"
  bp_set_default "$nn" || return 1
  after confirm-set-default || return 1
  local cur rc=0
  cur="$(bp_expected_text)" || rc=$?
  if [ "$rc" -ne 0 ]; then chk expected-set 1 "cannot build the /boot hash set (rc=$rc)"; return 1; fi
  # boot.env first: if the second write fails, boot.env already names the entry saved_entry points at, the old expected set and
  # stage-b are still in place, and a rerun of confirm-boot completes the pair (the reverse order left a new set beside an old env)
  printf 'normal_entry=%s\n' "$nn" | atomic_write "$F_BOOT_ENV" 0600 || { chk boot-env 1 "cannot write $F_BOOT_ENV"; return 1; }
  printf '%s\n' "$cur" | atomic_write "$F_BOOT_EXPECTED" 0600 || { chk expected-set 1 "cannot write $F_BOOT_EXPECTED (boot.env is already updated: rerun confirm-boot)"; return 1; }
  rm -f "$F_BOOT_STAGE_B"
  chk confirmed 0 "boot.env and boot-expected.sha256 now describe the adopted boot; boot-expected.stage-b removed"
}

cmd_confirm_boot() {
  local rc=0
  [ "$#" -eq 0 ] || { err "usage: confirm-boot"; return 2; }
  host_preflight || return 2
  require_root confirm-boot || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" "$RUN_DIR" || return 1
  chmod 0700 "$STATE_DIR"
  take_busy_lock || return 1
  RES=()
  confirm_run || rc=$?
  if [ "$rc" -eq 0 ] && res_has_fail; then rc=1; fi
  if [ "$rc" -ne 0 ] && ! res_has_fail; then chk confirm-aborted 1 "confirm-boot stopped (rc=$rc) without naming a cause: see the log"; fi
  step_summary confirm-boot || rc=1
  return "$rc"
}

# ---- retry-normal (Step 10 finding 42) ------------------------------------------------------------------------------------------------
# After a failed stage C boot the machine sits on m2u-known-good and saved_entry stays known-good, so every later boot lands there too and
# adopt-initramfs refuses from a known-good boot. retry-normal is the one sanctioned way back: grub-reboot to the normal entry for ONE boot.
# It never changes saved_entry (a failed retry falls back to known-good again) and never reboots by itself.
F_RETRY_RESULT="$LOG_DIR/retry-normal.result"
retry_run() {
  local kg=0 stage normal sv ents genv next
  known_good_boot || kg=$?
  case "$kg" in
    0) chk known-good-boot 0 "this is a known-good boot" ;;
    2) chk known-good-boot 1 "cannot read $PROC_CMDLINE" ;;
    *) chk known-good-boot 1 "this is not a known-good boot: retry-normal only runs on a fallback boot (m2u_entry=good)" ;;
  esac
  stage="$(reboots_stage || true)"
  if [ "$stage" = c ]; then chk stage-c 0 "stage c is armed"
  else chk stage-c 1 "the guard stage is '${stage:-none}', not c: retry-normal is only for a failed stage C boot"; fi
  normal="$(awk -F= '$1 == "normal_entry" { print $2; exit }' "$F_BOOT_ENV" 2>/dev/null || true)"
  if [ -z "$normal" ]; then chk boot-env 1 "$F_BOOT_ENV has no normal_entry"; fi
  sv="$(grub_saved_entry || true)"
  if [ "$sv" = "$KNOWN_GOOD_ENTRY" ]; then chk saved-entry-known-good 0 "saved_entry is $KNOWN_GOOD_ENTRY (it stays so)"
  else chk saved-entry-known-good 1 "saved_entry is '${sv:-none}', not $KNOWN_GOOD_ENTRY: nothing to retry"; fi
  if res_has_fail; then return 1; fi
  ents="$(grub_entries)" || { chk grub-cfg 1 "cannot read $GRUB_CFG"; return 1; }
  if ! grub_resolve_spec "$normal" "$ents" >/dev/null; then chk normal-entry 1 "the normal entry $normal is not in the live menu"; return 1; fi
  chk normal-entry 0 "the normal entry $normal is in the live menu"
  if ! ext grub-reboot "$T_SHORT" grub-reboot "$normal"; then chk grub-reboot 1 "grub-reboot $normal failed"; return 1; fi
  genv="$(ext grub-editenv "$T_SHORT" grub-editenv list 2>/dev/null)" || genv=""
  next="$(awk '/^next_entry=/ { sub(/^next_entry=/, ""); print; exit }' <<<"$genv")"
  sv="$(awk '/^saved_entry=/ { sub(/^saved_entry=/, ""); print; exit }' <<<"$genv")"
  if [ "$next" != "$normal" ] || [ "$sv" != "$KNOWN_GOOD_ENTRY" ]; then
    # leave nothing armed behind a red result
    ext grub-editenv "$T_SHORT" grub-editenv - unset next_entry >/dev/null 2>&1 || log "retry-normal: grub-editenv unset next_entry failed"
    chk grub-reboot 1 "after grub-reboot next_entry reads '${next:-none}' (want $normal) and saved_entry '${sv:-none}' (want $KNOWN_GOOD_ENTRY); next_entry unset"
    return 1
  fi
  chk grub-reboot 0 "grub-reboot $normal: the next boot tries the normal entry once; saved_entry is still $KNOWN_GOOD_ENTRY. Reboot when ready."
}

cmd_retry_normal() {
  local rc=0
  if [ "$#" -eq 1 ] && [ "$1" = --rehearsal ]; then STEP_REHEARSAL=1; elif [ "$#" -ne 0 ]; then err "usage: retry-normal [--rehearsal]"; return 2; fi
  host_preflight || return 2
  require_root retry-normal || return 2
  umask 077
  mkdir -p "$STATE_DIR" "$LOG_DIR" "$RUN_DIR" || return 1
  chmod 0700 "$STATE_DIR"
  rm -f "$F_RETRY_RESULT"  # an early refusal must not leave an older green result behind
  take_busy_lock || return 1
  RES=()
  retry_run || rc=$?
  if [ "$rc" -eq 0 ] && res_has_fail; then rc=1; fi
  if [ "$rc" -ne 0 ] && ! res_has_fail; then chk retry-aborted 1 "retry-normal stopped (rc=$rc) without naming a cause: see the log"; fi
  {
    printf 'epoch=%s\nrc=%s\nstep=retry-normal\n' "$(now)" "$rc"
    if [ "$STEP_REHEARSAL" -eq 1 ]; then printf 'rehearsal=yes\n'; fi
    res_print
    printf 'END\n'
  } | atomic_write "$F_RETRY_RESULT" 0644 || { err "cannot write $F_RETRY_RESULT"; rc=1; }
  step_summary "retry-normal$([ "$STEP_REHEARSAL" -eq 1 ] && echo ' (rehearsal)')" || rc=1
  return "$rc"
}

usage() { sed -n '2,/^# Exit:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

main() {
  local cmd="${1:-}" rc=0
  case "$cmd" in
    "" | -h | --help | help) usage; [ -n "$cmd" ] && exit 0; exit 2 ;;
  esac
  shift
  case "$cmd" in
    blocks | table-args | _lists)
      cmd="${cmd#_}"
      "cmd_${cmd//-/_}" "$@" || rc=$?
      exit "$rc" ;;
    pull-image | verify-image)
      phase_start "$cmd"
      "cmd_${cmd//-/_}" "$@" || rc=$?
      phase_end "$rc"
      exit "$rc" ;;
    gate | status | gate-root | backup | image | _image-unit | prepare | run | _run-unit | restore-sources | finish)
      phase_start "$cmd"
      cmd="${cmd#_}"
      "cmd_${cmd//-/_}" "$@" || rc=$?
      phase_end "$rc"
      exit "$rc" ;;
    bootprep | guard | watch | adopt-initramfs | confirm-boot | retry-normal | guard-tick)
      phase_start "$cmd"
      "cmd_${cmd//-/_}" "$@" || rc=$?
      phase_end "$rc"
      exit "$rc" ;;
    watch-tick)
      cmd_watch_tick "$@" || rc=$?
      exit "$rc" ;;
    *)
      err "unknown subcommand: $cmd"; usage >&2; exit 2 ;;
  esac
}

# Last line on purpose: under `bash -s` the whole script is parsed before any command can read stdin.
main "$@"
