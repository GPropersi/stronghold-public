"""Strict parser for a master step's `**Depends on:**` value, plus the status ladder.

Pure and stdlib-only (it imports only `plan_parse`). Fail closed: anything not in the grammar raises
`DependsError` naming the offending token; nothing is guessed.

Grammar. The value is `none` or a list of items separated by `,`, `;` or ` and `. Text inside `( ... )`
anywhere on the line is commentary and is removed first (unbalanced or nested parentheses are an error).
Keywords are case-insensitive. One trailing `.` (after commentary removal and trimming) is tolerated and
stripped, so `phase 1.` reads as `phase 1`; a `.` anywhere else, or a second trailing one, is an error
(`nothing. It must ...` stays a parse error).

| Item form                                   | Meaning                                  | Default | Levels                           |
| ------------------------------------------- | ---------------------------------------- | ------- | -------------------------------- |
| `Step 3`, `Steps 1, 2 and 6b`, `Steps 2-5`, | steps of this master (numbered or        | merged  | merged, deployed, live-checked,  |
| bare `3, 4`                                 | lettered; a range expands numeric labels |         | done                             |
|                                             | only). `phase`/`Phase` parse as `Step`.  |         |                                  |
| `<bucket>/<stem> step N`                    | step N of another master                 | merged  | merged, deployed, live-checked,  |
|                                             |                                          |         | done                             |
| `<bucket>/<stem>`                           | that whole plan is finished              | done    | done                             |
| `after YYYY-MM-DD`                          | satisfied on or after that UTC date      | n/a     | none                             |
| `event: <text>`                             | an outside event; must be the last item  | n/a     | none                             |

A level word directly follows the item it applies to and covers every label in that item's step group:
`Steps 1, 2 and 3 deployed and Step 4` is 1, 2, 3 at deployed and 4 at merged. A level phrase may name several
levels joined by `and` or `,` (`merged and deployed`); the highest named level applies, and the `and` inside
such a phrase is not an item separator.

Ladder: `todo` 0 < `in-progress` 1 < `done` 2 < `merged` 3 < `deployed` 4 < `live-checked` 5; `moved`
satisfies every level (`MOVED_RANK`, a sentinel above all of them).
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import plan_parse  # noqa: E402  (layering: plan_deps sits directly above plan_parse)
import stronghold_landed  # noqa: E402  (stdlib only: reads the landing records)

RANKS = {"todo": 0, "in-progress": 1, "done": 2, "merged": 3, "deployed": 4, "live-checked": 5}
MOVED_RANK = 99
LEVEL_MIN = {"done": 2, "merged": 3, "deployed": 4, "live-checked": 5}
LEVEL_ORDER = ("done", "merged", "deployed", "live-checked")
DEFAULT_LEVEL = "merged"

LABEL_RE = re.compile(r"^(?:0|[1-9][0-9]*)[a-z]?$")
RANGE_RE = re.compile(r"^(0|[1-9][0-9]*)-(0|[1-9][0-9]*)$")
MAX_RANGE_SPAN = 200
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
TOKEN_RE = re.compile(r"\s*([A-Za-z0-9_/-]+|[,;])")
EVENT_RE = re.compile(r"(?:^|[,;]|\band\b)\s*event:", re.IGNORECASE)
STATUS_WORD_RE = re.compile(r"^[a-z][a-z-]*")
CLEARED_BLOCK_RE = re.compile(r"(?:none|nothing)\b", re.IGNORECASE)
STEP_WORDS = ("step", "steps", "phase", "phases")
SEPARATORS = (",", ";", "and")


class DependsError(ValueError):
    """A Depends-on value outside the grammar."""


@dataclass
class Dep:
    kind: str  # step | plan | after | event
    bucket: str | None = None
    stem: str | None = None
    label: str | None = None
    level: str | None = None
    date: str | None = None
    text: str | None = None


def _strip_commentary(value: str) -> str:
    out: list[str] = []
    depth = 0
    for char in value:
        if char == "(":
            if depth:
                raise DependsError("nested parentheses")
            depth = 1
            out.append(" ")
        elif char == ")":
            if not depth:
                raise DependsError("unbalanced ')'")
            depth = 0
        elif not depth:
            out.append(char)
    if depth:
        raise DependsError("unbalanced '('")
    return "".join(out).strip()


def _tokens(text: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    while pos < len(text):
        if not text[pos:].strip():
            break
        found = TOKEN_RE.match(text, pos)
        if not found:
            bad = text[pos:].lstrip()[:1]
            raise DependsError(f"unexpected character {bad!r}")
        tokens.append(found.group(1))
        pos = found.end()
    return tokens


def _expand_label(token: str) -> list[str]:
    if LABEL_RE.match(token):
        return [token]
    found = RANGE_RE.match(token)
    if found:
        low, high = int(found.group(1)), int(found.group(2))
        if low > high:
            raise DependsError(f"reversed range {token!r}")
        if high - low > MAX_RANGE_SPAN:
            raise DependsError(f"range {token!r} spans more than {MAX_RANGE_SPAN} steps")
        return [str(n) for n in range(low, high + 1)]
    raise DependsError(f"not a step label {token!r}")


def _is_label(token: str) -> bool:
    return bool(LABEL_RE.match(token) or RANGE_RE.match(token))


class _Cursor:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> str | None:
        index = self.pos + offset
        return self.tokens[index] if index < len(self.tokens) else None

    def take(self) -> str:
        token = self.tokens[self.pos]
        self.pos += 1
        return token


def _is_sep(token: str | None) -> bool:
    return token is not None and token.lower() in SEPARATORS


def _is_level(token: str | None) -> bool:
    return token is not None and token.lower() in LEVEL_MIN


def _level_phrase(cur: _Cursor) -> str | None:
    """Consume `merged and deployed` style words; return the highest level named, or None."""
    if not _is_level(cur.peek()):
        return None
    best = cur.take().lower()
    while _is_sep(cur.peek()) and _is_level(cur.peek(1)):
        cur.take()
        word = cur.take().lower()
        if LEVEL_ORDER.index(word) > LEVEL_ORDER.index(best):
            best = word
    return best


def _step_group(cur: _Cursor, first: str) -> list[Dep]:
    labels = _expand_label(first)
    while _is_sep(cur.peek()):
        nxt = cur.peek(1)
        if nxt is not None and _is_label(nxt):
            cur.take()
            labels.extend(_expand_label(cur.take()))
        else:
            break
    level = _level_phrase(cur) or DEFAULT_LEVEL
    return [Dep("step", label=label, level=level) for label in labels]


def _parse_head(tokens: list[str]) -> list[Dep]:
    cur = _Cursor(tokens)
    deps: list[Dep] = []
    while cur.peek() is not None:
        word = cur.take()
        low = word.lower()
        if low in STEP_WORDS:
            if cur.peek() is None or not _is_label(cur.peek() or ""):
                raise DependsError(f"expected a step number after {word!r}")
            deps.extend(_step_group(cur, cur.take()))
        elif _is_label(word):
            deps.extend(_step_group(cur, word))
        elif low == "after":
            if cur.peek() is None or not DATE_RE.match(cur.peek() or ""):
                raise DependsError(f"expected YYYY-MM-DD after {word!r}")
            stamp = cur.take()
            try:
                date.fromisoformat(stamp)
            except ValueError:
                raise DependsError(f"bad date {stamp!r}") from None
            if _is_level(cur.peek()):
                raise DependsError(f"level {cur.peek()!r} not allowed on 'after'")
            deps.append(Dep("after", date=stamp))
        elif "/" in word:
            parts = word.split("/")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise DependsError(f"bad plan reference {word!r}")
            bucket, stem = parts
            nxt = cur.peek()
            if nxt is not None and nxt.lower() in ("step", "phase"):
                cur.take()
                if cur.peek() is None or not LABEL_RE.match(cur.peek() or ""):
                    raise DependsError(f"expected a step number after {word!r} step")
                label = cur.take()
                level = _level_phrase(cur) or DEFAULT_LEVEL
                deps.append(Dep("step", bucket=bucket, stem=stem, label=label, level=level))
                if _is_sep(cur.peek()) and _is_label(cur.peek(1) or ""):
                    raise DependsError(f"{word!r} step takes one step number; found extra {cur.peek(1)!r}")
            else:
                level = _level_phrase(cur)
                if level not in (None, "done"):
                    raise DependsError(f"level {level!r} not allowed on whole plan {word!r}")
                deps.append(Dep("plan", bucket=bucket, stem=stem, level="done"))
        elif _is_level(word):
            raise DependsError(f"level {word!r} without an item")
        else:
            raise DependsError(f"unknown token {word!r}")
        if cur.peek() is None:
            break
        if not _is_sep(cur.peek()):
            raise DependsError(f"unexpected token {cur.peek()!r}")
        cur.take()
        if cur.peek() is None:
            raise DependsError("dangling separator")
        if _is_sep(cur.peek()):
            raise DependsError(f"doubled separator {cur.peek()!r}")
    return deps


def parse_depends(value: str) -> list[Dep]:
    """Parse one Depends-on value into deps; `none` gives []. Raises DependsError on anything else."""
    text = _strip_commentary(value or "")
    if text.endswith("."):
        text = text[:-1].rstrip()
        if text.endswith("."):
            raise DependsError("more than one trailing period")
    if not text:
        raise DependsError("empty Depends-on value")
    if text.lower() == "none":
        return []
    event: Dep | None = None
    found = EVENT_RE.search(text)
    if found:
        body = text[found.end() :].strip()
        if not body:
            raise DependsError("empty event: text")
        event = Dep("event", text=body)
        text = text[: found.start()].strip()
    deps = _parse_head(_tokens(text)) if text else []
    if event is not None:
        deps.append(event)
    return deps


def status_rank(status: str | None, no_pr: bool) -> int:
    """Rank of a step's Status text on the ladder; unknown or empty text is 0 (fail closed)."""
    found = STATUS_WORD_RE.match((status or "").strip().lower())
    if not found:
        return 0
    word = found.group(0)
    low = (status or "").lower()
    if word == "moved":
        return MOVED_RANK
    if word == "done":
        if no_pr:
            return RANKS["merged"]
        if "awaiting" in low:
            return RANKS["done"]
        if "no pr" in low or "merged" in low:
            return RANKS["merged"]
        return RANKS["done"]
    return RANKS.get(word, 0)


def step_branches(plan_path: Path, doc: plan_parse.PlanDoc, step: plan_parse.Step) -> list[str]:
    """The branch names that decide whether a step lands through the stronghold landing command: its plan's own
    frontmatter `branch:`, the step's `**Branch:**` line and its sub-plan's frontmatter `branch:`."""
    found = [str(doc.frontmatter.get("branch") or ""), str(step.branch or "")]
    link = step.sub_plan_link
    if link and link != "none":
        target = plan_parse.resolve_link(plan_path, link).path
        if target is not None and target.is_file():
            found.append(str(plan_parse.parse_plan(target).frontmatter.get("branch") or ""))
    return found


def step_no_pr(bucket_no_pr: bool, plan_path: Path, doc: plan_parse.PlanDoc, step: plan_parse.Step) -> bool:
    """Whether a bare `done` counts as merged for this step. The bucket rule (`bucket_no_pr`) holds except for a
    landing-gated step: any of `step_branches` starts with `stronghold/`, so its work counts only after the landing
    (`**Status:** merged — landed ...`). Every other branch value, `main` included, keeps the bucket rule."""
    if not bucket_no_pr:
        return False
    return not any(stronghold_landed.is_landing_branch(name) for name in step_branches(plan_path, doc, step))


def plan_awaits_landing(bucket: str, stem: str, plan_path: Path, doc: plan_parse.PlanDoc, bucket_no_pr: bool) -> bool:
    """True for a no-PR-bucket plan with a `stronghold/` branch whose landing record does not exist yet."""
    branch = str(doc.frontmatter.get("branch") or "").strip()
    if not bucket_no_pr or not stronghold_landed.is_landing_branch(branch):
        return False
    return not stronghold_landed.is_plan_landed(plan_path, branch, bucket, stem)


def lettered_steps(lines: list[str]) -> list[plan_parse.Step]:
    """Steps whose heading carries a letter suffix (`### 5b. ...`), which `plan_parse` does not see.

    `Step.n` holds the label string (`5b`) so these can sit beside the numbered steps.
    """
    found: list[plan_parse.Step] = []
    fence = False
    current: plan_parse.Step | None = None
    for number, line in enumerate(lines, start=1):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        heading = plan_parse.LETTERED_STEP_RE.match(line)
        if heading or line.startswith("## ") or plan_parse.STEP_HEADING_RE.match(line):
            if current is not None:
                current.end = number - 1
                found.append(current)
                current = None
            if heading:
                current = plan_parse.Step(heading.group(1), heading.group(2).strip(), number, number)  # type: ignore[arg-type]
            continue
        if current is not None:
            plan_parse._master_field(current, line)
    if current is not None:
        current.end = len(lines)
        found.append(current)
    return found


# ---------------------------------------------------------------------------------------------------------------
# Resolver: one fail-closed view over the whole plans store.

PlanKey = tuple[str, str]  # (bucket, stem)
StepKey = tuple[str, str, str]  # (bucket, stem, label)
IndexEntry = tuple[str, str, str, Path]  # (bucket, state, topic, path); state is "open" or "completed"


@dataclass
class Unmet:
    """One dependency item that is not satisfied yet."""

    dep: Dep
    current_status: str | None  # target's status word (`todo` when absent), "not finished" (plan) or None (after/event)
    needed_level: str | None
    target: StepKey | PlanKey | None = None


@dataclass
class StepResult:
    bucket: str
    stem: str
    label: str
    title: str
    path: Path
    status: str | None
    rank: int
    state: str  # ready | waiting | broken
    deps: list[Dep] = field(default_factory=list)
    unmet: list[Unmet] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)  # broken reasons, in order found


@dataclass
class _Plan:
    bucket: str
    state: str
    stem: str
    path: Path
    doc: plan_parse.PlanDoc
    is_master: bool
    steps: dict[str, plan_parse.Step]
    no_pr: bool


def _blocked_text(value: str | None) -> str | None:
    """A `**Blocked by:**` value that still blocks (not empty, `none…`, `nothing…`), links flattened."""
    if value is None:
        return None
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", value).strip()
    if not text or CLEARED_BLOCK_RE.match(text.strip("`*_ ")):
        return None
    return text


def _status_word(status: str | None) -> str:
    """The leading status word (`merged`, `deployed`, ...); `todo` when there is no Status text."""
    found = STATUS_WORD_RE.match((status or "").strip().lower())
    return found.group(0) if found else "todo"


status_word = _status_word  # public name for the board's graph nodes


class Resolver:
    """Resolves every pending open-master step to ready | waiting | broken.

    `plan_index` is an injected sequence of `(bucket, state, topic, path)` (so `plan_deps` needs no knowledge of the
    store layout); `no_pr_buckets` are buckets where a bare `done` counts as merged; `today` is the UTC date.
    A pending step is one of an open master that is not settled (rank >= merged), not `moved`, and has a
    `**Branch:**` or `**Sub-plan:**`. A missing Depends-on line, a parse error, an unresolvable or ambiguous
    reference, a self-dependency or a cycle (plan edges included) is broken, never ready.
    """

    def __init__(self, plan_index: Iterable[IndexEntry], no_pr_buckets: set[str], today: date) -> None:
        self.no_pr_buckets = set(no_pr_buckets)
        self.today = today
        self._by_key: dict[PlanKey, dict[str, list[_Plan]]] = {}
        self._by_path: dict[Path, PlanKey] = {}
        self._pending: list[tuple[_Plan, plan_parse.Step]] = []
        self.results: list[StepResult] = []
        # dependent -> the pending steps it waits on (step, cross-plan step and plan edges); read by the board's `unblocks`
        self.edges: dict[StepKey, set[StepKey]] = {}
        self._load(plan_index)
        self._resolve()

    def lookup(self, bucket: str, stem: str, label: str) -> tuple[plan_parse.PlanDoc, plan_parse.Step, int] | None:
        """(plan doc, step, status rank) of any step of a master plan (open wins over completed); None when unknown or ambiguous."""
        plan, _error = self._find(bucket, stem)
        if plan is None or not plan.is_master:
            return None
        step = plan.steps.get(label)
        if step is None:
            return None
        return plan.doc, step, status_rank(step.status, step_no_pr(plan.no_pr, plan.path, plan.doc, step))

    # -- loading -----------------------------------------------------------------------------------------------
    def _load(self, plan_index: Iterable[IndexEntry]) -> None:
        for bucket, state, _topic, path in plan_index:
            path = Path(path)
            doc = plan_parse.parse_plan(path)
            is_master = plan_parse.reconcile_skip_reason(doc, path) is None
            steps: dict[str, plan_parse.Step] = {}
            if is_master:
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeDecodeError):
                    lines = []
                for step in [*doc.steps, *lettered_steps(lines)]:
                    steps.setdefault(str(step.n), step)
            plan = _Plan(bucket, state, path.stem, path, doc, is_master, steps, bucket in self.no_pr_buckets)
            self._by_key.setdefault((bucket, path.stem), {}).setdefault(state, []).append(plan)
            self._by_path[path.resolve()] = (bucket, path.stem)
            if state == "open" and is_master:
                for step in sorted(steps.values(), key=lambda s: s.start):
                    rank = status_rank(step.status, step_no_pr(plan.no_pr, plan.path, plan.doc, step))
                    if rank < RANKS["merged"] and (step.branch or step.sub_plan_link):
                        self._pending.append((plan, step))

    def _find(self, bucket: str, stem: str) -> tuple[_Plan | None, str | None]:
        """Open wins over completed; more than one match in the winning state is ambiguous."""
        states = self._by_key.get((bucket, stem), {})
        for state in ("open", "completed"):
            found = states.get(state, [])
            if len(found) > 1:
                return None, f"ambiguous plan {bucket}/{stem}"
            if found:
                return found[0], None
        return None, f"unknown plan {bucket}/{stem}"

    @staticmethod
    def _awaits_landing(plan: _Plan) -> bool:
        """A stronghold plan with a `stronghold/` branch counts as done only once its landing record exists."""
        return plan_awaits_landing(plan.bucket, plan.stem, plan.path, plan.doc, plan.no_pr)

    def _sub_plan_key(self, plan: _Plan, step: plan_parse.Step) -> PlanKey | None:
        link = step.sub_plan_link
        if not link or link == "none":
            return None
        found = plan_parse.resolve_link(plan.path, link)
        if found.path is None or not found.path.is_file():
            return None
        return self._by_path.get(found.path.resolve())

    # -- resolution --------------------------------------------------------------------------------------------
    def _resolve(self) -> None:
        pending: list[tuple[_Plan, plan_parse.Step]] = []
        for plan, step in self._pending:
            if len(self._by_key[(plan.bucket, plan.stem)].get("open", [])) > 1:
                # Two open copies of one stem: neither is trustworthy, so neither contributes nodes or edges.
                own_rank = status_rank(step.status, step_no_pr(plan.no_pr, plan.path, plan.doc, step))
                result = StepResult(
                    plan.bucket, plan.stem, str(step.n), step.title, plan.path, step.status, own_rank, "broken"
                )
                result.reasons.append(f"ambiguous plan {plan.bucket}/{plan.stem}")
                self.results.append(result)
            else:
                pending.append((plan, step))
        self._pending = pending
        nodes = {(p.bucket, p.stem, str(s.n)) for p, s in self._pending}
        owners: dict[PlanKey, list[StepKey]] = {}
        for plan, step in self._pending:
            sub = self._sub_plan_key(plan, step)
            if sub is not None:
                owners.setdefault(sub, []).append((plan.bucket, plan.stem, str(step.n)))
        edges: dict[StepKey, set[StepKey]] = {}
        own_sub: dict[StepKey, PlanKey] = {}
        for plan, step in self._pending:
            key = (plan.bucket, plan.stem, str(step.n))
            result = self._resolve_step(plan, step, nodes, owners, edges.setdefault(key, set()))
            if (sub := self._sub_plan_key(plan, step)) is not None:
                own_sub[key] = sub
            self.results.append(result)
        self.edges = edges
        self._mark_cycles(edges, own_sub)

    def _resolve_step(
        self,
        plan: _Plan,
        step: plan_parse.Step,
        nodes: set[StepKey],
        owners: dict[PlanKey, list[StepKey]],
        edges: set[StepKey],
    ) -> StepResult:
        label = str(step.n)
        own_rank = status_rank(step.status, step_no_pr(plan.no_pr, plan.path, plan.doc, step))
        result = StepResult(plan.bucket, plan.stem, label, step.title, plan.path, step.status, own_rank, "ready")
        deps: list[Dep] = []
        if step.depends is None:
            result.reasons.append("no Depends-on line")
        else:
            try:
                deps = parse_depends(step.depends)
            except DependsError as exc:
                result.reasons.append(f"Depends-on: {exc}")
        blocked = _blocked_text(step.blocked)
        if blocked:
            deps.append(Dep("event", text=blocked))
        result.deps = deps
        for dep in deps:
            if dep.kind == "step":
                self._resolve_step_dep(plan, label, dep, nodes, edges, result)
            elif dep.kind == "plan":
                self._resolve_plan_dep(dep, owners, edges, result)
            elif dep.kind == "after":
                if self.today < date.fromisoformat(dep.date or ""):
                    result.unmet.append(Unmet(dep, None, None))
            else:
                result.unmet.append(Unmet(dep, None, None))
        if result.reasons:
            result.state = "broken"
        elif result.unmet:
            result.state = "waiting"
        return result

    def _resolve_step_dep(
        self, plan: _Plan, label: str, dep: Dep, nodes: set[StepKey], edges: set[StepKey], result: StepResult
    ) -> None:
        bucket, stem = (dep.bucket, dep.stem) if dep.bucket and dep.stem else (plan.bucket, plan.stem)
        here: PlanKey = (plan.bucket, plan.stem)
        shown = f"Step {dep.label}" if (bucket, stem) == here else f"{bucket}/{stem} step {dep.label}"
        if (bucket, stem) == here:
            target_plan: _Plan | None = plan
        else:
            target_plan, error = self._find(bucket, stem)
            if target_plan is None:
                result.reasons.append(f"{shown}: {error}")
                return
            if not target_plan.is_master:
                result.reasons.append(f"{shown}: {bucket}/{stem} is not a master plan")
                return
        target = target_plan.steps.get(dep.label or "")
        if target is None:
            result.reasons.append(f"{shown}: no such step")
            return
        if (bucket, stem) == here and dep.label == label:
            result.reasons.append(f"self-dependency: step {label} depends on itself")
            return
        key = (target_plan.bucket, target_plan.stem, dep.label or "")
        if key in nodes:
            edges.add(key)
        if target_plan.state == "completed":
            if self._awaits_landing(target_plan):
                result.unmet.append(Unmet(dep, "awaiting landing", dep.level, key))
            return
        rank = status_rank(target.status, step_no_pr(target_plan.no_pr, target_plan.path, target_plan.doc, target))
        if rank < LEVEL_MIN[dep.level or DEFAULT_LEVEL] and rank != MOVED_RANK:
            result.unmet.append(Unmet(dep, _status_word(target.status), dep.level, key))

    def _resolve_plan_dep(
        self, dep: Dep, owners: dict[PlanKey, list[StepKey]], edges: set[StepKey], result: StepResult
    ) -> None:
        bucket, stem = dep.bucket or "", dep.stem or ""
        target_plan, error = self._find(bucket, stem)
        if target_plan is None:
            result.reasons.append(f"{bucket}/{stem}: {error}")
            return
        edges.update(owners.get((bucket, stem), []))
        if self._awaits_landing(target_plan):
            result.unmet.append(Unmet(dep, "awaiting landing", dep.level, (bucket, stem)))
            return
        if target_plan.state == "completed" or target_plan.doc.finished is True:
            return
        result.unmet.append(Unmet(dep, "not finished", dep.level, (bucket, stem)))

    def _mark_cycles(self, edges: dict[StepKey, set[StepKey]], own_sub: dict[StepKey, PlanKey]) -> None:
        by_key = {(r.bucket, r.stem, r.label): r for r in self.results}
        for scc in _components(edges):
            if len(scc) == 1:
                (only,) = scc
                if only not in edges.get(only, set()):
                    continue
                sub = own_sub.get(only)
                reason = (
                    f"cycle: step {only[2]} waits on its own sub-plan {sub[0]}/{sub[1]}"
                    if sub is not None
                    else f"cycle: step {only[2]} waits on itself"
                )
            else:
                members = ", ".join(f"{k[0]}/{k[1]} step {k[2]}" for k in sorted(scc))
                reason = f"cycle: {members}"
            for key in scc:
                result = by_key[key]
                result.reasons.append(reason)
                result.state = "broken"


def _components(edges: dict[StepKey, set[StepKey]]) -> list[list[StepKey]]:
    """Strongly connected components (Tarjan, iterative); each member of a cycle appears in a component."""
    index: dict[StepKey, int] = {}
    low: dict[StepKey, int] = {}
    on_stack: set[StepKey] = set()
    stack: list[StepKey] = []
    out: list[list[StepKey]] = []
    counter = 0
    for root in sorted(edges):
        if root in index:
            continue
        work: list[tuple[StepKey, list[StepKey]]] = [(root, sorted(edges.get(root, ())))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, todo = work[-1]
            if todo:
                nxt = todo.pop()
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, sorted(edges.get(nxt, ()))))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                comp: list[StepKey] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    comp.append(member)
                    if member == node:
                        break
                out.append(comp)
    return out
