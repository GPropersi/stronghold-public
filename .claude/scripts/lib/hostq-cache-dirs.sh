# shellcheck shell=bash
# hostq-cache-dirs.sh: shared, SOURCED helper that moves rebuildable caches off /tmp for hostq workers and capped.sh
# children. /tmp is tmpfs (RAM), so Node's compile cache, Go's work dirs and Playwright's transform cache counted
# against memory (about 2.6G on 2026-12-26); the normal disk has hundreds of GB free.
# Never executed directly: no top-level output, no set -e. Bash-3.2-safe.
#
#   hostq_cache_defaults [quiet]   export NODE_COMPILE_CACHE, GOTMPDIR and PWTEST_CACHE_DIR under the cache root
#
# Root: HOSTQ_CACHE_ROOT, default $HOME/.cache/hostq-tmp. It must be an absolute path named hostq-tmp, or nothing is
# exported (fail closed: the daily build-cache-prune.sh sweep applies the same two guards, so the defaults and the
# sweep always agree on the root). A variable the caller already set (even set-but-empty) is kept. An unusable dir
# leaves only that variable unset. `quiet` suppresses every note (capped.sh is a stderr pass-through). Always returns 0.

hostq_cache_defaults() {
  local quiet=0 root var dir err
  [ "${1:-}" = quiet ] && quiet=1

  _hcd_note() { [ "$quiet" = 1 ] || echo "hostq: note: $*" >&2; }

  root="${HOSTQ_CACHE_ROOT:-}"
  if [ -z "$root" ]; then
    if [ -z "${HOME:-}" ]; then
      _hcd_note "HOME is empty and HOSTQ_CACHE_ROOT unset; cache defaults skipped"
      return 0
    fi
    root="$HOME/.cache/hostq-tmp"
  fi
  while [ "${#root}" -gt 1 ] && [ "${root%/}" != "$root" ]; do root="${root%/}"; done
  case "$root" in
    /*) ;;
    *)
      _hcd_note "cache root $root is not an absolute path; cache defaults skipped"
      return 0
      ;;
  esac
  if [ "${root##*/}" != hostq-tmp ]; then
    _hcd_note "cache root $root not named hostq-tmp; cache defaults skipped"
    return 0
  fi

  local pair
  for pair in NODE_COMPILE_CACHE:node-compile-cache GOTMPDIR:gotmp PWTEST_CACHE_DIR:playwright-transform; do
    var="${pair%%:*}"
    dir="$root/${pair#*:}"
    [ -z "${!var+set}" ] || continue
    if err="$(mkdir -p -- "$dir" 2>&1)" && [ -w "$dir" ]; then
      export "$var=$dir"
    else
      _hcd_note "cache dir $dir not usable (${err:-not writable}); $var left unset"
    fi
  done
  return 0
}
