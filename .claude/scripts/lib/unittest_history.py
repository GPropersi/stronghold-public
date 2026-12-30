#!/usr/bin/env python3
"""Stronghold test timing history: durable append-only store (written by unittest_parallel.py) and a report.

usage: unittest_history.py [--file PATH] [--last N] [--module FILE] [--all-scopes] [--json]
       unittest_history.py [--file PATH] --import-logs GLOB

The history is one JSON object per line in ${XDG_STATE_HOME:-~/.local/state}/stronghold-tests/history.jsonl
(env UNITTEST_PARALLEL_HISTORY overrides). Appends take an exclusive flock on `<history>.lock`; the file rotates
to `history.jsonl.1` (one generation) past 20 MiB, and the report reads `.1` before the live file. The report is
read-only; only --import-logs writes (idempotent: dedupe key source + epoch + tests).
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1
HISTORY_ENV = "UNITTEST_PARALLEL_HISTORY"
ROTATE_BYTES = 20 * 1024 * 1024
LOCK_WAIT_SEC = 10.0
LOCK_POLL_SEC = 0.05
DEFAULT_LAST = 15
TOP_SLOWEST = 10
TOP_GROWTH = 5
MIN_PRIOR_POINTS = 3
FULL_MIN_TESTS = 1000  # a legacy scripts-test log below this ran a PATTERN subset
LEGACY_NAME_RE = re.compile(r"^suite-(?P<slug>.+)-(?P<epoch>\d{9,11})-(?P<pid>\d+)\.txt$")
RAN_RE = re.compile(r"^Ran (\d+) tests? in ([0-9.]+)s", re.M)
VERDICT_RE = re.compile(r"^(OK|FAILED)( \(.*\))?$", re.M)
PAIR_RE = re.compile(r"(\w+(?: \w+)?)=(\d+)")
START_WORKERS_RE = re.compile(r"^unittest-parallel start:.* workers=(\d+)", re.M)
END_SUM_RE = re.compile(r"^unittest-parallel end:.* module-sum=([0-9.]+)s", re.M)


def history_path() -> Path:
    override = os.environ.get(HISTORY_ENV)
    if override:
        return Path(override)
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "stronghold-tests" / "history.jsonl"


def rotated_path(path: Path) -> Path:
    return path.with_name(path.name + ".1")


# --- writing --------------------------------------------------------------------------------------------------


def acquire_lock(lock_path: Path) -> int:
    """Exclusive flock on lock_path, polling until LOCK_WAIT_SEC; returns the fd or raises TimeoutError."""
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + LOCK_WAIT_SEC
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError(f"lock {lock_path} busy for {LOCK_WAIT_SEC:g}s") from None
            time.sleep(LOCK_POLL_SEC)


def append_line(path: Path, line: bytes) -> None:
    """Rotate when over the size limit, then one os.write of the full line; caller holds the lock."""
    try:
        if path.stat().st_size > ROTATE_BYTES:
            os.replace(path, rotated_path(path))
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def append_records(path: Path, records: list[dict]) -> str | None:
    """Append every record (one write each) under the lock; returns None on success or the failure reason."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = acquire_lock(path.with_name(path.name + ".lock"))
    except (OSError, TimeoutError) as exc:
        return str(exc)
    try:
        for record in records:
            append_line(path, (json.dumps(record, separators=(",", ":")) + "\n").encode())
    except OSError as exc:
        return str(exc)
    finally:
        os.close(lock_fd)  # closing the descriptor drops the flock
    return None


# --- reading --------------------------------------------------------------------------------------------------


def is_num(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def valid_row(row: object) -> bool:
    return isinstance(row, dict) and is_num(row.get("epoch")) and isinstance(row.get("scope"), str)


def read_rows(path: Path) -> tuple[list[dict], int]:
    """(rows sorted by epoch, count of unreadable lines); the .1 generation is read first."""
    rows: list[dict] = []
    skipped = 0
    for name in (rotated_path(path), path):
        try:
            text = name.read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if valid_row(row):
                rows.append(row)
            else:
                skipped += 1
    return sorted(rows, key=lambda r: r["epoch"]), skipped


def module_times(row: dict) -> dict[str, dict]:
    mods = row.get("modules")
    if not isinstance(mods, dict):
        return {}
    return {k: v for k, v in mods.items() if isinstance(v, dict) and is_num(v.get("s"))}


def pct_change(latest: float, base: float) -> float | None:
    return None if base <= 0 else (latest - base) / base * 100.0


def module_summary(name: str, rows: list[dict]) -> dict | None:
    """Latest time of a module (newest row that has it) vs the median of the earlier rows that have it."""
    points = [module_times(r)[name]["s"] for r in rows if name in module_times(r)]
    if not points:
        return None
    latest, prior = points[-1], points[:-1]
    median = statistics.median(prior) if prior else None
    return {
        "module": name,
        "latest_s": latest,
        "median_prior_s": median,
        "prior_points": len(prior),
        "change_pct": None if median is None else pct_change(latest, median),
    }


def budget_headroom(row: dict | None) -> dict:
    if row is None or not is_num(row.get("budget_s")) or row["budget_s"] <= 0 or not is_num(row.get("sum_s")):
        return {"budget_s": None, "used_s": None, "used_pct": None, "headroom_s": None}
    limit, used = row["budget_s"], row["sum_s"]
    return {"budget_s": limit, "used_s": used, "used_pct": used / limit * 100.0, "headroom_s": limit - used}


def run_summary(row: dict) -> dict:
    keys = ("ts", "epoch", "sha", "dirty", "result", "tests", "wall_s", "sum_s", "workers", "psi_start", "source")
    out = {k: row.get(k) for k in keys}
    out["budget_pct"] = budget_headroom(row)["used_pct"]
    return out


def build_report(rows: list[dict], last: int) -> dict:
    latest_row = rows[-1] if rows else None
    with_modules = [r for r in rows if module_times(r)]
    newest = module_times(with_modules[-1]) if with_modules else {}
    summaries = [s for s in (module_summary(n, rows) for n in newest) if s is not None]
    slowest = sorted(summaries, key=lambda s: -s["latest_s"])[:TOP_SLOWEST]
    growing = [s for s in summaries if s["prior_points"] >= MIN_PRIOR_POINTS and s["median_prior_s"] is not None]
    growing = [s for s in growing if s["latest_s"] > s["median_prior_s"]]
    growing.sort(key=lambda s: -(s["latest_s"] - s["median_prior_s"]))
    return {
        "runs": [run_summary(r) for r in rows[-last:]],
        "slowest": slowest,
        "growth": growing[:TOP_GROWTH],
        "growth_needs_prior_points": MIN_PRIOR_POINTS,
        "budget": budget_headroom(latest_row),
    }


def build_module_report(rows: list[dict], name: str, last: int) -> dict:
    runs = []
    for r in rows:
        mod = module_times(r).get(name)
        if mod is not None:
            runs.append({"ts": r.get("ts"), "sha": r.get("sha"), "s": mod["s"], "tests": mod.get("tests")})
    return {"module": name, "runs": runs[-last:]}


# --- rendering ------------------------------------------------------------------------------------------------


def fmt_num(value: object, spec: str = ".1f") -> str:
    return format(value, spec) if is_num(value) else "-"


def local_stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")


def table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]


def runs_lines(summaries: list[dict]) -> list[str]:
    head = ["DATE", "SHA", "RESULT", "TESTS", "WALL", "SUM", "WORKERS", "PSI", "BUDGET"]
    body = [head]
    for s in summaries:
        sha = s["sha"] if isinstance(s["sha"], str) else "-"
        pct = s["budget_pct"]
        body.append(
            [
                local_stamp(s["epoch"]),
                sha[:8],
                str(s["result"] or "-"),
                fmt_num(s["tests"], "d"),
                fmt_num(s["wall_s"]),
                fmt_num(s["sum_s"]),
                fmt_num(s["workers"], "d"),
                fmt_num(s["psi_start"], ".2f"),
                "-" if pct is None else f"{pct:.0f}%",
            ]
        )
    return table(body)


def module_lines(items: list[dict]) -> list[str]:
    body = [["MODULE", "LATEST", "MEDIAN-PRIOR", "CHANGE"]]
    for s in items:
        change = s["change_pct"]
        body.append(
            [
                s["module"],
                fmt_num(s["latest_s"]),
                fmt_num(s["median_prior_s"]),
                "-" if change is None else f"{change:+.0f}%",
            ]
        )
    return table(body)


def render_text(report: dict, skipped: int) -> str:
    out = [f"last {len(report['runs'])} runs (oldest first):"]
    out += runs_lines(report["runs"]) if report["runs"] else ["  (no runs in this scope)"]
    out += ["", f"slowest {TOP_SLOWEST} modules (latest vs median of earlier runs, seconds):"]
    out += module_lines(report["slowest"]) if report["slowest"] else ["  (no per-module times recorded)"]
    out += ["", f"fastest-growing {TOP_GROWTH} modules (absolute growth, >= {MIN_PRIOR_POINTS} prior runs each):"]
    out += module_lines(report["growth"]) if report["growth"] else ["  (none: not enough prior runs or no growth)"]
    b = report["budget"]
    out.append("")
    if b["budget_s"] is None:
        out.append("budget: off or not recorded in the latest run")
    else:
        out.append(
            f"budget: {b['used_s']:.0f}s of {b['budget_s']}s ({b['used_pct']:.0f}%), headroom {b['headroom_s']:.0f}s"
        )
    if skipped:
        out.append(f"skipped {skipped} unreadable lines")
    return "\n".join(out)


def render_module_text(report: dict, skipped: int) -> str:
    out = [f"module {report['module']}:"]
    body = [["DATE", "SHA", "TIME", "TESTS"]]
    for r in report["runs"]:
        stamp = "-" if not isinstance(r["ts"], str) else r["ts"].replace("T", " ")[:16]
        body.append([stamp, str(r["sha"] or "-")[:8], fmt_num(r["s"]), fmt_num(r["tests"], "d")])
    out += table(body) if report["runs"] else ["  (no runs include this module)"]
    if skipped:
        out.append(f"skipped {skipped} unreadable lines")
    return "\n".join(out)


# --- legacy log import ----------------------------------------------------------------------------------------


def legacy_row(path: Path, text: str) -> dict | None:
    """One history row from a run-suite log, or None when it is not an importable full run."""
    name = LEGACY_NAME_RE.match(path.name)
    ran = RAN_RE.findall(text)
    if name is None or not ran:
        return None
    slug = name.group("slug")
    tests, seconds = int(ran[-1][0]), float(ran[-1][1])
    if not (slug.endswith("scripts-check") or (slug.endswith("scripts-test") and tests >= FULL_MIN_TESTS)):
        return None
    verdicts = VERDICT_RE.findall(text)
    verdict = verdicts[-1][0] if verdicts else "FAILED"
    counts = {k: int(v) for k, v in PAIR_RE.findall(verdicts[-1][1])} if verdicts else {}
    workers = START_WORKERS_RE.findall(text)
    module_sum = END_SUM_RE.findall(text)
    epoch = int(name.group("epoch"))
    return {
        "schema": SCHEMA,
        "ts": datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds"),
        "epoch": epoch,
        "host": None,
        "source": "legacy-log",
        "scope": "full",
        "pattern": None,
        "k": None,
        "sha": None,
        "dirty": None,
        "result": "pass" if verdict == "OK" else "fail",
        "rc": None,
        "tests": tests,
        "failures": counts.get("failures"),
        "errors": counts.get("errors"),
        "skipped": counts.get("skipped", 0) if verdicts else None,
        "wall_s": seconds,
        "sum_s": float(module_sum[-1]) if module_sum else seconds,
        "workers": int(workers[-1]) if workers else 1,
        "workers_reason": None,
        "psi_start": None,
        "psi_end": None,
        "budget_s": None,
        "budget_over": None,
        "modules": {},
    }


def import_logs(pattern: str, path: Path) -> str:
    existing, _ = read_rows(path)
    seen = {(r.get("source"), r.get("epoch"), r.get("tests")) for r in existing}
    fresh: list[dict] = []
    skipped = duplicates = 0
    for name in sorted(glob.glob(pattern)):
        try:
            row = legacy_row(Path(name), Path(name).read_text(errors="replace"))
        except OSError:
            row = None
        if row is None:
            skipped += 1
            continue
        key = (row["source"], row["epoch"], row["tests"])
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        fresh.append(row)
    fresh.sort(key=lambda r: r["epoch"])
    failure = append_records(path, fresh) if fresh else None
    if failure:
        return f"import failed: {failure}"
    return f"imported {len(fresh)} rows, skipped {skipped} logs (not a full run), {duplicates} already present"


# --- CLI ------------------------------------------------------------------------------------------------------


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="unittest_history.py", description=__doc__.splitlines()[0])
    p.add_argument("--file", type=Path)
    p.add_argument("--last", type=positive_int, default=DEFAULT_LAST)
    p.add_argument("--module", metavar="FILE")
    p.add_argument("--all-scopes", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--import-logs", metavar="GLOB")
    return p


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    path = args.file or history_path()
    if args.import_logs:
        print(import_logs(args.import_logs, path))
        return 0
    rows, skipped = read_rows(path)
    if not rows and not skipped:
        print(json.dumps({"path": str(path), "runs": []}) if args.json else f"no history yet at {path}")
        return 0
    if not args.all_scopes:
        rows = [r for r in rows if r.get("scope") == "full"]
    if args.module:
        report = build_module_report(rows, args.module, args.last)
        print(json.dumps({**report, "skipped_lines": skipped}) if args.json else render_module_text(report, skipped))
        return 0
    report = build_report(rows, args.last)
    if args.json:
        print(json.dumps({**report, "skipped_lines": skipped}))
    else:
        print(render_text(report, skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
