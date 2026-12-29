#!/usr/bin/env python3
"""hostq.sh peaks: a read-only per-group summary of $HOSTQ_DIR/peaks.jsonl (and its .1 generation).

usage: hostq_peaks.py --state <dir> [--group G] [--last N] [--json]

Totals (`max_total_kib`, `median_total_kib`) cover rc == 0 rows only, so a preempted or OOM-killed run's truncated
peak cannot skew them; `nonzero_rc` and `max_total_kib_all` expose the rest. It reads only the history file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_LAST = 20
USAGE = "usage: hostq_peaks.py --state <dir> [--group G] [--last N] [--json]"


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def valid_row(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    group = row.get("group")
    if not isinstance(group, str) or not group:
        return False
    return is_int(row.get("peak_kib")) and is_int(row.get("total_kib"))


def read_rows(state: Path) -> list[dict]:
    out: list[dict] = []
    for name in ("peaks.jsonl.1", "peaks.jsonl"):
        try:
            text = (state / name).read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if valid_row(row):
                out.append(row)
    return sorted(out, key=lambda r: r["epoch"] if is_int(r.get("epoch")) else 0)


def median_floor(values: list[int]) -> int:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


def int_values(rows: list[dict], key: str) -> list[int]:
    return [r[key] for r in rows if is_int(r.get(key))]


def summarize(group: str, rows: list[dict]) -> dict:
    ok_totals = [r["total_kib"] for r in rows if r.get("rc") == 0]
    ctrs = int_values(rows, "ctr_kib")
    avails = int_values(rows, "min_avail_kib")
    newest = rows[-1]
    need = newest.get("mem_need_kib")
    return {
        "group": group,
        "runs": len(rows),
        "max_total_kib": max(ok_totals) if ok_totals else None,
        "median_total_kib": median_floor(ok_totals) if ok_totals else None,
        "max_total_kib_all": max(r["total_kib"] for r in rows),
        "nonzero_rc": sum(1 for r in rows if r.get("rc") != 0),
        "max_ctr_kib": max(ctrs) if ctrs else None,
        "min_avail_kib": min(avails) if avails else None,
        "latest_need_kib": need if is_int(need) else None,
        "latest_epoch": newest.get("epoch") if is_int(newest.get("epoch")) else None,
    }


def build_report(rows: list[dict], group: str | None, last: int) -> dict:
    by_group: dict[str, list[dict]] = {}
    for row in rows:
        by_group.setdefault(row["group"], []).append(row)
    names = sorted(by_group)
    if group is not None:
        names = [n for n in names if n == group]
    groups = [summarize(n, by_group[n][-last:]) for n in names]
    return {"groups": groups, "rows_read": len(rows)}


def kib_human(kib: int | None) -> str:
    if kib is None:
        return "-"
    if kib >= 1048576:
        tenths = kib * 10 // 1048576
        return f"{tenths // 10}.{tenths % 10}G"
    return f"{kib // 1024}M"


def render_text(report: dict) -> str:
    groups = report["groups"]
    if not groups:
        return "(no recorded job memory peaks)"
    head = ["GROUP", "RUNS", "MAX", "MEDIAN", "MAX-ALL", "NONZERO", "CTR-MAX", "MIN-AVAIL", "NEED"]
    table = [head]
    for g in groups:
        table.append(
            [
                g["group"],
                str(g["runs"]),
                kib_human(g["max_total_kib"]),
                kib_human(g["median_total_kib"]),
                kib_human(g["max_total_kib_all"]),
                str(g["nonzero_rc"]),
                kib_human(g["max_ctr_kib"]),
                kib_human(g["min_avail_kib"]),
                kib_human(g["latest_need_kib"]),
            ]
        )
    widths = [max(len(r[i]) for r in table) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in table)


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError(text)
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="hostq_peaks.py", add_help=False)
    parser.add_argument("--state", required=True)
    parser.add_argument("--group")
    parser.add_argument("--last", default=str(DEFAULT_LAST))
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
        last = positive_int(args.last)
    except (SystemExit, ValueError):
        print(USAGE, file=sys.stderr)
        return 2
    report = build_report(read_rows(Path(args.state)), args.group, last)
    print(json.dumps(report) if args.json else render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
