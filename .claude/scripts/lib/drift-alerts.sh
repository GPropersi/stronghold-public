#!/usr/bin/env bash
# drift-alerts.sh: shared alert machinery for the weekly drift checks (cloudflared, nginx). Source it; never run it.
#
# Caller contract (set before calling any function):
#   ALERT_DIR     per-key dedupe records (one file per key holding the epoch of the last send)
#   WEBHOOK_FILE  0600 file whose first line is the Discord webhook URL
#   NOW_INT       current epoch seconds       REMINDER_S  re-alert interval in seconds
#   TIMEOUT_S     timeout for the curl call   DRIFT_PREFIX  message prefix (default "[drift-check]")
#   log <text>    a logging function (stderr); the caller owns its format
# Optional: WEBHOOK_NO_MENTIONS=1 makes post_webhook send allowed_mentions.parse=[] (default: not sent)
# Optional hook: `drift_keep_record <key>` (rc 0 = keep that record although no alert is pending for it). A caller
# that defines none keeps nothing, so only cleared keys are forgotten.
# Callers fill ALERT_MSG through want_alert, then call send_alerts. A failed POST marks nothing as sent.

is_uint() {
  case "${1:-}" in '' | *[!0-9]*) return 1 ;; esac
  return 0
}

declare -gA ALERT_MSG=()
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
  # turns \\n into \n); Discord's content limit is 2000 characters, so cap well below it. ~ is kept for dpkg versions.
  text=$(printf '%s' "${DRIFT_PREFIX:-[drift-check]} $1" | tr -cd 'A-Za-z0-9 .,:;_/=()[]+~\n-')
  text=${text:0:1990}
  text=${text//$'\n'/\\\\n}
  # WEBHOOK_NO_MENTIONS=1 (opt-in, set by stage-chain-alert.sh) adds allowed_mentions.parse=[] so Discord pings nobody
  local extra=''
  if [ "${WEBHOOK_NO_MENTIONS:-}" = 1 ]; then extra=',\"allowed_mentions\":{\"parse\":[]}'; fi
  t0=$SECONDS
  err=$(printf 'url = "%s"\nheader = "Content-Type: application/json"\ndata = "{\\"content\\":\\"%s\\"%s}"\n' "$url" "$text" "$extra" \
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
  local key last k due=()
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
    if [ -n "${ALERT_MSG[$k]:-}" ]; then continue; fi
    # a record is forgotten only when no alert is pending and the caller does not ask to keep it
    if declare -F drift_keep_record >/dev/null && drift_keep_record "$k"; then continue; fi
    rm -f "$key"
  done
}
