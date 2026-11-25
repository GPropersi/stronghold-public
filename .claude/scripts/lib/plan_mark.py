#!/usr/bin/env python3
"""Stamp a plan step's start or finish with the real clock time, safely.

Usage: plan_mark.py <repo>/<plan> start|done <N>

Adds `**Started:** <ts>` / `**Done:** <ts>` (ISO-8601 local time with offset, seconds) to step N of the plan
`$PLANS_DIR/<repo>/{open,completed}/<topic>/<plan>.md` (open/ wins; PLANS_DIR default <stronghold>/plans).
Each stamp appears at most once per step: first write wins, a re-run changes nothing. Writes are serialized by an
exclusive flock on $PLAN_MARK_LOCK (default /tmp/claude/plan-mark.lock, 10 s bounded wait) and atomic.
Stdout: `marked <verb> step N` or `already marked <verb> step N`, plus `; rolled up to <repo>/<master> step M` when
`start` also wrote the master step (the sub-plan's `**Master plan:**` backref; retried on every `start`).
Exit: 0 ok | 2 usage | 3 malformed existing stamp | 4 plan or step not found | 5 ambiguous plan name |
6 lock timeout or lock/temp/chmod/replace OSError.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import plan_activity_log  # noqa: E402
import plan_naming  # noqa: E402
import plan_parse  # noqa: E402
from plan_lock import (  # noqa: E402,F401  (re-exported: plan_mark.locked_rewrite, .LockError, ... stay valid)
    DEFAULT_LOCK,
    LOCK_ENV,
    LOCK_POLL_S,
    LOCK_TIMEOUT_S,
    LockError,
    LockTimeout,
    WriteError,
    locked_rewrite,
)

VERBS = ("start", "done")
LABELS = {"start": "Started", "done": "Done"}
SPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
FIELD_RES = (plan_parse.SUBPLAN_RE, plan_parse.BRANCH_RE, plan_parse.STATUS_RE)
STRICT = {"start": plan_parse.STARTED_RE, "done": plan_parse.DONE_RE}
H2_RE = re.compile(r"^## ")
NON_BRANCHES = ("", "main", "none")


class PlanNotFound(LookupError):
    """No plan file, or no step N, matched."""


class AmbiguousPlan(LookupError):
    def __init__(self, candidates: list[Path]) -> None:
        super().__init__("ambiguous plan name: " + ", ".join(str(c) for c in candidates))
        self.candidates = candidates


class MalformedStamp(ValueError):
    """An existing stamp line has an empty, spaced or non-ISO value."""


def default_plans_dir() -> Path:
    env = os.environ.get("PLANS_DIR")
    return Path(env) if env else Path(__file__).resolve().parents[3] / "plans"


def resolve_plan(plans_dir: Path, spec: str) -> Path:
    """Resolve `<repo>/<plan>` like plan-status.sh: open/ wins over completed/; >1 match in the winner is ambiguous."""
    if not SPEC_RE.fullmatch(spec):
        raise ValueError(f"expected <repo>/<plan>, got {spec!r}")
    repo, name = spec.split("/")
    for state in plan_parse.STATES:
        matches = sorted((plans_dir / repo / state).glob(f"*/{name}.md"))
        if len(matches) > 1:
            raise AmbiguousPlan(matches)
        if matches:
            return matches[0]
    raise PlanNotFound(f"plan not found: {spec} (looked under {plans_dir}/{repo}/{{open,completed}}/<topic>/)")


def _find_step(lines: list[str], n: int) -> tuple[int, int]:
    """Return (heading index, end index exclusive) of step N, mirroring parse_plan's fence/Progress exclusions."""
    _front, body_start = plan_parse._split_frontmatter(lines)
    fence: str | None = None
    section = ""
    start: int | None = None
    for index in range(body_start, len(lines)):
        line = lines[index]
        fenced = plan_parse.FENCE_RE.match(line)
        if fence is not None:
            if fenced and fenced.group(1)[0] == fence[0] and len(fenced.group(1)) >= len(fence):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            continue
        boundary = False
        if H2_RE.match(line):
            section = line[2:].strip().lower()
            boundary = True
        elif section != "progress tracking" and plan_parse.STEP_PREFIX_RE.match(line):
            found = plan_parse.STEP_RE.match(line)
            if found:
                boundary = True
                if start is None and int(found.group(1)) == n:
                    start = index
                    continue
        if boundary and start is not None:
            return start, index
    if start is None:
        raise PlanNotFound(f"no step {n} in plan")
    return start, len(lines)


def stamp_step(text: str, n: int, verb: str, ts: str) -> str | None:
    """Return text with step N's stamp added, or None when already stamped.

    Raises PlanNotFound (no step N) or MalformedStamp (existing stamp with a bad value).
    """
    label = LABELS[verb]
    lines = text.split("\n")
    head, end = _find_step(lines, n)
    prefix = f"**{label}:**"
    fence: str | None = None
    anchor = head
    started_at: int | None = None
    summarizing = False
    for index in range(head + 1, end):
        line = lines[index]
        fenced = plan_parse.FENCE_RE.match(line)
        if fence is not None:
            if fenced and fenced.group(1)[0] == fence[0] and len(fenced.group(1)) >= len(fence):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            summarizing = False
            continue
        if line.startswith(prefix):
            if not STRICT[verb].match(line) or plan_parse.parse_stamp(STRICT[verb].match(line).group(1)) is None:
                raise MalformedStamp(f"malformed **{label}:** stamp in step {n}: {line!r}")
            return None
        if plan_parse.STARTED_RE.match(line) or line.startswith("**Started:**"):
            started_at = index
        if any(regex.match(line) for regex in FIELD_RES):
            anchor = index
            summarizing = False
        elif plan_parse.SUMMARY_RE.match(line.strip()):
            summarizing = True
        elif summarizing and not plan_parse.SUMMARY_BULLET_RE.match(line) and line.strip():
            summarizing = False
    if verb == "done" and started_at is not None:
        anchor = started_at
    elif anchor > head and _inside_summary(lines, head, anchor):
        anchor = _after_summary(lines, anchor, end)
    lines.insert(anchor + 1, f"{prefix} {ts}")
    return "\n".join(lines)


def _inside_summary(lines: list[str], head: int, anchor: int) -> bool:
    """True when the anchor field line sits between a `**Summary:**` head and its bullets."""
    for index in range(anchor - 1, head, -1):
        line = lines[index]
        if plan_parse.SUMMARY_RE.match(line.strip()):
            return True
        if line.strip() and not plan_parse.SUMMARY_BULLET_RE.match(line):
            return False
    return False


def _after_summary(lines: list[str], anchor: int, end: int) -> int:
    index = anchor
    while index + 1 < end and plan_parse.SUMMARY_BULLET_RE.match(lines[index + 1]):
        index += 1
    return index


def now_stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def match_master_step(
    master_doc: plan_parse.PlanDoc, master_path: str | Path, sub_path: str | Path, sub_branch: str | None
) -> plan_parse.Step | None:
    """The master step that owns the sub-plan at `sub_path`, or None.

    Sub-plan link first (it must resolve to the sub-plan's real path); only for a step whose link is absent or the
    literal `none`, fall back to `**Branch:**` equal to `sub_branch`. A dangling link never falls back.
    Keep in step with `plan_lifecycle.Reconciler.find_sub` (reimplemented here because plan_lifecycle imports
    plan_mark). find_sub scans only the master's own topic folder (`Store.plan_files(master.parent)`), so the two
    matchers can differ for cross-topic masters.
    """
    real_sub = Path(sub_path).resolve()
    for step in master_doc.steps:
        link = step.sub_plan_link
        if link and link != "none":
            found = plan_parse.resolve_link(master_path, link)
            if found.kind != "dangling" and found.path is not None and found.path.resolve() == real_sub:
                return step
            continue
        if step.branch is not None and step.branch not in NON_BRANCHES and step.branch == sub_branch:
            return step
    return None


def _sub_stem(path: Path, doc: plan_parse.PlanDoc, step: plan_parse.Step) -> str | None:
    """Stem of the sibling sub-plan `match_master_step` ties to this master step, or None.

    Keep in step with `plan_activity._subplan_stem` / `stamp_events` (plan_mark must not import plan_activity), so a
    script-written event gets the same kind and detail the reconciler computes.
    """
    link = step.sub_plan_link
    candidates: list[Path] = []
    if link and link != "none":
        found = plan_parse.resolve_link(path, link)
        if found.kind != "dangling" and found.path is not None and found.path.suffix == ".md":
            candidates = [found.path]
    else:
        candidates = [
            p for p in sorted(path.parent.glob("*.md")) if p != path and p.is_file() and plan_naming.valid_segment(p.stem)
        ]
    for candidate in candidates:
        try:
            branch = plan_parse.parse_plan(candidate).frontmatter.get("branch")
        except OSError:
            continue
        if match_master_step(doc, path, candidate, branch) is step:
            return candidate.stem
    return None


def activity_records(
    path: Path, n: int, verb: str, ts: str | None = None, with_impl: bool = False, sub_stem: str | None = None
) -> list[dict]:
    """Activity-log records for the stamp just written on step N of the plan at `path` (verb `start` or `done`).

    Reads the plan file as it stands now. Returns [] for a plan whose kind is None, a missing step or an unparseable
    stamp. `ts` overrides the file's stamp value; `with_impl` adds `implementation-started` when this is the plan's
    only parseable Started stamp; `sub_stem` is the sub-plan stem a roll-up already resolved (used for a roll-up master).
    Never writes. May raise (unreadable file); callers wrap it.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    doc = plan_parse.parse_plan(path)
    plan_kind = plan_naming.kind(path, doc, lines)
    if plan_kind is None:
        return []
    step = next((s for s in doc.steps if s.n == n), None)
    if step is None:
        return []
    value = ts or (step.started if verb == "start" else step.done_at)
    parsed = plan_parse.parse_stamp(value)
    if parsed is None:
        return []
    value = (value or "").strip()
    epoch = int(parsed.timestamp())
    is_rollup = plan_kind == "master" and plan_parse.reconcile_skip_reason(doc, path) is None
    sub = (sub_stem or _sub_stem(path, doc, step)) if is_rollup else None
    word = "started" if verb == "start" else "done"
    kind = f"subplan-{word}" if sub else f"step-{word}"
    repo, topic, state = path.parents[2].name, path.parent.name, path.parents[1].name
    title = plan_naming.short_title(doc) or plan_naming.title(lines, path.stem) or path.stem
    step_state = "done" if plan_parse.parse_stamp(step.done_at) is not None else "open"
    events = [
        plan_activity_log.Event(value, epoch, kind, repo, topic, path.stem, title, plan_kind, state, step.n, step.title,
                                sub, None, "stamp", step_state)
    ]
    if with_impl and verb == "start":
        others = [s for s in doc.steps if s.n != n and plan_parse.parse_stamp(s.started) is not None]
        if not others:
            events.append(
                plan_activity_log.Event(value, epoch, plan_activity_log.IMPLEMENTATION_STARTED, repo, topic, path.stem,
                                        title, plan_kind, state, step.n, step.title, None, None, "stamp", None)
            )
    return [plan_activity_log.record(event, plan_activity_log.event_id(event, 0)) for event in events]


def log_activity(label: str, plans_dir: Path, records_fn) -> None:
    """Append `records_fn()` to the activity log of `plans_dir`; any failure is a `<label>: activity log:` stderr line."""
    try:
        records = records_fn()
        if records:
            plan_activity_log.append(plan_activity_log.default_log_path(plans_dir), records)
    except Exception as err:  # noqa: BLE001 - the log never fails a stamp; the reconciler heals the gap
        print(f"{label}: activity log: {err}", file=sys.stderr)


def _set_status(text: str, n: int, value: str) -> str:
    """Set (or insert after Branch/Sub-plan, else after the heading) step N's `**Status:**` line."""
    lines = text.split("\n")
    head, end = _find_step(lines, n)
    found: dict[str, int] = {}
    fence: str | None = None
    for index in range(head + 1, end):
        line = lines[index]
        fenced = plan_parse.FENCE_RE.match(line)
        if fence is not None:
            if fenced and fenced.group(1)[0] == fence[0] and len(fenced.group(1)) >= len(fence):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            continue
        for key, regex in (("status", plan_parse.STATUS_RE), ("branch", plan_parse.BRANCH_RE), ("sub", plan_parse.SUBPLAN_RE)):
            if regex.match(line):
                found.setdefault(key, index)
    line = f"**Status:** {value}"
    if "status" in found:
        lines[found["status"]] = line
    else:
        lines.insert(max(found.get("branch", head), found.get("sub", head)) + 1, line)
    return "\n".join(lines)


def roll_up(sub_path: Path) -> str | None:
    """Copy the sub-plan's earliest `**Started:**` to its master step (and flip todo -> in-progress).

    Returns `<master-repo>/<master> step M` when the master write happened, else None (warnings and notes go to
    stderr, never an error). Raises LockError when the master write fails (the sub-plan stamp already stands).
    """
    result = _roll_up(sub_path)
    return result[0] if result else None


def _roll_up(sub_path: Path) -> tuple[str, Path, int] | None:
    """`roll_up` with its identity: (the `<repo>/<master> step M` line, the link-resolved master path, step M)."""
    sub_doc = plan_parse.parse_plan(sub_path)
    if sub_doc.master_plan_link is None:
        return None
    found = plan_parse.resolve_link(sub_path, sub_doc.master_plan_link)
    if found.kind == "dangling" or found.path is None or not found.path.is_file():
        print(f"plan-mark: warning: master plan link {sub_doc.master_plan_link!r} does not resolve; no roll-up", file=sys.stderr)
        return None
    master = found.path
    reason = plan_parse.reconcile_skip_reason(plan_parse.parse_plan(master), master)
    if reason is not None:
        print(f"plan-mark: note: master {master.name} is ignored by reconcile ({reason}); no roll-up", file=sys.stderr)
        return None
    starts = [(parse, step.started) for step in sub_doc.steps if (parse := plan_parse.parse_stamp(step.started)) is not None]
    if not starts:
        return None
    earliest = min(starts, key=lambda pair: pair[0].timestamp())[1]
    sub_branch = sub_doc.frontmatter.get("branch")
    outcome: dict[str, object] = {}

    def fn(text: str) -> str | None:
        doc = plan_parse.parse_text(text, master)
        step = match_master_step(doc, master, sub_path, sub_branch)
        if step is None:
            outcome["nomatch"] = True
            return None
        if plan_parse.parse_stamp(step.started) is not None:
            return None
        new = text
        if step.status is None or step.status.startswith("todo"):
            new = _set_status(new, step.n, "in-progress")
        try:
            stamped = stamp_step(new, step.n, "start", earliest)
        except MalformedStamp as err:
            print(f"plan-mark: note: master roll-up skipped the stamp: {err}", file=sys.stderr)
            stamped = None
        if stamped is not None:
            new = stamped
        outcome["step"] = step.n
        return new if new != text else None

    try:
        wrote = locked_rewrite(master, fn)
    except FileNotFoundError:
        print(f"plan-mark: warning: master plan {master} vanished; no roll-up", file=sys.stderr)
        return None
    if outcome.get("nomatch"):
        print(f"plan-mark: warning: no step of {master.name} matches {sub_path.name}; no roll-up", file=sys.stderr)
        return None
    if not wrote:
        return None
    return f"{master.parents[2].name}/{master.stem} step {outcome['step']}", master, int(str(outcome["step"]))


def main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[2] not in VERBS or not re.fullmatch(r"[0-9]+", argv[3]):
        print(__doc__, file=sys.stderr)
        return 2
    spec, verb, n = argv[1], argv[2], int(argv[3])
    try:
        path = resolve_plan(default_plans_dir(), spec)
    except ValueError as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 2
    except AmbiguousPlan as err:
        print(f"plan-mark: ambiguous plan name {spec}; candidates:", file=sys.stderr)
        for candidate in err.candidates:
            print(f"  {candidate}", file=sys.stderr)
        return 5
    except PlanNotFound as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 4
    ts = now_stamp()
    try:
        changed = locked_rewrite(path, lambda text: stamp_step(text, n, verb, ts))
    except MalformedStamp as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 3
    except PlanNotFound as err:
        print(f"plan-mark: {err} {path}", file=sys.stderr)
        return 4
    except FileNotFoundError as err:
        print(f"plan-mark: plan vanished: {err}", file=sys.stderr)
        return 4
    except LockError as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 6
    line = f"{'marked' if changed else 'already marked'} {verb} step {n}"
    plans_dir = default_plans_dir()
    if changed:  # only after the plan file write succeeded; never fails the command
        log_activity("plan-mark", plans_dir, lambda: activity_records(path, n, verb, ts, with_impl=True))
    if verb == "start":
        try:
            rolled = _roll_up(path)
        except LockError as err:
            print(line)
            print(f"plan-mark: master roll-up failed, retry `start {n}` to heal: {err}", file=sys.stderr)
            return 6
        if rolled:
            line += f"; rolled up to {rolled[0]}"
            # The master was written: log its Started (a heal when the sub-plan stamp was an `already marked` repeat).
            # No parseable master Started (a Status-only write) logs nothing and says nothing.
            master, step_n = rolled[1], rolled[2]
            log_activity("plan-mark", plans_dir, lambda: activity_records(master, step_n, "start", sub_stem=path.stem))
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
