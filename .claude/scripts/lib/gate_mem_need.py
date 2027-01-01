#!/usr/bin/env python3
"""The stronghold gate's memory request, computed from hostq's recorded peaks.

    gate_mem_need.py [--peaks <path>]     prints e.g. `4.5G`

Twice the largest `total_kib` of the last 10 successful `stronghold-gate/code` runs (rc 0, longer than 60 s),
rounded up to 0.5G, never below 3G or above 6G. No usable rows or an unreadable file: `6G` (the old fixed value).
`--peaks` is a `peaks.jsonl` path (its directory is read, with the rotated `.1` generation); default
`$HOSTQ_DIR/peaks.jsonl` (HOSTQ_DIR defaults like hostq.sh).
"""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

import hostq_peaks

GROUP = "stronghold-gate/code"
LAST = 10
MIN_DURATION_S = 60
FLOOR_HALF_G = 6    # 3G in 0.5G units
CAP_HALF_G = 12     # 6G
KIB_PER_HALF_G = 512 * 1024
FALLBACK = "6G"
USAGE = "usage: gate_mem_need.py [--peaks <path>]"


def state_dir() -> Path:
    env = os.environ.get("HOSTQ_DIR")
    if env:
        return Path(env)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "hostq"


def duration(row: dict) -> float:
    value = row.get("duration")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def usable(row: dict) -> bool:
    return row.get("group") == GROUP and row.get("rc") == 0 and duration(row) > MIN_DURATION_S


def format_half_g(units: int) -> str:
    return f"{units // 2}G" if units % 2 == 0 else f"{units // 2}.5G"


def mem_need(rows: list[dict]) -> str:
    chosen = [r for r in rows if usable(r)][-LAST:]
    if not chosen:
        return FALLBACK
    largest = max(r["total_kib"] for r in chosen)
    units = math.ceil(2 * largest / KIB_PER_HALF_G)
    return format_half_g(min(CAP_HALF_G, max(FLOOR_HALF_G, units)))


def main(argv: list[str]) -> int:
    peaks = state_dir() / "peaks.jsonl"
    if argv:
        if len(argv) != 2 or argv[0] != "--peaks":
            print(USAGE, file=sys.stderr)
            return 2
        peaks = Path(argv[1])
    try:
        # read_rows reads `peaks.jsonl` and its rotated `.1` generation from the state dir.
        rows = hostq_peaks.read_rows(peaks.parent)
    except (OSError, ValueError, TypeError, KeyError):
        rows = []
    print(mem_need(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
