#!/usr/bin/env bash
# cloudflared-baked-args.sh: print the image build args for the baked fallback cloudflared.
#
# Usage: cloudflared-baked-args.sh [--version <tag>] [--arch host|all] [--docker]
#   (default)   the latest release, for the build host's architecture (amd64 or arm64 only)
#   --version   that release tag (e.g. 2026.10.0) instead of the latest
#   --arch all  every architecture the image ships (amd64 and arm64), as the workflow needs
#   --docker    print one line of `--build-arg K=V` words instead of one K=V per line
# Prints CF_BAKED_VERSION and CF_BAKED_SHA256_<ARCH>. This is the only release-body parser for the image
# (the workflow calls it): the trust point is GitHub's TLS plus the "### SHA256 Checksums:" text in the
# release body, the same as the supervisor's own download. Exits nonzero when the release call fails or
# hangs (CF_CHECK_TIMEOUT seconds, default 30) or when a required asset has no checksum line.
# Env: CF_CHECK_TIMEOUT; GITHUB_TOKEN (optional: sent as a Bearer header to dodge the unauthenticated
# rate limit, never logged). The release URL is always https and not overridable.
set -u

log() { printf 'cloudflared-baked-args: %s\n' "$*" >&2; }
die() { log "$*"; exit 1; }

version=""
arch_mode=host
docker_fmt=0
while [ $# -gt 0 ]; do
  case "$1" in
    --version)
      [ $# -ge 2 ] || die "--version needs a value"
      version=${2#v}
      shift 2
      ;;
    --arch)
      [ $# -ge 2 ] || die "--arch needs a value"
      arch_mode=$2
      shift 2
      ;;
    --docker) docker_fmt=1; shift ;;
    *) die "unknown argument $1" ;;
  esac
done

case "$arch_mode" in
  all) arches=(amd64 arm64) ;;
  host)
    case "$(uname -m)" in
      x86_64) arches=(amd64) ;;
      aarch64 | arm64) arches=(arm64) ;;
      *) die "unsupported build host architecture $(uname -m)" ;;
    esac
    ;;
  *) die "unknown --arch $arch_mode" ;;
esac

if [ -n "$version" ]; then
  case "$version" in '' | *[!0-9.]* | .*) die "invalid --version $version" ;; esac
fi

timeout_s=${CF_CHECK_TIMEOUT:-30}
case "$timeout_s" in '' | *[!0-9]* | 0) die "invalid CF_CHECK_TIMEOUT=$timeout_s" ;; esac

api=https://api.github.com/repos/cloudflare/cloudflared/releases
if [ -n "$version" ]; then url=$api/tags/$version; else url=$api/latest; fi

auth=0
cfg=""
if [ -n "${GITHUB_TOKEN:-}" ]; then
  case "$GITHUB_TOKEN" in *[!A-Za-z0-9_.-]*) die "GITHUB_TOKEN has unexpected characters" ;; esac
  auth=1
  cfg=$(printf 'header = "Authorization: Bearer %s"' "$GITHUB_TOKEN")
fi

log "phase=fetch url=$url timeout=${timeout_s}s auth=$auth"
t0=$SECONDS
# the token goes through a curl config on stdin, never argv or the log
if [ "$auth" = 1 ]; then
  body=$(printf '%s\n' "$cfg" | timeout "$timeout_s" curl -sS --fail -L \
    --proto '=https' --proto-redir '=https' --max-time "$timeout_s" \
    -H 'Accept: application/vnd.github+json' -K - "$url") && rc=0 || rc=$?
else
  body=$(timeout "$timeout_s" curl -sS --fail -L \
    --proto '=https' --proto-redir '=https' --max-time "$timeout_s" \
    -H 'Accept: application/vnd.github+json' "$url" </dev/null) && rc=0 || rc=$?
fi
log "phase=fetch rc=$rc dur=$((SECONDS - t0))s"
if [ "$rc" -ne 0 ]; then die "release call failed or timed out (rc=$rc)"; fi

tag=$(printf '%s\n' "$body" | grep -o '"tag_name": *"[^"]*"' | head -n1 | sed 's/.*: *"\(.*\)"/\1/')
ver=${tag#v}
case "$ver" in '' | *[!0-9.]* | .*) die "release has an unusable tag '$tag'" ;; esac
if [ -n "$version" ] && [ "$ver" != "$version" ]; then die "asked for $version but the release is $ver"; fi
printf '%s' "$body" | grep -q '### SHA256 Checksums:' || die "release $ver has no checksum section"

out=("CF_BAKED_VERSION=$ver")
for arch in "${arches[@]}"; do
  sum=$(printf '%s' "$body" | grep -o "cloudflared-linux-$arch: *[0-9a-f]\{64\}" | head -n1 | sed 's/.*: *//')
  [ -n "$sum" ] || die "release $ver has no sha256 line for cloudflared-linux-$arch"
  upper=$(printf '%s' "$arch" | tr '[:lower:]' '[:upper:]')
  out+=("CF_BAKED_SHA256_$upper=$sum")
done

if [ "$docker_fmt" = 1 ]; then
  line=""
  for kv in "${out[@]}"; do line+="--build-arg $kv "; done
  printf '%s\n' "${line% }"
else
  printf '%s\n' "${out[@]}"
fi
