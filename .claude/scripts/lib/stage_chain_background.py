#!/usr/bin/env python3
"""What background work a session still has running, read from its conversation file.

A session can end its turn while jobs it started keep running (a `Monitor`, a `Bash` with `run_in_background`, an async
`Agent`). The conversation file records each start as a `tool_use` and each end as a later `<task-notification>` user
line (or, for a helper agent, a peer hand-back line). This module counts the starts that have no end yet. Only ids,
kinds and times are kept: no message text, tool input or tool output is stored or returned.

Cost: the file is read forward from where the last call stopped (`offset`), so a call costs only the bytes appended
since. The small scan state (live set, offset) is saved per session in a JSON file under the watcher's state folder; a
lost or unreadable state file means one full read, never a wrong answer. Facts decided from the shapes seen in the
2026-12-29 incident transcripts: plans/stronghold/completed/chain-unattended-recovery/research/research-incidents.md.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

STATE_VERSION = 1
CHUNK_BYTES = 1024 * 1024  # one forward read; a longer unread tail is read in several chunks
MAX_LINE_BYTES = 64 * 1024 * 1024  # a single "line" longer than this is not a transcript entry: unknown, not live
TERMINAL_STATUSES = ("completed", "failed", "killed")  # any other status keeps the job live
KEEP_ANSWERED = 2000  # ids of ended jobs kept so a notice that is read before its start cannot be lost
KEEP_CANDIDATES = 500  # agent starts waiting for the result that says whether they are async
TOOL_USE_ID = re.compile(r"<tool-use-id>\s*([A-Za-z0-9_-]{1,80})\s*</tool-use-id>")
TASK_ID = re.compile(r"<task-id>\s*([A-Za-z0-9_-]{1,80})\s*</task-id>")
STATUS = re.compile(r"<status>\s*([a-z_-]{1,30})\s*</status>")
PREFILTER = (b"tool_use", b"task-notification", b"handback")


class ScanError(Exception):
    """The file could not be read to the end: the answer is unknown."""


def empty_state() -> dict:
    return {"v": STATE_VERSION, "offset": 0, "live": {}, "candidates": {}, "tasks": {}, "answered": []}


def state_valid(state: object) -> bool:
    return (isinstance(state, dict) and state.get("v") == STATE_VERSION and isinstance(state.get("offset"), int)
            and not isinstance(state.get("offset"), bool) and state["offset"] >= 0
            and isinstance(state.get("live"), dict) and isinstance(state.get("candidates"), dict)
            and isinstance(state.get("tasks"), dict) and isinstance(state.get("answered"), list))


def load_state(path: Path) -> dict:
    """The saved scan state, or an empty one (read everything) when it is missing, unreadable or malformed."""
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return empty_state()
    return state if state_valid(state) else empty_state()


def save_state(path: Path, state: dict) -> bool:
    """Write the state atomically. False when it could not be written: the next call then re-reads from the start."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, separators=(",", ":")))
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True


def entry_time(entry: dict) -> float | None:
    value = entry.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def blocks(entry: dict) -> list[dict]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def notice_text(entry: dict) -> str | None:
    """The text of a `<task-notification>` user line, else None. Read only to pull out ids and the status."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    else:
        return None
    return text if "<task-notification>" in text else None


def background_kind(block: dict) -> str | None:
    """`monitor` / `bash` for a start that is background by itself; `agent` for a start that is background only when
    the result says so (a candidate); None for every other tool call."""
    name, tool_input = block.get("name"), block.get("input")
    if name == "Monitor":
        return "monitor"
    flagged = isinstance(tool_input, dict) and tool_input.get("run_in_background") is True
    if name == "Bash" and flagged:
        return "bash"
    if name == "Agent":
        return "agent" if flagged else "agent?"
    return None


def apply_start(state: dict, entry: dict) -> None:
    at = entry_time(entry)
    for block in blocks(entry):
        if block.get("type") != "tool_use" or not isinstance(block.get("id"), str):
            continue
        kind = background_kind(block)
        tool_id = block["id"]
        if kind is None or tool_id in state["answered"]:
            continue
        if kind == "agent?":
            state["candidates"][tool_id] = at
        else:
            state["live"][tool_id] = {"k": kind, "at": at}


def apply_result(state: dict, entry: dict) -> None:
    """A tool result: it settles whether an agent start was async, and links a job's task id to its start."""
    info = entry.get("toolUseResult")
    info = info if isinstance(info, dict) else {}
    for block in blocks(entry):
        if block.get("type") != "tool_result" or not isinstance(block.get("tool_use_id"), str):
            continue
        tool_id = block["tool_use_id"]
        if tool_id in state["candidates"]:
            at = state["candidates"].pop(tool_id)
            if info.get("status") == "async_launched" or info.get("isAsync") is True:
                if tool_id not in state["answered"]:
                    state["live"][tool_id] = {"k": "agent", "at": at}
        for key in ("agentId", "taskId", "backgroundTaskId"):
            task = info.get(key)
            if isinstance(task, str) and tool_id in state["live"]:
                state["tasks"][task] = tool_id


def end_job(state: dict, tool_id: str | None) -> None:
    if tool_id is None:
        return
    state["live"].pop(tool_id, None)
    state["candidates"].pop(tool_id, None)
    if tool_id not in state["answered"]:
        state["answered"].append(tool_id)


def apply_notice(state: dict, entry: dict) -> None:
    """A terminal notice ends a job by its tool-use id (or task id). An event notice (no status) ends nothing; so does
    any status that is not terminal."""
    text = notice_text(entry)
    if text is None:
        return
    status = STATUS.search(text)
    if status is None or status.group(1) not in TERMINAL_STATUSES:
        return
    tool = TOOL_USE_ID.search(text)
    task = TASK_ID.search(text)
    if tool is not None:
        end_job(state, tool.group(1))
    elif task is not None:
        end_job(state, state["tasks"].get(task.group(1)))


def apply_handback(state: dict, entry: dict) -> None:
    """A helper agent that finished reports back as a peer line carrying its own task id."""
    origin = entry.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "peer" or origin.get("handback") is not True:
        return
    sender = origin.get("senderTaskId")
    if isinstance(sender, str):
        end_job(state, state["tasks"].get(sender))


def apply_entry(state: dict, entry: dict) -> None:
    kind = entry.get("type")
    if kind == "assistant":
        apply_start(state, entry)
    elif kind == "user":
        apply_result(state, entry)
        apply_notice(state, entry)
        apply_handback(state, entry)


def trim(state: dict) -> None:
    if len(state["answered"]) > KEEP_ANSWERED:
        del state["answered"][: len(state["answered"]) - KEEP_ANSWERED]
    if len(state["candidates"]) > KEEP_CANDIDATES:
        for tool_id in list(state["candidates"])[: len(state["candidates"]) - KEEP_CANDIDATES]:
            del state["candidates"][tool_id]
    state["tasks"] = {task: tool for task, tool in state["tasks"].items() if tool in state["live"]}


def apply_line(state: dict, raw: bytes) -> None:
    """One transcript line. A line that is not JSON, or not a recognised entry, is skipped (the rest still counts)."""
    if not any(marker in raw for marker in PREFILTER):
        return
    try:
        entry = json.loads(raw)
    except ValueError:
        return
    if isinstance(entry, dict):
        apply_entry(state, entry)


def scan(path: Path, state: dict) -> tuple[dict, int]:
    """Read `path` from `state["offset"]` to its last complete line and fold it into `state`. Returns the new state
    and the number of bytes read. Raises ScanError when the file cannot be read to the end."""
    try:
        size = path.stat().st_size
        if size < state["offset"]:
            state = empty_state()  # the file was replaced by a shorter one: read it again from the start
        read = 0
        carry = b""
        position = state["offset"]
        with path.open("rb") as handle:
            handle.seek(position)
            while position < size:
                chunk = handle.read(min(CHUNK_BYTES, size - position))
                if not chunk:
                    break
                read += len(chunk)
                position += len(chunk)
                data = carry + chunk
                lines = data.split(b"\n")
                carry = lines.pop()  # the last piece is not a whole line yet
                if len(carry) > MAX_LINE_BYTES:
                    raise ScanError("a line longer than the limit")
                for raw in lines:
                    apply_line(state, raw)
                state["offset"] = position - len(carry)
    except OSError as error:
        raise ScanError(f"read failed: {error.__class__.__name__}") from error
    trim(state)
    return state, read


def summary(state: dict) -> dict:
    """Exactly {found, live, kinds, oldest_at}: counts and times only."""
    jobs = list(state["live"].values())
    times = [j["at"] for j in jobs if isinstance(j.get("at"), (int, float))]
    return {"found": True, "live": len(jobs), "kinds": sorted({j["k"] for j in jobs}),
            "oldest_at": min(times) if times else None}


def unknown() -> dict:
    return {"found": None, "live": 0, "kinds": [], "oldest_at": None}
