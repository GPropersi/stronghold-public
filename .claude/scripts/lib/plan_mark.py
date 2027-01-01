#!/usr/bin/env python3
"""Stamp a plan step's start or finish with the real clock time, safely.

Usage: plan_mark.py <repo>/<plan> start|done <N>
       plan_mark.py <repo>/<plan> deployed|live-checked <N|6b>
       plan_mark.py <repo>/<plan> box-check
       plan_mark.py <repo>/<plan> one-pr
       plan_mark.py <repo>/<plan> after-merge-list
       plan_mark.py <repo>/<plan> after-merge-done <box_id> --expect "<text prefix>" --result "<one line>"
       plan_mark.py <repo>/<plan> after-merge-leave [--reason "<one line>"]

`box-check` is read-only: it prints `gap: step N: <text>` (a ticked `(gap: ...)` box) or `marker: step N: <text>` (an
empty-reason or misplaced `(not possible: ...)`/`(not needed: ...)` tag) per failing box and exits 8, else prints
`box-check: ok`. `done N` exits 8, writing no stamp, when step N has such a box.
`box-check` also prints `one_pr: <error> (ask the user; never remove the key)` and exits 8 when the plan's `one_pr` key is invalid.
`one-pr` is read-only: prints `{"state": absent|valid|invalid, "reason": ..., "error": ...}`; exit 8 for invalid.
`after-merge-list` prints `<box_id><TAB><text>` for each unticked `(manual, post-merge)` box and writes nothing (no
output when none is left).
`after-merge-done` ticks one `(manual, post-merge)` box (id `<step>:<n>` or `stray:<n>`) and appends
` — checked <YYYY-MM-DD>: <result>`; exit 4 when the id is unknown or the box text does not start with `--expect`
(min 12 chars). `after-merge-leave` marks every remaining such box `[~]` with ` — left by you <date>[: reason]`.
The last two are idempotent and, on a plan reading `finished: false`, set `finished: true` once no such box is unticked.

`deployed`/`live-checked` rewrite step N's first Status word (a merged step becomes `deployed — PR #1 (…); deployed
YYYY-MM-DD`), stamping the local date; N may be lettered (`6b`). They print `recorded …` (exit 0), `already …`
(exit 0, no write, rank already at or above the verb) or exit 7 `not merged yet` (rank below merged, no write). No
activity record is written: the dated suffix is the record. A numbered step never reads its lettered child's Status.

Adds `**Started:** <ts>` / `**Done:** <ts>` (ISO-8601 local time with offset, seconds) to step N of the plan
`$PLANS_DIR/<repo>/{open,completed}/<topic>/<plan>.md` (open/ wins; PLANS_DIR default <stronghold>/plans).
Each stamp appears at most once per step: first write wins, a re-run changes nothing. Writes are serialized by an
exclusive flock on $PLAN_MARK_LOCK (default /tmp/claude/plan-mark.lock, 10 s bounded wait) and atomic.
Stdout: `marked <verb> step N` or `already marked <verb> step N`, plus `; rolled up to <repo>/<master> step M` when
`start` also wrote the master step (the sub-plan's `**Master plan:**` backref; retried on every `start`).
Exit: 0 ok | 2 usage | 3 malformed existing stamp | 4 plan or step not found | 5 ambiguous plan name |
6 lock timeout or lock/temp/chmod/replace OSError | 7 not merged yet (deployed/live-checked only; 3 does not apply) |
8 ticked gap or bad marker (box-check, done).
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import plan_activity_log  # noqa: E402
import plan_deps  # noqa: E402
import plan_naming  # noqa: E402
import plan_parse  # noqa: E402
import wf_lint_base as base  # noqa: E402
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
RECORD_VERBS = ("deployed", "live-checked")
AFTER_VERBS = ("after-merge-list", "after-merge-done", "after-merge-leave")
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


def _find_step(lines: list[str], n: int | str, lettered_aware: bool = False) -> tuple[int, int]:
    """Return (heading index, end index exclusive) of step N, mirroring parse_plan's fence/Progress exclusions.

    `n` is an int (numbered step) or a lettered label such as `6b` (ends at the next `###`). With `lettered_aware`, a
    numbered step's range also ends at its first lettered heading, so a parent never reads its child's fields.
    """
    _front, body_start = plan_parse._split_frontmatter(lines)
    lettered_target = isinstance(n, str)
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
        elif section != "progress tracking":
            if lettered_target:
                if plan_parse.STEP_HEADING_RE.match(line):
                    boundary = True
                    found = plan_parse.LETTERED_STEP_RE.match(line)
                    if start is None and found and found.group(1) == n:
                        start = index
                        continue
            elif plan_parse.STEP_PREFIX_RE.match(line):
                found = plan_parse.STEP_RE.match(line)
                if found:
                    boundary = True
                    if start is None and int(found.group(1)) == n:
                        start = index
                        continue
            elif lettered_aware and plan_parse.LETTERED_STEP_RE.match(line):
                boundary = True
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


class NotMergedYet(ValueError):
    """The step's status rank is below merged, so deployed/live-checked cannot be recorded."""


class AlreadyRecorded(Exception):
    """The step is already at or above the verb; the message is its current status word (`moved` included)."""


def record_status(text: str, label: int | str, verb: str, no_pr: bool, today: str) -> str:
    """Return text with step `label`'s first Status word replaced by `verb` and `; <verb> <today>` appended.

    Raises AlreadyRecorded (the step is already at or above `verb`; nothing to write), PlanNotFound (no such step) and
    NotMergedYet (rank below merged, or no Status line at all). A numbered step's range ends at its first lettered
    heading, so a lettered child's Status is never read or rewritten through its parent.
    """
    lines = text.split("\n")
    head, end = _find_step(lines, label, lettered_aware=True)
    fence: str | None = None
    status_at: int | None = None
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
        if plan_parse.STATUS_RE.match(line):
            status_at = index
            break
    if status_at is None:
        raise NotMergedYet(f"step {label} has no Status line")
    value = plan_parse.STATUS_RE.match(lines[status_at]).group(1)  # type: ignore[union-attr]
    rank = plan_deps.status_rank(value, no_pr)
    if rank >= plan_deps.RANKS[verb]:
        found = plan_deps.STATUS_WORD_RE.match(value.strip().lower())
        raise AlreadyRecorded(found.group(0) if found else verb)
    if rank < plan_deps.RANKS["merged"]:
        raise NotMergedYet(f"step {label} is not merged yet (status: {value or 'empty'})")
    word = plan_deps.STATUS_WORD_RE.match(value.lower())
    rest = value[word.end():] if word else value  # rank >= merged means a status word matched
    lines[status_at] = f"**Status:** {verb}{rest}; {verb} {today}"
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


def _landing_gated(path: Path, label: str) -> bool:
    """True when the master step `label` lands through the stronghold landing command (a `stronghold/` branch), so its
    bare `done` is not merged. Unreadable or unknown steps are not gated here; `record_status` raises for them."""
    try:
        doc = plan_parse.parse_plan(path)
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    for step in [*doc.steps, *plan_deps.lettered_steps(lines)]:
        if str(step.n) == str(label):
            return not plan_deps.step_no_pr(True, path, doc, step)
    return False


def _record(path: Path, spec: str, verb: str, label: str) -> int:
    """`deployed`/`live-checked`: rewrite the step's Status under the lock (exit 0, 4, 6, 7)."""
    target: int | str = int(label) if label.isdigit() else label
    root = default_plans_dir().parent
    no_pr = path.parents[2].name in set(base.load_config(root)["fixed_buckets"].values())
    no_pr = no_pr and not _landing_gated(path, label)
    today = datetime.now().date().isoformat()
    try:
        locked_rewrite(path, lambda text: record_status(text, target, verb, no_pr, today))
    except AlreadyRecorded as err:
        print(f"already {err} step {label} of {spec}")
        return 0
    except NotMergedYet as err:
        print(f"plan-mark: not merged yet: {err}", file=sys.stderr)
        return 7
    except PlanNotFound as err:
        print(f"plan-mark: {err} {path}", file=sys.stderr)
        return 4
    except FileNotFoundError as err:
        print(f"plan-mark: plan vanished: {err}", file=sys.stderr)
        return 4
    except LockError as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 6
    print(f"recorded {verb} step {label} of {spec}")
    return 0


class DependsRewrite(NamedTuple):
    """One approved Depends-on change: `old` is the exact line the diff showed, or None for an insertion."""

    label: str
    old: str | None
    new: str


class DependsApply(NamedTuple):
    applied: list[str]  # step labels written
    skipped: list[tuple[str, str]]  # (step label, reason): left untouched, needs a second diff round


def _depends_positions(lines: list[str], head: int, end: int) -> tuple[int | None, int | None]:
    """(first `**Depends on:**` index, first `**Branch:**` index) inside lines[head:end], outside code fences."""
    fence: str | None = None
    depends = branch = None
    for index in range(head, end):
        line = lines[index]
        fenced = plan_parse.FENCE_RE.match(line)
        if fence is not None:
            if fenced and fenced.group(1)[0] == fence[0] and len(fenced.group(1)) >= len(fence):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            continue
        if depends is None and line.startswith("**Depends on:**"):
            depends = index
        elif branch is None and line.startswith("**Branch:**"):
            branch = index
    return depends, branch


def apply_depends_rewrites(path: Path, rewrites: list[DependsRewrite]) -> DependsApply:
    """Apply approved Depends-on rewrites under the plan-mark lock; never overwrite a line that changed since the diff.

    The file is re-read under the lock. A rewrite with `old` is applied only when the step's current Depends-on line
    still equals `old` exactly. An insertion (`old` None) is applied only when the step still has no Depends-on line,
    directly after its Branch line. Anything else is skipped and reported (a master with a skip needs a second diff
    round). When nothing applies the file is left byte-identical. Lettered labels (`6b`) are supported.
    """
    result = DependsApply([], [])

    def rewrite(text: str) -> str | None:
        lines = text.split("\n")
        for item in rewrites:
            label = item.label
            try:
                head, end = _find_step(lines, int(label) if label.isdigit() else label, lettered_aware=True)
            except PlanNotFound:
                result.skipped.append((label, "step not found"))
                continue
            depends, branch = _depends_positions(lines, head, end)
            if item.old is None:
                if depends is not None:
                    result.skipped.append((label, "a Depends-on line appeared since the diff"))
                elif branch is None:
                    result.skipped.append((label, "no Branch line to insert after"))
                else:
                    lines[branch + 1 : branch + 1] = ["", item.new]
                    result.applied.append(label)
            elif depends is None:
                result.skipped.append((label, "the Depends-on line is gone"))
            elif lines[depends] != item.old:
                result.skipped.append((label, "the Depends-on line changed since the diff"))
            else:
                lines[depends] = item.new
                result.applied.append(label)
        return "\n".join(lines) if result.applied else None

    locked_rewrite(path, rewrite)
    return result


class AfterMergeRefused(ValueError):
    """The after-merge box id is unknown or the box text does not start with `--expect`."""


def _finished_line_index(lines: list[str]) -> int | None:
    """Index of the first `finished:` line under `## Status` (fences and frontmatter skipped), like parse_plan."""
    _front, body_start = plan_parse._split_frontmatter(lines)
    fence: str | None = None
    section = ""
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
        if H2_RE.match(line):
            section = line[2:].strip().lower()
        elif section == "status" and plan_parse.FINISHED_RE.match(line.strip()):
            return index
    return None


def _finish_if_settled(text: str) -> str:
    """Set `finished: false` to `true` when the plan has after-merge boxes and none is left unticked; else unchanged."""
    doc = plan_parse.parse_text(text, "")
    if doc.finished is not False:
        return text
    if not plan_parse.after_merge_entries(doc) or plan_parse.after_merge_boxes(doc):
        return text
    lines = text.split("\n")
    index = _finished_line_index(lines)
    if index is None:
        return text
    lines[index] = re.sub("false", "true", lines[index], count=1, flags=re.IGNORECASE)
    return "\n".join(lines)


def after_merge_done(text: str, box_id: str, expect: str, result: str, today: str) -> str | None:
    """Tick after-merge box `box_id` with a dated result; None when nothing changes (already ticked or left).

    Raises AfterMergeRefused for an unknown id or a box text that does not start with `expect`.
    """
    doc = plan_parse.parse_text(text, "")
    box = dict(plan_parse.after_merge_entries(doc)).get(box_id)
    if box is None:
        raise AfterMergeRefused(f"no after-merge box {box_id}")
    if not box.text.startswith(expect):
        raise AfterMergeRefused(f"box {box_id} does not start with {expect!r}")
    if box.state != "manual-post-merge":
        return None  # already ticked or left: no change at all, not even the finished tolerance
    lines = text.split("\n")
    index = _box_index(lines, box)
    lines[index] = lines[index].replace("[ ]", "[x]", 1).rstrip() + f" — checked {today}: {result}"
    new = _finish_if_settled("\n".join(lines))
    return new if new != text else None


def _box_index(lines: list[str], box: plan_parse.Box) -> int:
    """Index of the box's line in `text.split("\\n")`; refuses when it is not that box (exotic line separators shift it)."""
    index = box.line - 1
    if index >= len(lines) or not lines[index].rstrip().endswith(box.text.rstrip()) or not plan_parse.BOX_RE.match(lines[index]):
        raise AfterMergeRefused(f"line {box.line} is not the expected box line")
    return index


def after_merge_leave(text: str, reason: str | None, today: str) -> str | None:
    """Mark every unticked after-merge box `[~]` with a dated `left by you` suffix; None when there is none to mark."""
    doc = plan_parse.parse_text(text, "")
    suffix = f" — left by you {today}" + (f": {reason}" if reason else "")
    lines = text.split("\n")
    for _box_id, box in plan_parse.after_merge_entries(doc):
        if box.state == "manual-post-merge":
            index = _box_index(lines, box)
            lines[index] = lines[index].replace("[ ]", "[~]", 1).rstrip() + suffix
    new = _finish_if_settled("\n".join(lines))
    return new if new != text else None


def _one_line(value: str, low: int, high: int) -> bool:
    return low <= len(value) <= high and "\n" not in value and "\r" not in value


def _after_merge_args(verb: str, rest: list[str]) -> dict[str, str] | None:
    """Parse `<box_id> --expect X --result Y` (done), `[--reason Z]` (leave) or nothing (list); None on any usage error."""
    flags = {"after-merge-list": (), "after-merge-done": ("--expect", "--result"), "after-merge-leave": ("--reason",)}[verb]
    args: dict[str, str] = {}
    if verb == "after-merge-done":
        if not rest or rest[0].startswith("--"):
            return None
        args["box_id"], rest = rest[0], rest[1:]
    if len(rest) % 2:
        return None
    for key, value in zip(rest[::2], rest[1::2]):
        if key not in flags or key in args:
            return None
        args[key] = value
    if verb == "after-merge-done":
        ok = (
            re.fullmatch(r"(?:[0-9]+|stray):[0-9]+", args["box_id"])
            and "--expect" in args
            and "--result" in args
            and _one_line(args["--expect"], 12, 500)
            and _one_line(args["--result"], 1, 200)
        )
        return args if ok else None
    if "--reason" in args and not _one_line(args["--reason"], 1, 200):
        return None
    return args


def _after_merge_list(path: Path) -> int:
    """Print the unticked after-merge boxes with the ids `after-merge-done` takes."""
    try:
        text = path.read_text()  # not parse_plan: it reads an unreadable file as an empty plan, i.e. "nothing left"
    except (OSError, UnicodeDecodeError) as err:
        print(f"plan-mark: plan cannot be read: {err}", file=sys.stderr)
        return 4
    for box in plan_parse.after_merge_boxes(plan_parse.parse_text(text, path)):
        print(f"{box.box_id}\t{box.text}")
    return 0


def _after_merge(argv: list[str]) -> int:
    """`after-merge-list` (read-only), or `after-merge-done` / `after-merge-leave` under the plan-mark lock
    (exit 0, 2, 4, 5, 6)."""
    verb = argv[2]
    args = _after_merge_args(verb, argv[3:])
    if args is None:
        print(__doc__, file=sys.stderr)
        return 2
    spec = argv[1]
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
    if verb == "after-merge-list":
        return _after_merge_list(path)
    today = now_stamp()[:10]
    try:
        if verb == "after-merge-done":
            changed = locked_rewrite(
                path, lambda text: after_merge_done(text, args["box_id"], args["--expect"], args["--result"], today)
            )
        else:
            changed = locked_rewrite(path, lambda text: after_merge_leave(text, args.get("--reason"), today))
    except AfterMergeRefused as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 4
    except FileNotFoundError as err:
        print(f"plan-mark: plan vanished: {err}", file=sys.stderr)
        return 4
    except LockError as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 6
    target = args.get("box_id", "the remaining boxes")
    print(f"{'recorded' if changed else 'already recorded'} {verb} {target} of {spec}")
    return 0


class BoxCheckFailed(ValueError):
    """Step N has a ticked gap box or a bad marker, so `done N` refuses."""


def done_refusal(text: str, n: int) -> str | None:
    """The `done N` refusal message when step N has a ticked gap or a bad marker, else None."""
    doc = plan_parse.parse_text(text, "")
    step = next((s for s in doc.steps if s.n == n), None)
    if step is None:
        return None
    problems = plan_parse.rows_problems([(str(step.n), box) for box in step.boxes])
    if not problems:
        return None
    if problems[0].startswith("gap:"):
        return f"step {n} has a ticked gap box ({problems[0]}): write the missing work, or untick it and leave (gap: ...)"
    return f"step {n} has a bad marker ({problems[0]}): fix the marker in the box text"


def _stamp_checked(text: str, n: int, verb: str, ts: str) -> str | None:
    if verb == "done":
        refusal = done_refusal(text, n)
        if refusal:
            raise BoxCheckFailed(refusal)
    return stamp_step(text, n, verb, ts)


def _box_check(argv: list[str]) -> int:
    """`box-check`: read-only; one line per failing box, exit 8 when any, else `box-check: ok` (exit 0, 4, 5)."""
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    spec = argv[1]
    try:
        path = resolve_plan(default_plans_dir(), spec)
        text = path.read_text()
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
    except (OSError, UnicodeDecodeError) as err:
        print(f"plan-mark: plan cannot be read: {err}", file=sys.stderr)
        return 4
    doc = plan_parse.parse_text(text, path)
    problems = plan_parse.box_problems(doc)
    one_pr = plan_parse.one_pr(doc)
    if one_pr.state == "invalid":
        problems.append(f"one_pr: {one_pr.error} (ask the user; never remove the key)")
    for line in problems:
        print(line)
    if problems:
        return 8
    print("box-check: ok")
    return 0


def _one_pr(argv: list[str]) -> int:
    """`one-pr`: read-only; one JSON line `{state, reason, error}`, exit 8 for `invalid` (exit 0, 2, 4, 5)."""
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    spec = argv[1]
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
    result = plan_parse.one_pr(plan_parse.parse_plan(path))
    print(json.dumps({"state": result.state, "reason": result.reason, "error": result.error}))
    return 8 if result.state == "invalid" else 0


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[2] == "box-check":
        return _box_check(argv)
    if len(argv) >= 3 and argv[2] == "one-pr":
        return _one_pr(argv)
    if len(argv) >= 3 and argv[2] in AFTER_VERBS:
        return _after_merge(argv)
    if len(argv) != 4 or argv[2] not in (*VERBS, *RECORD_VERBS):
        print(__doc__, file=sys.stderr)
        return 2
    if not re.fullmatch(r"[0-9]+[a-z]?" if argv[2] in RECORD_VERBS else r"[0-9]+", argv[3]):
        print(__doc__, file=sys.stderr)
        return 2
    spec, verb = argv[1], argv[2]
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
    if verb in RECORD_VERBS:
        return _record(path, spec, verb, argv[3])
    n = int(argv[3])
    ts = now_stamp()
    try:
        changed = locked_rewrite(path, lambda text: _stamp_checked(text, n, verb, ts))
    except BoxCheckFailed as err:
        print(f"plan-mark: {err}", file=sys.stderr)
        return 8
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
