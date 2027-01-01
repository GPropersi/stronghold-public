"""Reads a Claude usage-limit stop out of transcript entries (stdlib only).

`find_limit(entries)` takes parsed transcript entries (oldest to newest, as the reader merged them) and returns
`(limit, last_reply_at)`:
  - `limit` is None, or `{"hit_at", "reset_at", "rate_type", "limit_kind", "source"}` for the newest limit entry that no
    real assistant reply followed;
  - `last_reply_at` is the epoch time of the newest non-synthetic assistant entry (None when unknown).
Only those fields leave this module, never message text. The structured fields (`apiError`, `apiErrorParams`) win; the
"You've hit your ... limit · resets 4am (zone)" text is read second, and only on a synthetic API-error entry, so a
sentence quoted in a user, tool or real assistant entry never counts.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ZONE = "America/Los_Angeles"
SHAPE_KEYS = ("at", "session_id", "type", "error", "apiError", "rate_type", "limit_kind", "reset_at", "source")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

LIMIT_TEXT = re.compile(
    r"You[’']ve hit your (?P<kind>[A-Za-z][A-Za-z0-9 ._-]{0,40}?) limit"
    r"(?:[^\n]{0,80}?resets\s+(?P<when>(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\s+)?\d{1,2}(?::\d{2})?\s*[ap]m)"
    r"(?:\s*\((?P<zone>[^)\n]{1,60})\))?)?", re.IGNORECASE)
WHEN = re.compile(r"(?:(?P<day>[A-Za-z]{3})[a-z]*\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap])m", re.IGNORECASE)


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"[^A-Za-z0-9_ .-]", "", value).strip()[:40]
    return text or None


def parse_lines(lines: list[bytes]) -> list[dict]:
    """The JSON objects among the lines of a transcript chunk, in order: blank lines, lines that do not parse (a half-written
    last line) and values that are not objects are skipped."""
    out = []
    for raw in lines:
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def entry_time(entry: dict) -> int | None:
    """Epoch seconds of an entry's `timestamp` (ISO text or a number); None when absent or unreadable."""
    value = entry.get("timestamp")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value / 1000) if value > 1e11 else int(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def entry_text(entry: dict) -> str:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else message
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_synthetic(entry: dict) -> bool:
    message = entry.get("message")
    model = message.get("model") if isinstance(message, dict) else None
    return (entry.get("model") == "<synthetic>" or model == "<synthetic>" or entry.get("isApiErrorMessage") is True
            or bool(entry.get("apiError")))


def reset_from_text(when: str, zone: str | None, hit_at: int | None) -> int | None:
    """The first moment after `hit_at` that matches `4am`, `3:45pm` or `Mon 12:00am` in `zone` (default Pacific)."""
    if hit_at is None:
        return None
    match = WHEN.fullmatch(when.strip())
    if not match:
        return None
    try:
        tz = ZoneInfo(zone.strip() if zone else DEFAULT_ZONE)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    if not 1 <= hour <= 12 or minute > 59:
        return None
    hour = hour % 12 + (12 if match["ampm"].lower() == "p" else 0)
    weekday = None
    if match["day"]:
        if match["day"].lower() not in DAYS:
            return None
        weekday = DAYS.index(match["day"].lower())
    start = datetime.fromtimestamp(hit_at, tz)
    for offset in range(0, 9):
        day = (start + timedelta(days=offset)).date()
        if weekday is not None and day.weekday() != weekday:
            continue
        moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        if moment.timestamp() > hit_at:
            return int(moment.timestamp())
    return None


def _params(entry: dict) -> dict:
    value = entry.get("apiErrorParams")
    return value if isinstance(value, dict) else {}


def _structured(entry: dict) -> bool:
    if entry.get("apiError") == "usage_limit_reached":
        return True
    info = _params(entry).get("rate_limit_info")
    return isinstance(info, dict) and info.get("status") == "rejected"


def _epoch(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value / 1000) if value > 1e11 else int(value)


def read_limit(entry: dict) -> dict | None:
    """The limit an entry reports, or None when it is not clearly a usage-limit stop."""
    if entry.get("type") not in ("assistant", "system"):
        return None  # a user or tool entry may quote the sentence; it is never a stop
    hit_at = entry_time(entry)
    params = _params(entry)
    info = params.get("rate_limit_info") if isinstance(params.get("rate_limit_info"), dict) else {}
    quota = entry.get("quotaLimits") if isinstance(entry.get("quotaLimits"), dict) else {}
    text = params.get("plan_limit_line") if isinstance(params.get("plan_limit_line"), str) else None
    if _structured(entry):
        reset_at = _epoch(info.get("resetsAt")) or _epoch(quota.get("resetsAt"))
        rate_type = _clean(info.get("rateLimitType")) or _clean(quota.get("rateLimitType"))
        kind = _clean(params.get("limit_kind"))
        if reset_at is None and text:
            found = LIMIT_TEXT.search(text)
            if found and found["when"]:
                reset_at = reset_from_text(found["when"], found["zone"], hit_at)
        if kind is None and text:
            found = LIMIT_TEXT.search(text)
            kind = _clean(found["kind"].lower()) if found else None
        return {"hit_at": hit_at, "reset_at": reset_at, "rate_type": rate_type, "limit_kind": kind, "source": "structured"}
    if not is_synthetic(entry):
        return None  # text counts only on a synthetic API-error entry
    found = LIMIT_TEXT.search(text or entry_text(entry))
    if not found:
        return None
    reset_at = reset_from_text(found["when"], found["zone"], hit_at) if found["when"] else None
    return {"hit_at": hit_at, "reset_at": reset_at, "rate_type": None, "limit_kind": _clean(found["kind"].lower()),
            "source": "text"}


def find_limit(entries: list[dict]) -> tuple[dict | None, int | None]:
    """See the module doc. A real assistant reply newer than the limit entry means the session went on (limit None)."""
    limit: dict | None = None
    last_reply_at: int | None = None
    for entry in reversed(entries):
        if entry.get("type") == "assistant" and not is_synthetic(entry):
            last_reply_at = entry_time(entry)
            break  # everything older was before a real reply
        if limit is None:
            limit = read_limit(entry)
    return limit, last_reply_at


def order(main: list[dict], extra: list[dict]) -> list[dict]:
    """Main-file and subagent entries merged oldest to newest by `timestamp`; an entry without one takes the time of the
    entry before it in its own file, and main wins ties."""
    stamped: list[tuple[int, int, int, dict]] = []
    for rank, entries in ((0, extra), (1, main)):
        previous = 0
        for index, entry in enumerate(entries):
            moment = entry_time(entry)
            if moment is None:
                moment = previous
            previous = moment
            stamped.append((moment, rank, index, entry))
    stamped.sort(key=lambda item: item[:3])
    return [item[3] for item in stamped]


def record_shape(path: Path, session_id: str, last: dict | None, limit: dict) -> None:
    """Append the first limit shape seen for a session to `path` (one line per session, only `SHAPE_KEYS`). A failure
    is logged to stderr and never raised."""
    try:
        if path.is_file():
            for line in path.read_text().splitlines():
                try:
                    if json.loads(line).get("session_id") == session_id:
                        return
                except (ValueError, AttributeError):
                    continue
        row = {"at": int(time.time()), "session_id": session_id, "type": (last or {}).get("type"),
               "error": (last or {}).get("error"), "apiError": "usage_limit_reached" if limit.get("source") == "structured" else None, "rate_type": limit.get("rate_type"),
               "limit_kind": limit.get("limit_kind"), "reset_at": limit.get("reset_at"), "source": limit.get("source")}
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps({key: row[key] for key in SHAPE_KEYS}) + "\n")
    except Exception as exc:  # noqa: BLE001 - recording must never stop the reader
        print(f"stage-chain: limit shape not recorded: {type(exc).__name__}", file=sys.stderr)
