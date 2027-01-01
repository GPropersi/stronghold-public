#!/usr/bin/env python3
"""Shared plan parser (stdlib only) used by plan lint, lifecycle code and the plans dashboard.

parse_plan(path) -> PlanDoc: frontmatter, doc type, issue link, Status-only `finished:`, `### N.`
steps with their checkboxes and master fields. Step regex, step end rules and box ranges follow
plan-status.sh (a step ends at the next step heading or any `## ` heading); additionally fenced
code blocks are skipped and `## Progress Tracking` boxes are excluded.
resolve_link(plan_path, link) -> Resolved: ok | moved (other lifecycle state) | dangling.
CLI: python3 plan_parse.py <plan.md>  prints a JSON summary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

STEP_RE = re.compile(r"^###[ \t]+(?:Step[ \t]+)?([0-9]+)[.:)][ \t]+(.*)$")
LETTERED_STEP_RE = re.compile(r"^###[ \t]+(?:Step[ \t]+)?([0-9]+[a-z])[.:)][ \t]+(.*)$")
STEP_HEADING_RE = re.compile(r"^###[ \t]")
DEPENDS_RE = re.compile(r"^\*\*Depends on:\*\*[ \t]*(.*?)[ \t]*$")
BLOCKED_RE = re.compile(r"^\*\*Blocked by:\*\*[ \t]*(.*?)[ \t]*$")
STEP_PREFIX_RE = re.compile(r"^###[ \t]+(Step[ \t]+)?[0-9]+[.:)][ \t]")
H2_RE = re.compile(r"^##[ \t]")
BOX_RE = re.compile(r"^[ \t]*- \[([ xX~])\][ \t]*(.*)$")
SUMMARY_RE = re.compile(r"^\*\*Summary:?\*\*:?[ \t]*(.*)$")
SUMMARY_BULLET_RE = re.compile(r"^[ \t]*[-*][ \t]+(?!\[[ xX~]\])(.+)$")
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(.*)$")
FINISHED_RE = re.compile(r"^finished:\s*(true|false)\s*$", re.IGNORECASE)
SUBPLAN_RE = re.compile(r"^\*\*Sub-plan:\*\*[ \t]*(.*?)[ \t]*$")
BRANCH_RE = re.compile(r"^\*\*Branch:\*\*[ \t]*(.*?)[ \t]*$")
STATUS_RE = re.compile(r"^\*\*Status:\*\*[ \t]*(.*?)[ \t]*$")
STARTED_RE = re.compile(r"^\*\*Started:\*\*[ \t]*(\S+)[ \t]*$")
DONE_RE = re.compile(r"^\*\*Done:\*\*[ \t]*(\S+)[ \t]*$")
MASTER_PLAN_RE = re.compile(r"^\*\*Master plan:\*\*[ \t]*(.*?)[ \t]*$")
MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MANUAL_TAG_RE = re.compile(r"^\(manual,[ \t]*post-merge\)")
POST_TAG_RE = re.compile(r"^\(post-merge\)")
CI_TAG_RE = re.compile(r"^\(post-merge\)[ \t]*\[ci:[ \t]*([^\]]+?)[ \t]*\]")  # the CI step that proves the item
# Any `[ci:]`-tagged post-merge box, plain or manual: only the PR's own CI proves it, so it is never an after-merge item.
CI_TAG_ANY_RE = re.compile(r"^\((?:manual,[ \t]*)?post-merge\)[ \t]*\[ci:")
STATES = ("open", "completed")
CODE_SPAN_RE = re.compile(r"`[^`]*`")
MARKER_RE = re.compile(r"\((gap|not possible|not needed): ?([^)]*)\)")
MARKER_KINDS = {"gap": "gap", "not possible": "not-possible", "not needed": "not-needed"}
BOX_MARKERS = ("gap", "not-possible", "not-needed")


class AfterBox(NamedTuple):
    box_id: str  # `<step label>:<n>` or `stray:<n>`; n counts the step's after-merge boxes, ticked or not
    step: str | None  # the step label (`8`), None for a stray box
    text: str


@dataclass
class Box:
    state: str  # done | open | deferred | post-merge | manual-post-merge
    text: str
    line: int  # 1-based line number in the file
    checkbox: str = " "  # raw marker character: ' ', 'x', 'X' or '~'
    marker: str | None = None  # gap | not-possible | not-needed (an inline `(gap: ...)` style tag), else None
    marker_ok: bool = True  # False for a tag with an empty reason, or not-possible/not-needed on a box that is not `[~]`


@dataclass
class Step:
    n: int
    title: str
    start: int
    end: int
    boxes: list[Box] = field(default_factory=list)
    sub_plan_link: str | None = None  # link target, 'none', or None when no Sub-plan line
    branch: str | None = None
    status: str | None = None
    summary: list[str] = field(default_factory=list)  # plain-English bullets under `**Summary:**`
    started: str | None = None  # raw `**Started:**` value (first match), None when absent
    done_at: str | None = None  # raw `**Done:**` value (first match), None when absent
    depends: str | None = None  # raw `**Depends on:**` value (first match), None when absent
    blocked: str | None = None  # raw `**Blocked by:**` value (first match), None when absent


@dataclass
class PlanDoc:
    path: str
    frontmatter: dict
    type: str | None
    effective_type: str
    legacy: bool
    finished: bool | None
    finished_in_frontmatter: bool
    github_issue: int | str | None  # int | 'none' | 'invalid' | None (absent)
    github_issue_raw: str | None
    github_issue_url: str | None
    steps: list[Step]
    stray_boxes: list[Box]
    progress_tracking_present: bool
    h1_count: int
    master_plan_link: str | None = None  # `**Master plan:**` link target before the first `### ` heading


@dataclass
class Resolved:
    kind: str  # ok | moved | dangling
    path: Path | None


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _classify(marker: str, text: str) -> str:
    if marker == "~":
        return "deferred"
    if marker in ("x", "X"):
        return "done"
    if MANUAL_TAG_RE.match(text):
        return "manual-post-merge"
    if POST_TAG_RE.match(text):
        return "post-merge"
    return "open"


def box_marker(checkbox: str, text: str) -> tuple[str | None, bool]:
    """(marker, marker_ok) of a box: the first `(gap: R)`, `(not possible: R)` or `(not needed: R)` tag outside inline code.

    A tag with an empty reason is not ok; so is not-possible/not-needed on a box that is not `[~]`. An empty `(gap:)`
    is not a tag at all.
    """
    found = MARKER_RE.search(CODE_SPAN_RE.sub("", text))
    if not found:
        return None, True
    kind = MARKER_KINDS[found.group(1)]
    reason = bool(found.group(2).strip())
    if kind == "gap":
        return (kind, True) if reason else (None, True)
    return kind, reason and checkbox == "~"


def box_problems(doc: PlanDoc) -> list[str]:
    """One `gap: step N: <text>` / `marker: step N: <text>` line per failing box (stray boxes as `step -`)."""
    rows = [("-", box) for box in doc.stray_boxes] + [(str(step.n), box) for step in doc.steps for box in step.boxes]
    return rows_problems(rows)


def failing_step_labels(doc: PlanDoc) -> list[str]:
    """The step label (`N`, or `-` for the stray boxes, last) of every step with a failing box, the labels `box_problems` names."""
    labels = [str(step.n) for step in doc.steps if rows_problems([(str(step.n), box) for box in step.boxes])]
    if rows_problems([("-", box) for box in doc.stray_boxes]):
        labels.append("-")
    return labels


def rows_problems(rows: list[tuple[str, Box]]) -> list[str]:
    """`box_problems` over (step label, box) rows, in line order."""
    found: list[str] = []
    for label, box in sorted(rows, key=lambda row: row[1].line):
        if box.marker == "gap" and box.checkbox in ("x", "X"):
            found.append(f"gap: step {label}: {box.text}")
        elif box.marker is not None and not box.marker_ok:
            found.append(f"marker: step {label}: {box.text}")
    return found


def ci_steps(doc: PlanDoc) -> list[str]:
    """The CI step names of the unticked `(post-merge) [ci: <step name>]` boxes: checks only the PR's own CI can prove."""
    found = [CI_TAG_RE.match(b.text) for b in [*doc.stray_boxes, *(b for step in doc.steps for b in step.boxes)]
             if b.state == "post-merge"]
    return list(dict.fromkeys(match.group(1) for match in found if match))


def is_after_merge_text(text: str) -> bool:
    """True for a `(manual, post-merge)` box text that no CI step proves, whatever the box's tick state.

    A plain `(post-merge)` box is not one: `plan_lifecycle.convert_post_merge` ticks those during reconcile --merged.
    """
    return bool(MANUAL_TAG_RE.match(text)) and not CI_TAG_ANY_RE.match(text)


def after_merge_entries(doc: PlanDoc) -> list[tuple[str, Box]]:
    """Every after-merge box with its stable id, in plan order, whatever its state (ticked and deferred included)."""
    found: list[tuple[str, Box]] = []
    for step in doc.steps:
        count = 0
        for box in step.boxes:
            if is_after_merge_text(box.text):
                count += 1
                found.append((f"{step.n}:{count}", box))
    count = 0
    for box in doc.stray_boxes:
        if is_after_merge_text(box.text):
            count += 1
            found.append((f"stray:{count}", box))
    return sorted(found, key=lambda pair: pair[1].line)


def after_merge_boxes(doc: PlanDoc) -> list[AfterBox]:
    """The unticked `(manual, post-merge)` boxes (step and stray) that still wait for the after-merge stage."""
    return [
        AfterBox(box_id, None if box_id.startswith("stray:") else box_id.split(":", 1)[0], box.text)
        for box_id, box in after_merge_entries(doc)
        if box.state == "manual-post-merge"
    ]


def after_merge_boxes_sha(doc: PlanDoc) -> str:
    """sha256 hex of the after-merge box set (id, mark and full text of each, any state), in plan order.

    The one value both the record writer and the record checker compute: a tick, edit or leave of an after-merge box
    changes it; nothing else in the plan does. No boxes gives the sha of the empty string.
    """
    rows = "".join(f"{box_id}\t[{box.checkbox.lower()}]\t{box.text}\n" for box_id, box in after_merge_entries(doc))
    return hashlib.sha256(rows.encode("utf-8")).hexdigest()


def _issue(raw: str | None) -> int | str | None:
    if raw is None:
        return None
    if raw.isascii() and raw.isdigit():
        return int(raw)
    if raw == "none":
        return "none"
    return "invalid"


def _split_frontmatter(lines: list[str]) -> tuple[dict, int]:
    """Return (frontmatter dict of raw top-level scalars, index of the first body line)."""
    if lines and lines[0].rstrip() == "---":
        for index in range(1, len(lines)):
            if lines[index].rstrip() == "---":
                front: dict = {}
                for line in lines[1:index]:
                    if line[:1] in (" ", "\t"):
                        continue
                    found = KEY_RE.match(line)
                    if found:
                        front[found.group(1)] = _unquote(found.group(2))
                return front, index + 1
    return {}, 0


@dataclass(frozen=True)
class OnePr:
    state: str  # absent | valid | invalid
    reason: str | None = None
    error: str | None = None


ONE_PR_KEY_RE = re.compile(r"^(one[-_ ]?prs?)(\s*):(.*)$", re.IGNORECASE)
ONE_PR_MAX = 300
ONE_PR_BARE = frozenset({"true", "false", "yes", "no", "null", "none", "~"})
# Mirrors pr_closing_check.KEYWORD plus its `\s*:?\s*` separator; also the full issue URL form.
ONE_PR_CLOSING_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*"
    r"(?:(?:[\w.-]+/[\w.-]+)?#\d+|GH-\d+|https://github\.com/[\w.-]+/[\w.-]+/issues/\d+)"
)


def _one_pr_invalid(error: str) -> OnePr:
    return OnePr("invalid", None, error)


def _one_pr_value(raw: str) -> OnePr:
    """Judge one raw `one_pr:` value (text after the colon)."""
    value = raw.strip()
    if not value:
        return _one_pr_invalid("one_pr is empty")
    if value[0] in "[{|>":
        return _one_pr_invalid("one_pr must be a plain one-line reason, not a list, map or block")
    if value[0] in "'\"":
        if len(value) < 2 or value[-1] != value[0]:
            return _one_pr_invalid("one_pr has an unbalanced quote")
        value = value[1:-1].strip()
        if not value:
            return _one_pr_invalid("one_pr is empty")
    elif value.lower() in ONE_PR_BARE:
        return _one_pr_invalid("one_pr must be a reason, not a bare true/false/null value")
    if len(value) > ONE_PR_MAX:
        return _one_pr_invalid(f"one_pr is longer than {ONE_PR_MAX} characters")
    if "@" in value:
        return _one_pr_invalid("one_pr reason must not contain `@` (it is copied into the PR body and would notify that account)")
    if ONE_PR_CLOSING_RE.search(value):
        return _one_pr_invalid("one_pr reason has a closing keyword before an issue reference (it is copied into the PR body)")
    return OnePr("valid", value, None)


def one_pr(doc: PlanDoc) -> OnePr:
    """Read the `one_pr` frontmatter key from the raw plan file. A written key is never read as absent."""
    try:
        lines = Path(doc.path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return _one_pr_invalid("plan file is unreadable")
    if lines:
        lines[0] = lines[0].removeprefix("\ufeff")
    if not lines or lines[0].rstrip() != "---":
        return OnePr("absent")
    closed = False
    block: list[str] = []
    for line in lines[1:]:
        if line.rstrip() == "---":
            closed = True
            break
        block.append(line)
    found = [m for m in (ONE_PR_KEY_RE.match(line) for line in block) if m]
    if not found:
        return OnePr("absent")
    if not closed:
        return _one_pr_invalid("frontmatter is never closed, so one_pr cannot be read")
    for match in found:
        if match.group(1) != "one_pr":
            return _one_pr_invalid(f"misspelled key `{match.group(1)}`, the key is `one_pr`")
        if match.group(2):
            return _one_pr_invalid("one_pr must have no space before the colon")
    if len(found) > 1:
        return _one_pr_invalid("one_pr appears more than once")
    return _one_pr_value(found[0].group(3))


def parse_plan(path: str | Path) -> PlanDoc:
    try:
        text = Path(path).read_text()
    except (OSError, UnicodeDecodeError):
        text = ""
    return parse_text(text, path)


def parse_text(text: str, path: str | Path) -> PlanDoc:
    """parse_plan over text already in hand (e.g. re-read inside a lock); `path` only labels the doc."""
    lines = text.splitlines()
    front, body_start = _split_frontmatter(lines)

    raw_type = front.get("type") or None
    raw_issue = front["github_issue"] if "github_issue" in front else None
    steps: list[Step] = []
    stray: list[Box] = []
    current: Step | None = None
    section = ""  # lowercased text of the current `## ` heading
    progress_seen = False
    finished: bool | None = None
    h1_count = 0
    fence: str | None = None
    summarizing = False
    heading_seen = False
    deps_open = True
    master_plan_link: str | None = None

    def close(end_line: int) -> None:
        nonlocal current
        if current is not None:
            current.end = end_line
            steps.append(current)
            current = None

    for index in range(body_start, len(lines)):
        number = index + 1
        line = lines[index]
        fenced = FENCE_RE.match(line)
        if fence is not None:
            if fenced and fenced.group(1)[0] == fence[0] and len(fenced.group(1)) >= len(fence):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            continue
        if line.startswith("### "):
            heading_seen = True
        elif not heading_seen and master_plan_link is None:
            backref = MASTER_PLAN_RE.match(line)
            if backref:
                link = MD_LINK_RE.search(backref.group(1))
                if link:
                    master_plan_link = link.group(1)
        if line.startswith("# "):
            h1_count += 1
        in_progress = section == "progress tracking"
        if H2_RE.match(line):
            close(number - 1)
            section = line[2:].strip().lower()
            if section == "progress tracking":
                progress_seen = True
            continue
        if not in_progress:
            step_match = STEP_RE.match(line) if STEP_PREFIX_RE.match(line) else None
            if step_match:
                close(number - 1)
                current = Step(int(step_match.group(1)), step_match.group(2).strip(), number, number)
                summarizing = False
                deps_open = True
                continue
        if section == "status" and finished is None:
            found = FINISHED_RE.match(line.strip())
            if found:
                finished = found.group(1).lower() == "true"
        if current is not None and not in_progress:
            summary_head = SUMMARY_RE.match(line.strip())
            if summary_head:
                summarizing = True
                if summary_head.group(1).strip():
                    current.summary.append(summary_head.group(1).strip())
                continue
            if summarizing:
                bullet = SUMMARY_BULLET_RE.match(line)
                if bullet:
                    current.summary.append(bullet.group(1).strip())
                    continue
                if not line.strip():
                    continue
                summarizing = False
        box = BOX_RE.match(line)
        if box and not in_progress:
            marker, content = box.group(1), box.group(2)
            tag, tag_ok = box_marker(marker, content)
            item = Box(_classify(marker, content), content, number, marker, tag, tag_ok)
            if current is not None:
                current.boxes.append(item)
            else:
                stray.append(item)
            continue
        if current is not None:
            if LETTERED_STEP_RE.match(line):
                deps_open = False  # a lettered heading ends depends/blocked capture for this numbered step only
            _master_field(current, line, deps_open)
    close(len(lines))

    return PlanDoc(
        path=str(path),
        frontmatter=front,
        type=raw_type,
        effective_type=raw_type or "plan",
        legacy=front.get("legacy", "").strip().lower() == "true",
        finished=finished,
        finished_in_frontmatter="finished" in front,
        github_issue=_issue(raw_issue),
        github_issue_raw=raw_issue,
        github_issue_url=front.get("github_issue_url") or None,
        steps=steps,
        stray_boxes=stray,
        progress_tracking_present=progress_seen,
        h1_count=h1_count,
        master_plan_link=master_plan_link,
    )


def parse_stamp(value: str | None) -> datetime | None:
    """Parse a stamp value; only offset-bearing ISO datetimes count (naive or malformed -> None)."""
    if not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def reconcile_skip_reason(doc: PlanDoc, path: str | Path) -> str | None:
    """Why `plan_lifecycle.Reconciler.reconcile_master` (and the plan-mark start roll-up) ignores this master.

    "orchestrator" | "not-master" | "legacy" | None (a real master). Shared so both stay in step.
    """
    if doc.effective_type == "orchestrator":
        return "orchestrator"
    if not (doc.type == "master" or (doc.type is None and "master" in Path(path).stem.lower())):
        return "not-master"
    if doc.legacy:
        return "legacy"
    return None


def _master_field(step: Step, line: str, capture_deps: bool = True) -> None:
    if capture_deps:
        found = DEPENDS_RE.match(line)
        if found:
            if step.depends is None:
                step.depends = found.group(1)
            return
        found = BLOCKED_RE.match(line)
        if found:
            if step.blocked is None:
                step.blocked = found.group(1)
            return
    found = SUBPLAN_RE.match(line)
    if found and step.sub_plan_link is None:
        value = found.group(1)
        link = MD_LINK_RE.search(value)
        if link:
            step.sub_plan_link = link.group(1)
        elif value.strip("`*_ ").lower() == "none":
            step.sub_plan_link = "none"
        return
    found = BRANCH_RE.match(line)
    if found and step.branch is None:
        step.branch = found.group(1).strip("` ")
        return
    found = STATUS_RE.match(line)
    if found and step.status is None:
        step.status = found.group(1)
        return
    found = STARTED_RE.match(line)
    if found and step.started is None:
        step.started = found.group(1)
        return
    found = DONE_RE.match(line)
    if found and step.done_at is None:
        step.done_at = found.group(1)


def resolve_link(plan_path: str | Path, link: str) -> Resolved:
    """Resolve a sub-plan link relative to the master's directory."""
    target = link.strip().strip("<>").split("#", 1)[0]
    if not target:
        return Resolved("dangling", None)
    if SCHEME_RE.match(target):
        return Resolved("ok", None)
    resolved = Path(os.path.normpath(Path(plan_path).resolve().parent / target))
    if resolved.exists():
        return Resolved("ok", resolved)
    parts = resolved.parts
    # .../<bucket>/<state>/<topic>/<name>.md
    if len(parts) >= 4 and parts[-3] in STATES:
        other = STATES[1] if parts[-3] == STATES[0] else STATES[0]
        moved = Path(*parts[:-3], other, *parts[-2:])
        if moved.exists():
            return Resolved("moved", moved)
    return Resolved("dangling", resolved)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 2
    print(json.dumps(asdict(parse_plan(argv[1])), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
