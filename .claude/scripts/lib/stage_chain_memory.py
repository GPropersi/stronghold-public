#!/usr/bin/env python3
"""The claude.slice memory record: every few minutes the tick appends one bounded line of how much memory the Claude
sessions use, how often the slice hit its soft limit, and how many chains were watching a session. `stage-chain.sh memory`
reads it back; it is the input to the 4 to 5 `max_active` decision. Nothing here ever changes a chain."""

from __future__ import annotations

import stage_chain
import stage_chain_store as store
import stage_chain_world as world

UNREADABLE = "claude.slice memory not readable"
GIB = 1024 ** 3


def configured_max_active(config: dict) -> int:
    value = config.get("max_active")
    ok = stage_chain.is_int(value) and 1 <= value <= stage_chain.MAX_ACTIVE_CEILING
    return value if ok else stage_chain.LIMITS["max_active"]


def active_count(chains: list[dict]) -> int:
    """What `max_active` limits: chains watching one launched session. A parked or waiting-merge chain is not counted."""
    return sum(1 for chain in chains if chain.get("state") in stage_chain.WATCHING)


def high_delta(previous: dict | None, high: int) -> int | None:
    """Hits since the previous record; None with no previous record or when the counter went down (reboot, slice restart)."""
    if previous is None or not stage_chain.is_int(previous.get("high")):
        return None
    delta = high - previous["high"]
    return delta if delta >= 0 else None


def build_record(stamp: int, reading: dict, previous: dict | None, chains: list[dict], config: dict) -> dict:
    return {"ts": stamp, "current": reading["current"], "high": reading["high"],
            "high_delta": high_delta(previous, reading["high"]), "active": active_count(chains),
            "max_active": configured_max_active(config)}


def record_pass(stamp: int, chains: list[dict], config: dict) -> str | None:
    """Append a record when the last one is at least MEMORY_RECORD_EVERY seconds old. Returns an error text (the caller logs
    it, rate limited) when the reading or the file failed; never raises."""
    try:
        previous = store.read_last_memory()
        if previous is not None and 0 <= stamp - previous["ts"] < stage_chain.MEMORY_RECORD_EVERY:
            return None
        reading = world.read_claude_slice()
        if reading is None:
            return UNREADABLE
        store.append_memory(build_record(stamp, reading, previous, chains, config))
    except Exception as exc:  # noqa: BLE001 - a memory record must never stop the watcher
        return f"memory record failed: {type(exc).__name__}: {exc}"[:300]
    return None


def report(hours: int, stamp: int) -> str:
    """Peak `current`, total `high_delta` and the share of records at or over MEMORY_HIGH_BYTES, grouped by `active`."""
    records = [r for r in store.read_memory_records(stamp - hours * 3600)
               if stage_chain.is_int(r.get("current")) and stage_chain.is_int(r.get("active"))]
    if not records:
        return "no memory records yet"
    groups: dict[int, list[dict]] = {}
    for record in records:
        groups.setdefault(record["active"], []).append(record)
    lines = [f"claude.slice memory, last {hours} h, {len(records)} records (high = {stage_chain.MEMORY_HIGH_BYTES // GIB} GiB)",
             f"active  records  peak GiB  high hits  share >= {stage_chain.MEMORY_HIGH_BYTES // GIB} GiB"]
    for active in sorted(groups):
        rows = groups[active]
        peak = max(r["current"] for r in rows) / GIB
        hits = sum(r["high_delta"] for r in rows if stage_chain.is_int(r.get("high_delta")) and r["high_delta"] > 0)
        over = sum(1 for r in rows if r["current"] >= stage_chain.MEMORY_HIGH_BYTES)
        lines.append(f"{active:>6}  {len(rows):>7}  {peak:>8.2f}  {hits:>9}  {100 * over / len(rows):>13.0f}%")
    return "\n".join(lines)
