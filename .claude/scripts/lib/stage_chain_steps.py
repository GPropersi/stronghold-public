#!/usr/bin/env python3
"""The step check of a master step's chain (stdlib only): may this chain still PLAN its step?

A chain that starts at `plan-creator` runs for a step of a master plan whose plan file does not exist yet. Nothing about
that step was proven by a record, so before every launch of `plan-creator` (never of a session resume) the chain asks
this gate. The answer (`step_ok` in the observations) is a dict:

    {"ok": True}                                     the master is open and parses, the step is `ready` with rank 0
                                                     (nothing started), and no plan has the chain's name
    {"ok": False, "kind": K, "reason": text}         K is `plan-exists`, `master`, `step` or `request` (the request file
                                                     of a `plan` start: gone, too big, a link or blank); `unchecked` when the check
                                                     itself failed (anything unexpected is a no, never a yes)

`StepGate.check` reads local files only (the master, the plan store), never GitHub, and never raises. `FakeStepGate` is
the double the tests use. The order of the answers is fixed: master first, then an existing plan of the name, then the
step, so a step the user planned by hand reads as `plan-exists` (the notice then names the plan-reviewer start).
"""

from __future__ import annotations

import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import plan_deps  # noqa: E402
import plan_lifecycle  # noqa: E402
import plan_parse  # noqa: E402
import stage_chain  # noqa: E402
import stage_result  # noqa: E402

OK_ANSWER = {"ok": True}


REQUEST_MAX = 20000  # bytes a request file may hold


def refusal(kind: str, reason: str) -> dict:
    return {"ok": False, "kind": kind, "reason": " ".join(str(reason).split())[:200]}


def request_problem(repo: str, request: object) -> str | None:
    """None when `request` is a usable request file of the bucket `repo`, else why not: the file
    `<plans>/<repo>/open/<topic>/research/request.md` (the path resolved through `stage_result.plans_dir()`), no link
    anywhere on the way down, a regular, non-blank `.md` of at most REQUEST_MAX bytes. Reads local files only."""
    if not isinstance(request, str) or not stage_chain.REQUEST_PATH.match(request):
        return "the request is not a plain path"
    path = Path(request)
    if len(path.parts) < 5 or path.parts[-1] != "request.md" or path.parts[-2] != "research" or path.parts[-4] != "open":
        return "the request is not under open/<topic>/research/request.md"
    expected = stage_result.plans_dir() / repo / "open" / path.parts[-3] / "research" / "request.md"
    if path != expected:
        return "the request is not in this bucket's plans folder"
    walk = stage_result.plans_dir()
    info = None
    for part in expected.relative_to(walk).parts:
        walk = walk / part
        try:
            info = os.lstat(walk)
        except FileNotFoundError:
            return "the request file is gone"
        except OSError as exc:
            return f"the request file cannot be read ({type(exc).__name__})"
        if stat.S_ISLNK(info.st_mode):
            return "the request file is, or sits behind, a link"
    if info is None or not stat.S_ISREG(info.st_mode):
        return "the request is not a regular file"
    if info.st_size > REQUEST_MAX:
        return f"the request file is over {REQUEST_MAX:,} bytes"
    try:
        fd = os.open(expected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return "the request is not a regular file"
            data = handle.read(REQUEST_MAX + 1)
    except OSError as exc:
        return f"the request file cannot be read ({type(exc).__name__})"
    if len(data) > REQUEST_MAX:
        return f"the request file is over {REQUEST_MAX:,} bytes"
    if not data.strip():
        return "the request file is empty"
    return None


class StepGate:
    def check(self, repo: str, plan: str, parent: object, request: str | None = None) -> dict:
        raise NotImplementedError


def check_chain(gate: StepGate | None, chain: dict) -> dict:
    """The step answer for a chain (its repo, plan and parent, or its request). A gate that raises or answers oddly is
    a no. A chain with no `request` is asked exactly as before (three arguments)."""
    gate = gate or RealStepGate()
    try:
        request = chain.get("request")
        if request is None:
            answer = gate.check(chain["repo"], chain["plan"], chain.get("parent"))
        else:
            answer = gate.check(chain["repo"], chain["plan"], chain.get("parent"), request=request)
    except Exception as exc:  # noqa: BLE001 - a crash in the check must never read as a yes
        return refusal("unchecked", f"the check failed: {type(exc).__name__}")
    return answer if isinstance(answer, dict) and isinstance(answer.get("ok"), bool) else refusal("unchecked", "no answer")


def wanted(chain: dict, resuming: bool = False) -> bool:
    """Does this chain face a plan-creator launch decision now (so the step must be checked)? A chain whose link is
    plan-creator that has not launched it yet, is queued for it, or (`resuming`) is stopped and being resumed by the
    user. No other chain is ever checked: its observations carry no `step_ok` and the tick builds no resolver for it."""
    if chain.get("from_stage") != stage_chain.FIRST_STAGE or chain.get("link") != stage_chain.FIRST_STAGE:
        return False
    state, intent = chain.get("state"), chain.get("intent")
    if state == "starting":
        return True
    if state == "waiting-capacity":
        return isinstance(intent, dict) and intent.get("phase") == "queued" \
            and intent.get("stage") == stage_chain.FIRST_STAGE and intent.get("kind") == "launch"
    return resuming and state in ("needs-user", "blocked")


def _unmet_words(result: plan_deps.StepResult) -> str:
    parts = []
    for unmet in result.unmet:
        dep = unmet.dep
        if dep.kind == "step":
            where = f"{dep.bucket}/{dep.stem} " if dep.bucket and dep.stem else ""
            parts.append(f"{where}step {dep.label}")
        elif dep.kind == "plan":
            parts.append(f"plan {dep.bucket}/{dep.stem}")
        elif dep.kind == "after":
            parts.append(f"date {dep.date}")
        else:
            parts.append(f"event {dep.text or '?'}")
    return ", ".join(parts) or "a dependency"


class RealStepGate(StepGate):
    """The real check: the plan store under the stronghold (`PLANS_DIR` and `STRONGHOLD_DIR` move it for tests)."""

    def check(self, repo: str, plan: str, parent: object, request: str | None = None) -> dict:
        try:
            if request is not None:
                return self.request_answer(repo, plan, parent, request)
            if stage_chain.parent_problems(parent, False) or not isinstance(parent, dict):
                return refusal("unchecked", "the chain's parent is malformed")
            problem = self.master_problem(parent["master_repo"], parent["master"])
            if problem:
                return refusal("master", problem)
            if self.plan_exists(repo, plan):
                return refusal("plan-exists", f"a plan named {repo}/{plan} exists")
            return self.step_answer(parent)
        except Exception as exc:  # noqa: BLE001 - anything unexpected is a no
            return refusal("unchecked", f"the check failed: {type(exc).__name__}")

    def request_answer(self, repo: str, plan: str, parent: object, request: str) -> dict:
        """The check of a request chain: the request file is still usable and no plan of the name exists."""
        if parent is not None:
            return refusal("unchecked", "a chain has a parent or a request, not both")
        problem = request_problem(repo, request)
        if problem:
            return refusal("request", problem)
        if self.plan_exists(repo, plan):
            return refusal("plan-exists", f"a plan named {repo}/{plan} exists")
        return dict(OK_ANSWER)

    @staticmethod
    def master_problem(bucket: str, name: str) -> str | None:
        """None when the master is an open plan that parses and has steps, else why not."""
        try:
            path = stage_result.find_plan(bucket, name)
        except stage_result.Ambiguous as exc:
            return str(exc)
        if path is None:
            return f"{bucket}/{name} not found"
        if path.parent.parent.name != "open":
            return f"{bucket}/{name} is not open"
        try:
            doc = plan_parse.parse_plan(path)
        except Exception as exc:  # noqa: BLE001
            return f"{bucket}/{name} does not parse ({type(exc).__name__})"
        return None if doc.steps else f"{bucket}/{name} has no steps"

    @staticmethod
    def plan_exists(bucket: str, name: str) -> bool:
        try:
            return stage_result.find_plan(bucket, name) is not None
        except stage_result.Ambiguous:
            return True  # several plans of the name: certainly taken

    @staticmethod
    def resolver() -> plan_deps.Resolver:
        store = plan_lifecycle.Store(stage_result.stronghold_root())
        store.plans = stage_result.plans_dir()
        no_pr = set(store.ctx.cfg["fixed_buckets"].values())
        today = datetime.fromtimestamp(stage_result.now(), timezone.utc).date()
        return plan_deps.Resolver(plan_lifecycle.plan_index(store), no_pr, today)

    def step_answer(self, parent: dict) -> dict:
        label = parent["step"]
        found = next((r for r in self.resolver().results
                      if (r.bucket, r.stem, r.label) == (parent["master_repo"], parent["master"], label)), None)
        if found is None:
            return refusal("step", f"step {label} is not pending (merged, moved or without a Branch)")
        if found.rank != plan_deps.RANKS["todo"]:
            return refusal("step", f"step {label} is already {found.status or 'started'}")
        if found.state == "broken":
            return refusal("step", f"step {label} is broken: {'; '.join(found.reasons)}")
        if found.state != "ready":
            return refusal("step", f"step {label} waits for {_unmet_words(found)}")
        return dict(OK_ANSWER)


class FakeStepGate(StepGate):
    """A scripted gate: `answers` is one answer for every call, or a list consumed in order (the last one repeats)."""

    def __init__(self, answers: dict | list[dict] | None = None) -> None:
        self.answers = answers if answers is not None else dict(OK_ANSWER)
        self.calls: list[tuple] = []

    def check(self, repo: str, plan: str, parent: object, request: str | None = None) -> dict:
        self.calls.append((repo, plan, parent) if request is None else (repo, plan, parent, request))
        if isinstance(self.answers, list):
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return self.answers
