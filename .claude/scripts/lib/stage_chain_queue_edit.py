#!/usr/bin/env python3
"""The start queue's edits and screens as plain functions (stdlib only, no disk, no state, no user check).

`stage_chain_cli` does the checks that need saved state (the lock, chains, plan files) and calls these to change a copy of
the queue document and to word what it did. Everything here returns data or raises `EditRefused`, so a refused command
leaves the document it was given exactly as it was (the caller edits a copy and saves only on success).
"""

from __future__ import annotations

import stage_chain_queue_doc as doc_rules


class EditRefused(Exception):
    """A plain one-line refusal; the command exits `USAGE` and changes nothing."""


def find(doc: dict, entry_id: str) -> int:
    """Index of the entry with this id, or a refusal naming it."""
    for index, entry in enumerate(doc["entries"]):
        if entry["id"] == entry_id:
            return index
    raise EditRefused(f"no queue entry {entry_id} (make chain-queue lists the ids)")


def check_position(value: int, low: int, high: int, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise EditRefused(f"{what} must be a whole number from {low} to {high} (positions start at 1), got {value}")
    return value


def check_reason(reason: str | None, what: str) -> str:
    text = (reason or "").strip()
    if not text:
        raise EditRefused(f"{what} must say why, in one line")
    if len(text) > doc_rules.HOLD_MAX or "\n" in text or "\r" in text:
        raise EditRefused(f"{what} must be one line of at most {doc_rules.HOLD_MAX} characters")
    return text


def state_word(entry: dict) -> str:
    if entry["refused"] is not None:
        return "refused"
    return "held" if entry["hold"] else "queued"


def dependents(doc: dict, plan: str) -> list[dict]:
    """The entries that wait for this plan."""
    return [e for e in doc["entries"] if any(w["plan"] == plan for w in e["waits_for"])]


def cycle_through(doc: dict, plan: str, after: list[str]) -> str | None:
    """The plans of a loop that adding `plan` waiting for `after` would close among queued entries, or None. An entry can
    wait for a plan that is not queued yet, so a queued entry may already wait for `plan`."""
    waits = {e["plan"]: [w["plan"] for w in e["waits_for"]] for e in doc["entries"]}
    for start in after:
        stack = [(start, [plan, start])]
        seen: set[str] = set()
        while stack:
            current, path = stack.pop()
            if current == plan:
                return " -> ".join(path)
            if current in seen:
                continue
            seen.add(current)
            for nxt in waits.get(current, []):
                stack.append((nxt, [*path, nxt]))
    return None


def new_entry(entry_id: str, kind: str, plan: str, from_stage: str | None, request: str | None, after: list[tuple[str, str]],
              hold: str | None, stamp: int) -> dict:
    return {"id": entry_id, "kind": kind, "plan": plan, "from_stage": from_stage, "request": request,
            "waits_for": [{"kind": k, "plan": p} for k, p in after], "hold": hold, "added_at": stamp,
            "refused": None, "last_hold": None}


def insert(doc: dict, entry: dict, at: int | None) -> int:
    """Insert at a 1-based position (the end when None); returns the position."""
    size = len(doc["entries"])
    position = size + 1 if at is None else check_position(at, 1, size + 1, "--at")
    doc["entries"].insert(position - 1, entry)
    return position


def move(doc: dict, entry_id: str, to: int) -> tuple[dict, int]:
    index = find(doc, entry_id)
    position = check_position(to, 1, len(doc["entries"]), "the position")
    entry = doc["entries"].pop(index)
    doc["entries"].insert(position - 1, entry)
    return entry, position


def release(entry: dict) -> str:
    """Clear what a release clears on this entry and say what it did. A refusal is cleared without the user's hold; the
    hold goes only with a release on an entry that is not refused."""
    label = f"{entry['id']} ({entry['plan']})"
    if entry["refused"] is not None:
        entry["refused"] = None
        entry["last_hold"] = None
        if entry["hold"]:
            return (f"released the refusal of {label}: it is still held by you ({entry['hold']}); "
                    "run the release again to lift the hold")
        return f"released the refusal of {label}: it is queued and will be tried again"
    if entry["hold"] or entry["last_hold"] is not None:
        had_hold = bool(entry["hold"])
        entry["hold"] = None
        entry["last_hold"] = None
        return f"released {label}: " + ("your hold is lifted" if had_hold else "the watcher's last hold note is cleared") \
            + "; it is queued"
    return f"nothing to release for {label}: it is not refused or held"


def released(entry_before: dict) -> bool:
    """True when `release` on this entry changes it (so the queue must be saved)."""
    return entry_before["refused"] is not None or bool(entry_before["hold"]) or entry_before["last_hold"] is not None


# ----------------------------------------------------------------------------- the screens

def list_lines(view: dict) -> list[str]:
    """The plain `chain-queue` screen from `queue_view`'s data: one block per entry, in queue order."""
    if view["damaged"]:
        return [doc_rules.DAMAGED_TEXT]
    rows = view["rows"]
    lines = []
    if view["held"]:
        lines.append(f"the whole queue is held: {view['held']}")
    if not rows:
        return [*lines, "the queue is empty (make chain-queue-add PLAN=<repo>/<plan> adds to it)"]
    lines.append(f"{len(rows)} queued, in the order they start:")
    for row in rows:
        start = f" from {row['from_stage']}" if row["from_stage"] else ""
        lines.append(f"{row['position']:>3}. {row['id']}  {row['plan']}{start}  [{row['status']}]")
        waits = ", ".join(f"{w['plan']} ({w['state']})" for w in row["waits_for"]) or "nothing"
        lines.append(f"       waits for: {waits}")
        lines.append(f"       why: {row['why']}")
    return lines
