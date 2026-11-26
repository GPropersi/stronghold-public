#!/usr/bin/env bash
#
# bot-verify.sh — live, READ-ONLY check that the shared GitHub App bot still works for every repo
# it should cover: mint an installation token and prove the installation can read the repo.
#
# Why: `make doctor` only checks the generator is executable and the key file is readable; it never
# mints a token, so a key deleted on GitHub (or a dropped installation) still passes. Run this before
# and after any App ownership/key change and diff the INSTALLATION lines.
#
# Usage:
#   bot-verify.sh [<repo-dir>...]     no args: the stronghold first, then every sub-repo (a .git dir at
#                                     depth 2, as repo-facts.sh finds them). An arg is a path or a
#                                     name under the stronghold.
#
# Per covered repo (cwd is always the stronghold, so the central generator is used; GH_APP_REPO pins the
# installation):
#   step 1  gh-bot.sh api repos/<slug> --jq .full_name              must equal <slug> (case-insensitive)
#   step 2  gh-bot.sh api installation/repositories --paginate ...  must list <slug> (case-insensitive)
# The stronghold is always covered (slug from its origin remote). A sub-repo is SKIPped only when it has
# no CLAUDE.md or its `Bot identity` is `n/a`; anything else missing is a FAIL (fail closed).
#
# Output (stdout):
#   PASS <dir> <slug> install-repos=<n> | SKIP <dir> <reason> | FAIL <dir> <slug> step=<0|1|2> <error>
#   INSTALLATION <owner>: <sorted, comma-joined full_names>   (once per owner, successful step 2 only)
#   VERDICT: PASS|FAIL        exit 0 only when no FAIL and at least one PASS
#
# Env:
#   STRONGHOLD_DIR       stronghold root (test seam; default: this script's checkout)
#   BOT_VERIFY_GH        gh wrapper (default: ${CLAUDE_PROJECT_DIR:-$HOME/code}/.claude/scripts/gh-bot.sh)
#   BOT_VERIFY_TIMEOUT   seconds per external call (default 30)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STRONGHOLD="${STRONGHOLD_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
GH="${BOT_VERIFY_GH:-${CLAUDE_PROJECT_DIR:-$HOME/code}/.claude/scripts/gh-bot.sh}"
TIMEOUT_SECS="${BOT_VERIFY_TIMEOUT:-30}"
# shellcheck source=lib/seam.sh
. "$SCRIPT_DIR/lib/seam.sh"

case "${1:-}" in
  -h|--help)
    sed -n '2,29p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0 ;;
esac

TIMEOUT_BIN=""
if command -v timeout >/dev/null 2>&1; then
  TIMEOUT_BIN="timeout"
elif command -v gtimeout >/dev/null 2>&1; then
  TIMEOUT_BIN="gtimeout"
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
RECORDS="$WORK/records"
: > "$RECORDS"
pass=0
fail=0

emit_pass() { printf 'PASS %s %s install-repos=%s\n' "$1" "$2" "$3"; pass=$((pass + 1)); }
emit_skip() { printf 'SKIP %s %s\n' "$1" "$2"; }
# emit_fail <dir> <slug> <step> <error...> — mask tokens FIRST, then collapse to one line.
emit_fail() {
  local dir="$1" slug="$2" step="$3" err
  shift 3
  err="$(printf '%s' "$*" | sed -E 's/ghs_[A-Za-z0-9_]+/ghs_***/g' | tr '\r\n' '  ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//')"
  [ -n "$err" ] || err="no error text"
  printf 'FAIL %s %s step=%s %s\n' "$dir" "${slug:--}" "$step" "$err"
  fail=$((fail + 1))
}

valid_slug() {
  case "$1" in
    */*/*|*' '*|/*|*/) return 1 ;;
    ?*/?*) return 0 ;;
    *) return 1 ;;
  esac
}

# origin URL -> owner/repo, the same normalization as generate-gh-token.sh.
slug_from_origin() {
  local norm
  norm="$(git -C "$1" remote get-url origin 2>/dev/null || true)"
  norm="${norm%.git}"
  norm="${norm#git@}"
  norm="${norm#*://}"
  norm="${norm#*@}"
  printf '%s' "$norm" | sed -E 's|^[^/:]+[:/]||'
}

# call_gh <slug> <outfile> <errfile> <gh args...> — bounded; returns gh's rc (124 on timeout).
call_gh() {
  local slug="$1" out="$2" err="$3"
  shift 3
  (cd "$STRONGHOLD" && GH_APP_REPO="$slug" "$TIMEOUT_BIN" -k 2 "$TIMEOUT_SECS" "$GH" "$@") >"$out" 2>"$err"
}

# call_error <errfile> <outfile> <rc> <step-name> — the text for a failed call.
call_error() {
  local text
  if [ "$3" -eq 124 ]; then
    printf '%s timed out after %ss' "$4" "$TIMEOUT_SECS"
    return 0
  fi
  text="$(cat "$1" 2>/dev/null)"
  [ -n "$text" ] || text="$(cat "$2" 2>/dev/null)"
  printf '%s rc=%s: %s' "$4" "$3" "$text"
}

api_check() {
  local name="$1" slug="$2"
  local out="$WORK/out" err="$WORK/err" rc full count owner
  if [ -z "$TIMEOUT_BIN" ]; then
    emit_fail "$name" "$slug" 0 "timeout/gtimeout not found (install coreutils)"
    return 0
  fi

  call_gh "$slug" "$out" "$err" api "repos/$slug" --jq .full_name
  rc=$?
  if [ "$rc" -ne 0 ]; then
    emit_fail "$name" "$slug" 1 "$(call_error "$err" "$out" "$rc" "repos/$slug")"
    return 0
  fi
  full="$(sed -n '/./{p;q;}' "$out" | tr -d '\r')"
  if [ -z "$full" ]; then
    emit_fail "$name" "$slug" 1 "repos/$slug returned empty output"
    return 0
  fi
  if [ "$(printf '%s' "$full" | tr '[:upper:]' '[:lower:]')" != "$(printf '%s' "$slug" | tr '[:upper:]' '[:lower:]')" ]; then
    emit_fail "$name" "$slug" 1 "full_name mismatch: got $full"
    return 0
  fi

  call_gh "$slug" "$out" "$err" api installation/repositories --paginate --jq '.repositories[].full_name'
  rc=$?
  if [ "$rc" -ne 0 ]; then
    emit_fail "$name" "$slug" 2 "$(call_error "$err" "$out" "$rc" "installation/repositories")"
    return 0
  fi
  tr -d '\r' < "$out" | sed '/^[[:space:]]*$/d' > "$WORK/list"
  if ! grep -qixF -- "$slug" "$WORK/list"; then
    emit_fail "$name" "$slug" 2 "slug not in its installation's repository list"
    return 0
  fi
  count="$(grep -c '' "$WORK/list")"
  owner="$(printf '%s' "${slug%%/*}" | tr '[:upper:]' '[:lower:]')"
  while IFS= read -r line; do
    printf '%s\t%s\n' "$owner" "$line" >> "$RECORDS"
  done < "$WORK/list"
  emit_pass "$name" "$slug" "$count"
}

# bot_identity_state <claude-md> — prints `na`, `ok`, `empty` or `missing`.
bot_identity_state() {
  local md="$1" raw token
  if ! seam_keys "$md" | grep -qxF 'Bot identity'; then
    printf 'missing'
    return 0
  fi
  raw="$(seam_section "$md" \
    | awk -v prefix='- **Bot identity:**' '!found && index($0, prefix) == 1 { print substr($0, length(prefix) + 1); found = 1 }' \
    | sed -E 's/[[:space:]]*<!--.*-->[[:space:]]*$//; s/^[[:space:]]+//; s/[[:space:]]+$//')"
  case "$raw" in
    *'`'*'`'*) token="$(printf '%s' "$raw" | sed -E 's/^[^`]*`([^`]*)`.*$/\1/')" ;;
    *) token="$(printf '%s' "$raw" | awk '{ print $1 }')" ;;
  esac
  if [ -z "$token" ]; then
    printf 'empty'
  elif [ "$token" = "n/a" ]; then
    printf 'na'
  else
    printf 'ok'
  fi
}

verify_stronghold() {
  local slug
  slug="$(slug_from_origin "$STRONGHOLD")"
  if ! valid_slug "$slug"; then
    emit_fail stronghold - 0 "cannot derive owner/repo from the origin remote"
    return 0
  fi
  api_check stronghold "$slug"
}

verify_sub() {
  local name="$1" dir="$2" md slug state
  md="$dir/CLAUDE.md"
  if [ ! -f "$md" ]; then
    emit_skip "$name" "no CLAUDE.md"
    return 0
  fi
  if ! seam_has_section "$md"; then
    emit_fail "$name" - 0 "no Claude Config section (Bot identity key missing)"
    return 0
  fi
  state="$(bot_identity_state "$md")"
  case "$state" in
    na) emit_skip "$name" "Bot identity n/a"; return 0 ;;
    missing) emit_fail "$name" - 0 "Bot identity key missing"; return 0 ;;
    empty) emit_fail "$name" - 0 "Bot identity value empty"; return 0 ;;
    ok) ;;
    *) emit_fail "$name" - 0 "unhandled Bot identity state"; return 0 ;;
  esac
  slug="$(seam_first_token "$md" 'Repo slug')"
  if ! valid_slug "$slug"; then
    emit_fail "$name" - 0 "Repo slug missing or not owner/repo"
    return 0
  fi
  api_check "$name" "$slug"
}

verify_arg() {
  local arg="$1" dir=""
  if [ -d "$arg" ]; then
    dir="$arg"
  elif [ -d "$STRONGHOLD/$arg" ]; then
    dir="$STRONGHOLD/$arg"
  elif [ "$arg" = "stronghold" ]; then
    dir="$STRONGHOLD"
  fi
  if [ -z "$dir" ]; then
    emit_fail "$arg" - 0 "directory not found"
    return 0
  fi
  dir="$(cd "$dir" && pwd -P)"
  if [ "$dir" = "$(cd "$STRONGHOLD" && pwd -P)" ]; then
    verify_stronghold
  else
    verify_sub "$(basename "$dir")" "$dir"
  fi
}

if [ "$#" -gt 0 ]; then
  for arg in "$@"; do
    verify_arg "$arg"
  done
else
  verify_stronghold
  while IFS= read -r gitdir; do
    dir="$(dirname "$gitdir")"
    verify_sub "$(basename "$dir")" "$dir"
  done < <(find "$STRONGHOLD" -mindepth 2 -maxdepth 2 -name .git -type d | LC_ALL=C sort)
fi

for owner in $(cut -f1 "$RECORDS" | LC_ALL=C sort -u); do
  names="$(awk -F'\t' -v o="$owner" '$1 == o { print $2 }' "$RECORDS" | LC_ALL=C sort -f -u | paste -sd, -)"
  printf 'INSTALLATION %s: %s\n' "$owner" "$names"
done

if [ "$fail" -eq 0 ] && [ "$pass" -gt 0 ]; then
  echo "VERDICT: PASS"
  exit 0
fi
echo "VERDICT: FAIL"
exit 1
