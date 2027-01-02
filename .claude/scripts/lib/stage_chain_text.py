"""Plain-words helpers shared by the chain CLI, the window program and the overview: how old, what happens next, where a
master run stands, and a plan's short title. Pure reads; nothing here prints, locks or writes. Imports only
stage_chain, stage_result, plan_parse, plan_naming and the standard library (never the CLI)."""

from __future__ import annotations

import datetime
import sys
import time
import zoneinfo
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


USAGE_FAR = 86400  # a reset more than this far away is named with its day


def usage_time(stamp: object, now: int, weekly: bool = False) -> str:
    """A usage-limit time as the user reads it, Pacific time with UTC alongside. Near: `4:00 AM PST (12:00 UTC)`; a weekly
    limit or one more than 24 h away names the day: `Thu Dec 31, 4:00 AM PST (Thu 12:00 UTC)`. `unknown` for no time."""
    if not stage_chain.is_int(stamp):
        return "unknown"
    try:
        utc = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc)
    except (OverflowError, ValueError, OSError):
        return "unknown"
    far = weekly or stamp - now > USAGE_FAR
    try:
        local = utc.astimezone(zoneinfo.ZoneInfo("America/Los_Angeles"))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError, OverflowError):
        return utc.strftime("%a %b %-d, %H:%M UTC" if far else "%H:%M UTC")
    if far:
        return f"{local.strftime('%a %b %-d, %-I:%M %p %Z')} ({utc.strftime('%a %H:%M')} UTC)"
    return f"{local.strftime('%-I:%M %p %Z')} ({utc.strftime('%H:%M')} UTC)"


MODEL_NAMES = {"seven_day_opus": "Opus", "seven_day_sonnet": "Sonnet"}


def usage_label(rate_type: object) -> str | None:
    """`session`, `weekly`, or the model a model-specific weekly limit names; None for a kind nobody knows."""
    if not isinstance(rate_type, str):
        return None
    if rate_type in MODEL_NAMES:
        return MODEL_NAMES[rate_type]
    if rate_type == "five_hour":
        return "session"
    return "weekly" if rate_type.startswith("seven_day") else None


def reset_phrase(rec: dict, now: int) -> str:
    """When the limit resets, without the closing period: `Resets <time>` or `Reset time unknown`."""
    if rec["unknown_reset"]:
        return "Reset time unknown"
    label = usage_label(rec.get("rate_type"))
    return f"Resets {usage_time(rec['reset_at'], now, label not in (None, 'session'))}"


def usage_message(rec: dict, chains: int, plan: str, now: int) -> str:
    """The one message of a usage-limit episode (info, sent at once)."""
    label = usage_label(rec.get("rate_type"))
    model = rec.get("rate_type") in MODEL_NAMES
    head = "Claude usage limit reached" + (f" ({label} limit)" if label else "") + ("; only its stages are paused" if model else "") + "."
    when = reset_phrase(rec, now) + ("; one chain retries every 30 minutes, then every hour, for up to 7 days."
                                    if rec["unknown_reset"] else ".")
    paused = "1 chain paused so far; it continues by itself." if chains == 1 else \
        f"{chains} chains paused so far; they continue by themselves."
    return f"{head} {when} {paused} To try sooner: make chain-resume PLAN={plan}."


def usage_change_message(rec: dict, widened: bool, plan: str, now: int) -> str:
    """The one further message of an episode: the hold now covers every stage, or its end moved more than an hour later."""
    what = "all chains are now paused" if widened else "now resets later"
    when = reset_phrase(rec, now) + "."
    return f"Claude usage limit changed: {what}. {when} To try sooner: make chain-resume PLAN={plan}."


def usage_exhausted_text(plans: list[str]) -> str:
    """The one notice of chains whose week ended: each chain's resume command whole while they fit, then `+N more`."""
    lead = f"Claude {stage_chain.USAGE_EXHAUSTED_REASON}; resume each with"
    chosen: list[str] = []
    for index, plan in enumerate(plans):
        left = len(plans) - index - 1
        tail = f"; +{left} more: make chain-ls" if left else ""
        text = f"{lead}: " + "; ".join([*chosen, f"make chain-resume PLAN={plan}"]) + tail
        if len(text) > stage_chain.MAX_NOTICE and chosen:
            break
        if len(text) > stage_chain.MAX_NOTICE:
            return f"{lead}: +{len(plans)} more: make chain-ls"[:stage_chain.MAX_NOTICE]
        chosen.append(f"make chain-resume PLAN={plan}")
    left = len(plans) - len(chosen)
    return f"{lead}: " + "; ".join(chosen) + (f"; +{left} more: make chain-ls" if left else "")


OFF_TEXT = "nothing is tried until chain-on"
NO_ROOM_PREFIXES = ("usage-reset-passed:no capacity", "usage-probe:no capacity", "exit-wait:no capacity")


def try_clause(next_try: object, now: int, off: bool) -> str:
    """`next try <t>`; `next try at the next tick` for a time that has passed (status never names a past time); and while
    chaining is off, that nothing is tried until `chain-on` (no text promises a try then)."""
    if off:
        return OFF_TEXT
    if not stage_chain.is_int(next_try) or next_try <= now:
        return "next try at the next tick"
    return f"next try {usage_time(next_try, now)}"


def usage_no_room(chain: dict) -> bool:
    """Is this held chain's resume or probe deferred for lack of room (the marker its last deferral left)?"""
    return chain.get("state") == "usage-limited" and str(chain.get("last_hold") or "").startswith(NO_ROOM_PREFIXES)


def _limited_text(hold: dict, chain: dict) -> str:
    """A `usage-limited` chain's own text, every time from that chain. Precedence: no room, refused, quick hits, then the
    plain known / unknown wait."""
    now, off = hold["now"], hold["off"]
    command = f"make chain-resume PLAN={chain['repo']}/{chain['plan']}"
    known = stage_chain.is_int(chain.get("usage_reset_at"))
    ends = f"tries until {usage_time(stage_chain.usage_week_end(chain, now), now)}"
    tried = stage_chain.usage_next_try(chain, hold["next_probe"], now)
    tried = hold["next_try"] if tried is None else tried
    if usage_no_room(chain):
        lead = "the usage reset has passed; the resume" if known else "the next try"
        return f"{lead} waits for room; {OFF_TEXT}; {ends}" if off else f"{lead} waits for room and starts by itself; {ends}"
    refused = chain.get("usage_refused")
    reset_passed = known and now >= chain["usage_reset_at"] + stage_chain.USAGE_HOLD
    if isinstance(refused, dict) and (reset_passed or not known):
        why = stage_chain.public_text(refused.get("why"), 120) or "no reason recorded"
        if known:
            return f"the usage reset has passed; the resume waits ({why}); {'retried every minute' if not off else OFF_TEXT}; {ends}"
        return f"held (usage limit, reset time unknown); the last try was refused ({why}); {try_clause(tried, now, off)}; {ends}"
    hits = chain.get("usage_quick_hits")
    if stage_chain.is_int(hits) and hits > 0:
        return f"hit the usage limit again right after resuming; {try_clause(tried, now, off)}; {ends}"
    if known:
        if off and tried <= now:
            return f"held (usage limit); {OFF_TEXT}; {ends}; {command} ends it"
        until = "the next tick" if tried <= now else usage_time(tried, now, hold["weekly"])
        return f"held until {until}; {ends}; {command} ends it"
    return f"held (usage limit, reset time unknown); {try_clause(tried, now, off)}; {ends}; {command} ends it"


def usage_hold_text(hold: dict | None, chain: dict) -> str | None:
    """What a chain that a usage hold covers says it is waiting for (`hold` from `stage_chain_usage.hold_view`): what it
    waits for, the next try, when trying ends and the one command that ends it. A limited chain takes its values from
    itself; a chain the hold only keeps from launching takes the episode's. None when no hold covers this chain."""
    if not isinstance(hold, dict):
        return None
    if chain["state"] == "usage-limited":
        return _limited_text(hold, chain)
    if not str(chain.get("last_hold") or "").endswith("a usage limit is in force"):
        return None  # only a chain whose wanted launch the hold actually refused
    now = hold["now"]
    command = f"make chain-resume PLAN={hold['plan']}" if hold.get("plan") else "make chain-ls"
    ends = f"tries until {usage_time(hold['ends_at'], now)}"
    if hold["unknown"]:
        return f"held (usage limit, reset time unknown); {try_clause(hold['next_try'], now, hold['off'])}; {ends}; {command} ends it"
    if hold["until"] <= now:  # the hold ends this tick: never a past time
        over = OFF_TEXT if hold["off"] else "it is tried at the next tick"
        return f"held (usage limit); {over}; {ends}; {command} ends it"
    return f"held until {usage_time(hold['until'], now, hold['weekly'])} (usage limit); {ends}; {command} ends it"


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


def next_action(chain: dict, session_gone: bool | None = None, facts: dict | None = None, hold: dict | None = None) -> str:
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
        "main-watch": "nothing; the chain watches the runs on main and goes on by itself",
        "waiting-capacity": "starts by itself when there is room",
        "waiting-retry": retry_text(chain),
        "needs-user": f"decide, then {stage_chain.resume_command(chain)}",
        "blocked": f"fix the cause, then {stage_chain.resume_command(chain)}",
        "parked": f"{stage_chain.resume_command(chain)} when ready",
    }
    text = table.get(state, "-")
    split_hold = stage_chain.split_hold_of(chain)
    if split_hold is not None:  # a merged part's next part waits: never "merge PR <N>" for a PR that is already merged
        text = f"PR {split_hold['pr']} is merged; next part waits: {split_hold['why']}"
    if state == "usage-limited" and not isinstance(hold, dict) \
            and str(chain.get("last_hold") or "").startswith("usage-reset-passed:no capacity"):
        text = "the usage reset has passed; the resume waits for room and starts by itself"  # no hold view: no times
    elif state in ("usage-limited", "starting", "running", "waiting-capacity", "waiting-retry", "waiting-merge",
                   "waiting-ui-push", "main-watch"):
        held = usage_hold_text(hold, chain)  # the usage hold's own end, in Pacific time, and the one command that ends it
        if held is not None:
            text = held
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


def master_next_action(run: dict, chain: dict | None = None) -> str:
    """The run's next action; when its live `chain` has a split hold, that chain's own `next:` text."""
    if isinstance(chain, dict) and run.get("state") != "needs-user" and stage_chain.split_hold_of(chain) is not None:
        return next_action(chain)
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
