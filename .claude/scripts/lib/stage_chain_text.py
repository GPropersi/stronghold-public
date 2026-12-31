"""Plain-words helpers shared by the chain CLI, the window program and the overview: how old, what happens next, where a
master run stands, and a plan's short title. Pure reads; nothing here prints, locks or writes. Imports only
stage_chain, stage_result, plan_parse, plan_naming and the standard library (never the CLI)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan_naming  # noqa: E402
import plan_parse  # noqa: E402
import stage_chain  # noqa: E402
import stage_result  # noqa: E402


def age(seconds: int) -> str:
    seconds = max(0, seconds)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def unconfirmed_launch(chain: dict) -> bool:
    """A launch was decided and never confirmed: a session may be running that the chain cannot name or adopt."""
    intent = chain.get("intent")
    return isinstance(intent, dict) and intent.get("phase") in ("launching", "launched") \
        and chain.get("state") not in stage_chain.TERMINAL


def retry_text(chain: dict) -> str:
    """What a `waiting-retry` chain does by itself: when it checks again (local time) and which try that is."""
    retry = chain.get("retry")
    if not isinstance(retry, dict) or not stage_chain.is_int(retry.get("next_at")) or not stage_chain.is_int(retry.get("count")):
        return "checks again by itself"
    when = time.strftime("%H:%M", time.localtime(retry["next_at"]))
    return f"rechecks by itself at {when}, try {retry['count'] + 1} of {stage_chain.LIMITS['max_retries_per_stage']}"


def next_action(chain: dict, session_gone: bool | None = None, facts: dict | None = None) -> str:
    """What the user does next. `session_gone` True (the listing shows the waiting session was closed) swaps "settle it in
    its chat" for the resume command; None (unknown) and False keep the usual text. `facts` (the session facts of
    `stage_chain.resume_subject`, as `chain-resume` reads them) makes a stopped chain name `chain-resume` only when it will
    act (`stage_chain.resume_help`); without them (the listing could not be read) the text is the one it always was."""
    state, link = chain["state"], chain["link"]
    if unconfirmed_launch(chain):
        return "launch never confirmed: check claude agents, cancel, then start again (make chain-resume is refused)"
    table = {
        "starting": f"launch {chain['from_stage']} on the next tick",
        "running": f"wait for the {link} record",
        "waiting-user": "answer the waiting question",
        "usage-limited": "wait for the usage limit to reset",
        "waiting-ui-push": "run /git-push yourself",
        "waiting-merge": f"merge PR {chain.get('pr')}",
        "waiting-capacity": "starts by itself when there is room",
        "waiting-retry": retry_text(chain),
        "needs-user": f"decide, then {stage_chain.resume_command(chain)}",
        "blocked": f"fix the cause, then {stage_chain.resume_command(chain)}",
        "parked": f"{stage_chain.resume_command(chain)} when ready",
    }
    text = table.get(state, "-")
    named = stage_chain.named_stop_line(chain) if state in ("needs-user", "blocked") else None
    mode, why = stage_chain.resume_help(chain, facts) if isinstance(facts, dict) and state in ("needs-user", "blocked") \
        else ("fresh", "")
    if mode == "none":  # `chain-resume` would only be refused: the user's own action instead
        text = why
    elif named is not None and mode in ("continue", "reopen"):
        text = f"{stage_chain.resume_command(chain)} asks its session to check again"
    elif named is not None:  # an open session that can still go on: `chain-resume` would only be refused
        text = named
    elif chain["link"] in stage_chain.GONE_LINE_STAGES and chain.get("reason") in (
            f"{chain['link']} reported blocked", f"{chain['link']} needs a decision"):
        text = stage_chain.gone_line(chain) if session_gone is True else \
            f"settle it in its chat (goes on by itself when the stage finishes), or {stage_chain.resume_command(chain)}"
    return text + (" (shadow: would launch only)" if chain["shadow"] and text != "-" else "")


def step_total(run: dict) -> str:
    """How many steps the master plan of a run has, `?` when the plan is not an open, parsable plan with steps
    (the golden test in test_stage_chain_text pins `? steps` for a plan with none)."""
    try:
        bucket, name = stage_result.split_plan_arg(f"{run['repo']}/{run['plan']}")
        path = stage_result.find_plan(bucket, name)
        if path is None or path.parent.parent.name != "open":
            return "?"
        doc = plan_parse.parse_plan(path)
    except Exception:  # noqa: BLE001 - a plan that cannot be read is "?", never a crash of the caller
        return "?"
    return str(len(doc.steps)) if doc.steps else "?"


def master_next_action(run: dict) -> str:
    resume = f"make chain-resume PLAN={run['repo']}/{run['plan']}"
    table = {
        "reviewing": "the master's review runs by itself",
        "step": "wait for the step's chain; merge its PR when asked",
        "idle": "the next step starts on the next masters pass",
        "needs-user": f"decide, then {resume}",
    }
    return table.get(run["state"], "-") + (" (practice: logs only)" if run["practice"] and run["state"] in table else "")


def master_where(run: dict) -> str:
    """Where a master run stands: `step N of M`, `reviewing the master`, or `M steps`."""
    return f"step {run['step']} of {step_total(run)}" if run["step"] else (
        "reviewing the master" if run["state"] == "reviewing" else f"{step_total(run)} steps")


CHAIN_WHERE = {"plan-creator": "planning", "plan-reviewer": "in plan review", "run-plan": "building",
               "git-push": "pushing and in review", "split-pr": "splitting the PR"}


def chain_where(chain: dict) -> str:
    """Where a chain stands in plain words (its current stage)."""
    return CHAIN_WHERE.get(chain.get("link"), str(chain.get("link")))


def plan_title(repo: str, plan: str, cap: int | None = None) -> str:
    """The plan's `short_title`, read leniently; the plan name when there is none or the file cannot be read; cut to
    `cap` characters when given."""
    title = plan
    try:
        bucket, name = stage_result.split_plan_arg(f"{repo}/{plan}")
        path = stage_result.find_plan(bucket, name)
        if path is not None:
            title = plan_naming.short_title(plan_parse.parse_plan(path)) or plan
    except Exception:  # noqa: BLE001 - any failure falls back to the plan name
        title = plan
    return title[:max(0, cap)] if cap is not None else title
