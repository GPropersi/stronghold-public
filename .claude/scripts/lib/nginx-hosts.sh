#!/usr/bin/env bash
# nginx-hosts.sh: parser for the tracked nginx host/pin table (.claude/nginx-hosts.txt).
# LOCAL-ONLY: sourced by nginx-drift-check.sh and by server-nginx.sh's local branches
# (table-args, --host); never streamed or copied to a host.
#
#   ngx_hosts_load <file>              validate the table and load it; rc 2 + "nginx-hosts: line N: <reason>"
#   ngx_host_field <host> <field>      field in pin|ssh-dest|os|suite|listeners|probes|transport; unknown host rc 2
#
# Columns: host ssh-dest os suite pin listeners probes transport (exactly 8, whitespace-separated).

# Safe character set for pin, listeners and probes (argv safety over ssh): ']' first, '-' last,
# no backslash, so a backslash, quote, space, & ; # $ or backtick is rejected.
_NGX_SAFE_RE='^[]A-Za-z0-9._:/?=%+~,[-]+$'
_NGX_NAME_RE='^[A-Za-z0-9][A-Za-z0-9._-]*$'
_NGX_DEST_RE='^[A-Za-z0-9][A-Za-z0-9._@-]*$'
_NGX_PIN_RE='^[0-9][A-Za-z0-9.+~:-]*$'
_NGX_BINNMU_RE='\+b[0-9]+$'

declare -gA _NGX_ROW=()
declare -ga _NGX_HOSTS=()

_ngx_fail() {
  printf 'nginx-hosts: line %s: %s\n' "$1" "$2" >&2
  return 2
}

_ngx_check_row() {
  local n="$1" host="$2" dest="$3" os="$4" suite="$5" pin="$6" listeners="$7" probes="$8" transport="$9"
  local re_name="$_NGX_NAME_RE" re_dest="$_NGX_DEST_RE" re_pin="$_NGX_PIN_RE"
  local re_safe="$_NGX_SAFE_RE" re_nmu="$_NGX_BINNMU_RE"
  local field p
  for field in "$host" "$dest" "$os" "$suite" "$pin" "$listeners" "$probes" "$transport"; do
    case "$field" in
      *FILL-IN*) _ngx_fail "$n" "FILL-IN placeholder"; return 2 ;;
    esac
  done
  [[ "$host" =~ $re_name && "$host" != *..* ]] || { _ngx_fail "$n" "bad host '$host'"; return 2; }
  [[ "$dest" =~ $re_dest ]] || { _ngx_fail "$n" "bad ssh-dest '$dest'"; return 2; }
  case "$os" in
    debian | ubuntu) ;;
    *) _ngx_fail "$n" "unknown os '$os'"; return 2 ;;
  esac
  [[ "$suite" =~ $re_name ]] || { _ngx_fail "$n" "bad suite '$suite'"; return 2; }
  [[ "$pin" =~ $re_pin ]] || { _ngx_fail "$n" "bad pin '$pin'"; return 2; }
  [[ "$pin" =~ $re_nmu ]] && { _ngx_fail "$n" "binNMU pin '$pin' (pin a source version)"; return 2; }
  [[ "$pin" =~ $re_safe ]] || { _ngx_fail "$n" "pin has a character outside the safe set"; return 2; }
  [[ "$listeners" =~ $re_safe ]] || { _ngx_fail "$n" "listeners has a character outside the safe set"; return 2; }
  [[ "$probes" =~ $re_safe ]] || { _ngx_fail "$n" "probes has a character outside the safe set"; return 2; }
  local IFS=,
  for p in $probes; do
    case "$p" in
      http://?* | https://?*) ;;
      *) _ngx_fail "$n" "probe '$p' is not an http(s) URL"; return 2 ;;
    esac
  done
  case "$transport" in
    ssh | tailscale) ;;
    *) _ngx_fail "$n" "unknown transport '$transport'"; return 2 ;;
  esac
  return 0
}

ngx_hosts_load() {
  local file="${1:-}" line n=0 cols
  _NGX_ROW=()
  _NGX_HOSTS=()
  if [[ -z "$file" || ! -r "$file" ]]; then
    printf 'nginx-hosts: cannot read table %s\n' "$file" >&2
    return 2
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    n=$((n + 1))
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    local -a f=()
    read -r -a f <<<"$line"
    cols=${#f[@]}
    if ((cols != 8)); then
      _ngx_fail "$n" "expected 8 columns, got $cols"
      return 2
    fi
    _ngx_check_row "$n" "${f[@]}" || return 2
    if [[ -n "${_NGX_ROW[${f[0]}]+x}" ]]; then
      _ngx_fail "$n" "duplicate host '${f[0]}'"
      return 2
    fi
    # Stored space-joined: no field may contain whitespace (split above).
    _NGX_ROW[${f[0]}]="${f[*]}"
    _NGX_HOSTS+=("${f[0]}")
  done <"$file"
  return 0
}

ngx_host_field() {
  local host="${1:-}" field="${2:-}" idx
  [[ -n "$host" && -n "${_NGX_ROW[$host]+x}" ]] || return 2
  case "$field" in
    ssh-dest) idx=1 ;;
    os) idx=2 ;;
    suite) idx=3 ;;
    pin) idx=4 ;;
    listeners) idx=5 ;;
    probes) idx=6 ;;
    transport) idx=7 ;;
    *) return 2 ;;
  esac
  local -a f=()
  read -r -a f <<<"${_NGX_ROW[$host]}"
  printf '%s\n' "${f[$idx]}"
}
