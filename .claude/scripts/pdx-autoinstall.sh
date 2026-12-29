#!/usr/bin/env bash
# pdx-autoinstall.sh — build the install stick for pdx-beelink (seed, iso, write-cmd)
#
# Usage:
#   .claude/scripts/pdx-autoinstall.sh seed [--out DIR] --password-hash-file F --ssh-pubkey-file F
#   .claude/scripts/pdx-autoinstall.sh iso [--out DIR] [--seed-dir DIR] [--stock-iso F]
#   .claude/scripts/pdx-autoinstall.sh write-cmd --dev /dev/sdX [--iso F] < confirmation ("sdX MODEL")
#   .claude/scripts/pdx-autoinstall.sh --help
#   iso   download (resumable, 30 min cap) and sha256-verify the pinned Ubuntu live-server ISO into DIR/iso/, then remaster it
#         with DIR/autoinstall.yaml (or --seed-dir) at /autoinstall.yaml plus the firstboot files under /pdx/ into DIR/pdx-beelink.iso.
#         --stock-iso reuses an already downloaded stock ISO (linked or copied into DIR/iso/, sha256 rechecked). No boot config
#         file is touched, so the kernel command line never gains `autoinstall` (the typed `yes` stays). Needs xorriso.
#         The pinned ISO_SHA256 was read from the release's SHA256SUMS, whose SHA256SUMS.gpg verified against the Ubuntu CD Image
#         Automatic Signing Key (2012), fingerprint 843938DF228D22F7B3742BC0D94AA3F0EFE21092, on 2026-12-28.
#   write-cmd  validate that --dev is an unmounted, removable USB whole disk of 4 to 256 GB (and at least the ISO size), read the
#         typed "sdX MODEL" confirmation from stdin, then print the sudo dd and sudo cmp lines. It never writes a block device.
#   seed  render misc/autoinstall/pdx-beelink.autoinstall.yaml.tmpl into DIR/autoinstall.yaml (mode 0600, DIR 0700).
#         DIR defaults to ~/backups/pdx-beelink/stick/ and is refused (rc 2) when it is inside any git work tree.
#         The password hash file must be mode 0600 or tighter and shaped like a $6$ or $y$ crypt hash; the pubkey file must be
#         exactly one ssh-ed25519 or ssh-rsa line. The hash is read by python from its file: it never reaches argv, stdout or a log.
#         The rendered file is checked as YAML (PyYAML safe_load; a missing PyYAML is a refusal) before anything is written.
# Exit: 0 ok | 1 render/download/checksum/remaster failed or xorriso missing | 2 usage or refusal (nothing written)

set -euo pipefail
export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TEMPLATE="$REPO_ROOT/misc/autoinstall/pdx-beelink.autoinstall.yaml.tmpl"
FIRSTBOOT_DIR="$REPO_ROOT/misc/autoinstall"

# One exact Ubuntu 24.04 live-server release (see the header for how the sha256 was verified).
ISO_NAME="ubuntu-24.04.5-live-server-amd64.iso"
ISO_SHA256="97f3d7ffb032c3eb3b23d2c8be9cc76e60c2c1f2c0146ba5ba9fe01cafae0fd8"
ISO_URL="https://releases.ubuntu.com/24.04/$ISO_NAME"
OUT_ISO_NAME="pdx-beelink.iso"

usage() { sed -n '2,/^[^#]/{/^#/s/^# \{0,1\}//p}' "${BASH_SOURCE[0]}"; }
die2() { printf 'pdx-autoinstall: %s\n' "$*" >&2; exit 2; }

nearest_existing() {
  local p="$1"
  while [ ! -e "$p" ] && [ "$p" != "/" ]; do p="$(dirname "$p")"; done
  printf '%s' "$p"
}

check_out_dir() {
  local out="$1" anc
  case "$out" in /*) ;; *) out="$PWD/$out" ;; esac
  anc="$(nearest_existing "$out")"
  [ -d "$anc" ] || anc="$(dirname "$anc")"
  if git -C "$anc" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    die2 "refusing --out $out: it is inside a git work tree (the rendered seed holds a password hash)"
  fi
}

check_hash_file() {
  local f="$1" mode
  [ -f "$f" ] || die2 "password hash file not found: $f"
  mode="$(stat -c '%a' "$f")"
  if [ $((8#$mode & 8#177)) -ne 0 ]; then
    die2 "password hash file $f is mode $mode; chmod 600 it (nothing written)"
  fi
  if ! python3 -I -c 'import re, sys
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
ok = len(lines) == 1 and re.fullmatch(r"\$(6|y)\$[A-Za-z0-9./$,=_-]+", lines[0])
sys.exit(0 if ok else 1)' "$f"; then
    die2 "password hash file $f is not one line shaped like a \$6\$ or \$y\$ crypt hash (nothing written)"
  fi
}

check_pubkey_file() {
  local f="$1"
  [ -f "$f" ] || die2 "ssh public key file not found: $f"
  if ! python3 -I -c 'import re, sys
lines = [l for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if l.strip()]
ok = len(lines) == 1 and re.fullmatch(r"(ssh-ed25519|ssh-rsa) [A-Za-z0-9+/=]+( [^\x27\x22\\]*)?", lines[0])
sys.exit(0 if ok else 1)' "$f"; then
    die2 "ssh public key file $f is not exactly one ssh-ed25519 or ssh-rsa line (nothing written)"
  fi
}

# render: validate YAML in memory, then create the 0700 dir and the 0600 file. Reads the secret only from its file.
render() {
  local out="$1" hashf="$2" keyf="$3"
  python3 -I -c 'import os, re, sys
try:
    import yaml
except ImportError:
    sys.stderr.write("pdx-autoinstall: PyYAML is missing; install python3-yaml (nothing written)\n")
    sys.exit(2)
tmpl, hashf, keyf, out = sys.argv[1:5]
text = open(tmpl, encoding="utf-8").read()
pw = open(hashf, encoding="utf-8").read().strip()
key = " ".join(l for l in open(keyf, encoding="utf-8").read().splitlines() if l.strip()).strip()
text = text.replace("@PASSWORD_HASH@", pw).replace("@SSH_PUBKEY@", key)
if re.search(r"@[A-Z_]+@", text):
    sys.stderr.write("pdx-autoinstall: an @PLACEHOLDER@ is left in the rendered seed (nothing written)\n")
    sys.exit(1)
try:
    doc = yaml.safe_load(text)
except yaml.YAMLError:
    sys.stderr.write("pdx-autoinstall: the rendered seed is not valid YAML (nothing written)\n")
    sys.exit(1)
if not isinstance(doc, dict) or doc.get("version") != 1:
    sys.stderr.write("pdx-autoinstall: the rendered seed has no top-level version: 1 (nothing written)\n")
    sys.exit(1)
os.makedirs(out, mode=0o700, exist_ok=True)
path = os.path.join(out, "autoinstall.yaml")
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(text)
sys.stdout.write("pdx-autoinstall: wrote " + path + " (0600)\n")' "$TEMPLATE" "$hashf" "$keyf" "$out"
}

cmd_seed() {
  local out="${HOME}/backups/pdx-beelink/stick" hashf="" keyf=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --out) [ $# -ge 2 ] || die2 "--out needs a directory"; out="$2"; shift 2 ;;
      --password-hash-file) [ $# -ge 2 ] || die2 "--password-hash-file needs a path"; hashf="$2"; shift 2 ;;
      --ssh-pubkey-file) [ $# -ge 2 ] || die2 "--ssh-pubkey-file needs a path"; keyf="$2"; shift 2 ;;
      *) die2 "seed: unknown argument $1" ;;
    esac
  done
  [ -n "$hashf" ] || die2 "seed: --password-hash-file is required"
  [ -n "$keyf" ] || die2 "seed: --ssh-pubkey-file is required"
  [ -f "$TEMPLATE" ] || die2 "template missing: $TEMPLATE"
  check_out_dir "$out"
  check_hash_file "$hashf"
  check_pubkey_file "$keyf"
  render "$out" "$hashf" "$keyf"
}

log() { printf 'pdx-autoinstall: %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

file_sha256() { sha256sum -- "$1" | awk '{print $1}'; }

# fetch_stock_iso DIR STOCK_ISO: leave a sha256-verified stock ISO at DIR/iso/ISO_NAME. A mismatch is rc 1 and nothing is remastered.
fetch_stock_iso() {
  local out="$1" stock="$2" dest sum curl_rc
  dest="$out/iso/$ISO_NAME"
  mkdir -p "$out/iso"
  if [ -n "$stock" ]; then
    [ -f "$stock" ] || die2 "iso: --stock-iso not found: $stock"
    if [ ! -e "$dest" ]; then
      ln -s "$(readlink -f "$stock")" "$dest" 2>/dev/null || cp -- "$stock" "$dest"
    fi
  elif [ ! -f "$dest" ] || [ "$(file_sha256 "$dest")" != "$ISO_SHA256" ]; then
    log "downloading $ISO_URL (resumes a partial file; 1800 s cap)"
    curl_rc=0
    timeout 1800 curl --fail --silent --show-error --proto '=https' --location -C - -o "$dest" "$ISO_URL" || curl_rc=$?
    if [ "$curl_rc" -ne 0 ]; then
      log "download failed or timed out (rc $curl_rc); rerun to resume"
      exit 1
    fi
  fi
  sum="$(file_sha256 "$dest")"
  if [ "$sum" != "$ISO_SHA256" ]; then
    log "REFUSED: sha256 of $dest is $sum, expected $ISO_SHA256; nothing was remastered"
    [ -n "$stock" ] || rm -f -- "$dest"
    exit 1
  fi
  log "stock ISO sha256 verified: $sum"
}

cmd_iso() {
  local out="${HOME}/backups/pdx-beelink/stick" seed_dir="" stock="" f rc start
  while [ $# -gt 0 ]; do
    case "$1" in
      --out) [ $# -ge 2 ] || die2 "--out needs a directory"; out="$2"; shift 2 ;;
      --seed-dir) [ $# -ge 2 ] || die2 "--seed-dir needs a directory"; seed_dir="$2"; shift 2 ;;
      --stock-iso) [ $# -ge 2 ] || die2 "--stock-iso needs a path"; stock="$2"; shift 2 ;;
      *) die2 "iso: unknown argument $1" ;;
    esac
  done
  [ -n "$seed_dir" ] || seed_dir="$out"
  [ -f "$seed_dir/autoinstall.yaml" ] || die2 "iso: $seed_dir/autoinstall.yaml is missing; run seed first (nothing remastered)"
  for f in pdx-firstboot.sh pdx-firstboot.service; do
    [ -f "$FIRSTBOOT_DIR/$f" ] || die2 "iso: firstboot file missing: $FIRSTBOOT_DIR/$f"
  done
  [ -f "$SCRIPT_DIR/server-tailscale-isolated.sh" ] || die2 "iso: $SCRIPT_DIR/server-tailscale-isolated.sh is missing"
  check_out_dir "$out"
  if ! command -v xorriso >/dev/null 2>&1; then
    log "xorriso is missing. Run this yourself (the stronghold box has no passwordless sudo): sudo apt-get install xorriso"
    exit 1
  fi
  fetch_stock_iso "$out" "$stock"
  rm -f -- "$out/$OUT_ISO_NAME"
  start="$(date +%s)"
  log "remastering into $out/$OUT_ISO_NAME"
  set +e
  xorriso -indev "$out/iso/$ISO_NAME" -outdev "$out/$OUT_ISO_NAME" \
    -map "$seed_dir/autoinstall.yaml" /autoinstall.yaml \
    -map "$SCRIPT_DIR/server-tailscale-isolated.sh" /pdx/server-tailscale-isolated.sh \
    -map "$FIRSTBOOT_DIR/pdx-firstboot.sh" /pdx/pdx-firstboot.sh \
    -map "$FIRSTBOOT_DIR/pdx-firstboot.service" /pdx/pdx-firstboot.service \
    -boot_image any replay
  rc=$?
  set -e
  log "xorriso rc $rc after $(($(date +%s) - start)) s"
  [ "$rc" -eq 0 ] || exit 1
  chmod 0600 "$out/$OUT_ISO_NAME"
  log "output ISO $out/$OUT_ISO_NAME sha256 $(file_sha256 "$out/$OUT_ISO_NAME")"
}

# write-cmd: validate only; every refusal is rc 2 and prints no dd line.
holds_system_mount() {
  local name="$1" m src pk
  for m in / /boot /boot/efi; do
    src="$(findmnt -no SOURCE "$m" 2>/dev/null || true)"
    [ -n "$src" ] || continue
    pk="$(lsblk -no PKNAME "$src" 2>/dev/null | head -n1 | tr -d '[:space:]')"
    if [ "$pk" = "$name" ] || [ "$(basename "$src")" = "$name" ]; then
      return 0
    fi
  done
  return 1
}

cmd_write_cmd() {
  local dev="" iso="${HOME}/backups/pdx-beelink/stick/$OUT_ISO_NAME" name type rm tran size model mounts iso_bytes typed
  while [ $# -gt 0 ]; do
    case "$1" in
      --dev) [ $# -ge 2 ] || die2 "--dev needs a device"; dev="$2"; shift 2 ;;
      --iso) [ $# -ge 2 ] || die2 "--iso needs a path"; iso="$2"; shift 2 ;;
      *) die2 "write-cmd: unknown argument $1" ;;
    esac
  done
  [ -n "$dev" ] || die2 "write-cmd: --dev /dev/sdX is required"
  [[ "$dev" =~ ^/dev/sd[a-z]+$ ]] || die2 "write-cmd: refusing --dev $dev: it must match /dev/sd[a-z]+ (a whole disk, not a partition)"
  [ -f "$iso" ] || die2 "write-cmd: ISO not found: $iso (run iso first)"
  iso_bytes="$(stat -c %s "$iso")"
  name="${dev#/dev/}"
  type="$(lsblk -dno TYPE "$dev" 2>/dev/null | tr -d '[:space:]')" || type=""
  [ "$type" = disk ] || die2 "write-cmd: refusing $dev: it is not a whole disk (TYPE '${type:-unknown}')"
  rm="$(lsblk -dno RM "$dev" 2>/dev/null | tr -d '[:space:]')" || rm=""
  [ "$rm" = 1 ] || die2 "write-cmd: refusing $dev: it is not removable (RM '${rm:-unknown}')"
  tran="$(lsblk -dno TRAN "$dev" 2>/dev/null | tr -d '[:space:]')" || tran=""
  [ "$tran" = usb ] || die2 "write-cmd: refusing $dev: its transport is '${tran:-unknown}', not usb"
  mounts="$(lsblk -no MOUNTPOINTS "$dev" 2>/dev/null | sed '/^[[:space:]]*$/d')" || mounts=""
  [ -z "$mounts" ] || die2 "write-cmd: refusing $dev: something on it is mounted ($(printf '%s' "$mounts" | tr '\n' ' '))"
  if holds_system_mount "$name"; then
    die2 "write-cmd: refusing $dev: it holds /, /boot or /boot/efi"
  fi
  size="$(lsblk -dnbo SIZE "$dev" 2>/dev/null | tr -d '[:space:]')" || size=""
  case "$size" in '' | *[!0-9]*) die2 "write-cmd: refusing $dev: unreadable size" ;; esac
  if [ "$size" -lt 4000000000 ] || [ "$size" -gt 256000000000 ]; then
    die2 "write-cmd: refusing $dev: size $size bytes is outside 4 GB to 256 GB"
  fi
  [ "$size" -ge "$iso_bytes" ] || die2 "write-cmd: refusing $dev: size $size bytes is smaller than the ISO ($iso_bytes)"
  model="$(lsblk -dno MODEL "$dev" 2>/dev/null | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')" || model=""
  [ -n "$model" ] || die2 "write-cmd: refusing $dev: it reports no MODEL to confirm"
  printf 'pdx-autoinstall: target %s model %s size %s bytes\n' "$dev" "$model" "$size" >&2
  printf 'Type "%s %s" to confirm: ' "$name" "$model" >&2
  typed=""
  IFS= read -r typed || true
  [ "$typed" = "$name $model" ] || die2 "write-cmd: confirmation did not match; nothing printed"
  printf 'Confirmed %s (%s), %s bytes. Run these two lines yourself:\n' "$dev" "$model" "$size"
  printf 'sudo dd if=%q of=%s bs=4M conv=fsync status=progress\n' "$iso" "$dev"
  printf 'sudo cmp -n %s %q %s\n' "$iso_bytes" "$iso" "$dev"
}

main() {
  local sub="${1:-}"
  case "$sub" in
    seed) shift; cmd_seed "$@" ;;
    iso) shift; cmd_iso "$@" ;;
    write-cmd) shift; cmd_write_cmd "$@" ;;
    -h | --help | help) usage ;;
    *) usage >&2; exit 2 ;;
  esac
}

main "$@"
