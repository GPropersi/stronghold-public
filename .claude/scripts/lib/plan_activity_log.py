#!/usr/bin/env python3
"""The permanent plan-activity log: line format, event ids, the locked appender and the tolerant reader.

The log (`<plans_dir>/activity.jsonl`) is append-only JSONL: one object per line, `{"id": ..., <the 15 Event keys>}`.
Appends are serialized by an exclusive flock on $PLAN_ACTIVITY_LOCK (default /tmp/claude/plan-activity.lock; per host,
never beside the log, never in git) and are idempotent per `id`. Imports no plan_mark/plan_activity module (cycle).
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

LOG_ENV = "PLAN_ACTIVITY_LOG"
LOCK_ENV = "PLAN_ACTIVITY_LOCK"
DEFAULT_LOCK = "/tmp/claude/plan-activity.lock"
LOG_NAME = "activity.jsonl"
LOCK_TIMEOUT_S = 10
LOCK_POLL_S = 0.05

STAMP_VERBS = {
    "step-started": "started",
    "subplan-started": "started",
    "step-done": "done",
    "subplan-done": "done",
}
IMPLEMENTATION_STARTED = "implementation-started"
GIT_KINDS = ("completed", "progress", "edited", "review", "artifact", "created", "reopened")


class LogError(Exception):
    """Lock timeout or write failure on the activity log."""


@dataclass(frozen=True)
class Event:
    ts: str
    epoch: int
    kind: str
    repo: str
    topic: str
    name: str | None
    title: str
    plan_kind: str | None
    state: str
    step: int | None
    step_title: str | None
    detail: str | None
    sha: str | None
    source: str
    step_state: str | None = None


EVENT_KEYS = tuple(f.name for f in fields(Event))


def default_log_path(plans_dir: Path) -> Path:
    env = os.environ.get(LOG_ENV)
    return Path(env) if env else Path(plans_dir) / LOG_NAME


def lock_path() -> Path:
    return Path(os.environ.get(LOCK_ENV) or DEFAULT_LOCK)


def event_id(event: Event, occurrence: int, stem: str | None = None) -> str:
    """Stable id of an event. Stamp kinds ignore `stem` and `occurrence`; git kinds require `stem` ('-' for none)."""
    plan = f"{event.repo}/{event.topic}/{event.name}"
    if event.kind in STAMP_VERBS:
        return f"s:{plan}:{event.step}:{STAMP_VERBS[event.kind]}"
    if event.kind == IMPLEMENTATION_STARTED:
        return f"s:{plan}:-:{IMPLEMENTATION_STARTED}"
    if stem is None:
        raise ValueError(f"git event kind {event.kind!r} needs a path-derived stem")
    return f"g:{event.kind}:{event.repo}/{event.topic}/{stem or '-'}:{event.detail or '-'}:{event.epoch}:{occurrence}"


def record(event: Event, event_identity: str) -> dict:
    """The log line object: `id` first, then the Event keys in field order."""
    return {"id": event_identity, **asdict(event)}


def _valid(obj: object) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("id"), str) and all(key in obj for key in EVENT_KEYS)


def _parse(data: bytes, stats: dict | None = None) -> list[dict]:
    """Valid records in file order, first line per id wins; counts skipped lines into stats["bad"]."""
    seen: set[str] = set()
    out: list[dict] = []
    bad = 0
    for raw in data.decode("utf-8", errors="replace").split("\n"):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            bad += 1
            continue
        if not _valid(obj):
            bad += 1
            continue
        if obj["id"] in seen:
            continue
        seen.add(obj["id"])
        out.append(obj)
    if stats is not None:
        stats["bad"] = bad
    return out


def read_log(log_path: Path, stats: dict | None = None) -> list[dict] | None:
    """Valid records in file order (first per id), or None when the file is missing or unreadable. Prints nothing."""
    try:
        data = Path(log_path).read_bytes()
    except OSError:
        return None
    return _parse(data, stats)


def _lock(path: Path) -> int:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError as err:
        raise LogError(f"cannot open lock {path}: {err}") from err
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as err:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise LogError(f"timed out after {LOCK_TIMEOUT_S:g}s waiting for lock {path}") from err
            time.sleep(LOCK_POLL_S)


def append(log_path: Path, records: list[dict]) -> int:
    """Append the records whose id is absent from the log (first wins within the call); return lines written."""
    log_path = Path(log_path)
    lock_fd = _lock(lock_path())
    try:
        try:
            existing = log_path.read_bytes()
        except FileNotFoundError:
            existing = b""
        except OSError as err:
            raise LogError(f"cannot read {log_path}: {err}") from err
        known = {rec["id"] for rec in _parse(existing)}
        lines: list[str] = []
        for rec in records:
            if rec["id"] in known:
                continue
            known.add(rec["id"])
            lines.append(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
        if not lines:
            return 0
        payload = ("".join(lines)).encode("utf-8")
        if existing and not existing.endswith(b"\n"):
            payload = b"\n" + payload
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
            try:
                view = memoryview(payload)
                while view:
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
        except OSError as err:
            raise LogError(f"cannot write {log_path}: {err}") from err
        return len(lines)
    finally:
        os.close(lock_fd)  # closing releases the flock
