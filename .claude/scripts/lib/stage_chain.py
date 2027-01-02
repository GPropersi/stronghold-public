#!/usr/bin/env python3
"""The stage-chain state machine: a pure function (chain, observations, now, config) -> (new chain, actions).

Nothing here touches the disk, the clock, `claude` or the network; the callers (stage_chain_cli.py now, the tick in
Step 5) read the world into `obs`, persist `Decision.chain`, then perform `Decision.actions` through the session
adapter. Contract: plans/stronghold/open/skill-stage-chaining/skill-stage-chaining.md (Design, Step 4).

Fail closed everywhere: a launch needs `obs["mode"] == "live"`, `obs["off"] is False`, a valid config, a known
24 h launch count, `obs["capacity"] is True`, an attributable current record, and a (state, observation) pair in
LAUNCH_TABLE whose `enabled_by` step is in ENABLED_STEPS. Anything else is `needs-user`, a hold, or a wait.

Observation shape (`obs`), built by the caller; a missing or malformed part reads as "unknown", never as "fine":

    off            True (kill switch on) | False | None (unreadable)
    mode           "live" | anything else (= observe)
    records        {stage: <`stage-result.sh check --json` output>}   (status, exit, reasons, record, ...)
    session        {"kind": busy|waiting|finished|failed|vanished|stopped-reboot|stopped-user|stopped-unclear|unknown,
                    "finished_at": epoch, "lost_at": epoch, "waiting_seen": bool, "why": text (unknown only)} | None
    capacity       True | False | None (unmeasured)
    other_active   chained sessions of other chains (limit: config max_active)
    launches_24h   launches by all chains in the last 24 h (limit 12) | None (unknown)
    plan_ok        True when the plan is open and parses (needed to start `plan-reviewer`)
    pr             {"event": merged|merged-split|closed|ci-failed|dirty|behind|needs-user|none,
                    "reason": str, "merge_key": str}
    usage_reset_at epoch | None
    last_tick_at   epoch of the previous tick (heartbeat) | None; a `now` before it is a clock jump back
    after_merge    {"count": int | None, "error": str | None, "pr": int | None}: the plan's unticked after-merge boxes
                   (None: unreadable) and, for a split, the last part's PR; absent for a stronghold or finished chain
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import re
from dataclasses import dataclass, field

from stage_result import STOP_CAUSES  # the `--cause` values of a git-push needs-user record (the writer owns them)

SCHEMA = 1

STATES = ("starting", "running", "waiting-user", "usage-limited", "waiting-ui-push", "waiting-merge", "main-watch",
          "waiting-capacity", "waiting-retry", "finished", "needs-user", "blocked", "parked", "cancelled")
TERMINAL = ("finished", "cancelled")
ACTIVE = tuple(state for state in STATES if state not in TERMINAL)
WATCHING = ("running", "waiting-user")  # states that watch one launched session for its record

AFTER_MERGE_ROWS = 101  # this plan's own step space; the original contract uses 13-15
# Steps whose launch rows may fire; Step 13 adds 13 (fixer rows), Step 14 adds 14 (split rows), 101 the after-merge rows.
ENABLED_STEPS: frozenset[int] = frozenset({13, 14, AFTER_MERGE_ROWS})
AFTER_MERGE_READ_RETRY_S = 600  # a plan whose after-merge items cannot be read at a merge is retried this long, then the user is asked
AFTER_MERGE_LOG_EVERY = 60  # the read error of that retry is logged at most this often
LEAVE_LEAD = "to leave the rest run "  # an after-merge notice starts with this and the leave command, which is never cut

# The only (state, observation) pairs that may cause a launch or resume: (states, observation, action, enabled_by).
# `resume-command` is the user's `chain-resume`, which launches the stage once more when its record is current.
LAUNCH_TABLE: tuple[tuple[tuple[str, ...], str, str, int | None], ...] = (
    (("starting",), "start-accepted-first-record-valid", "launch", None),
    (("running",), "record-ready", "launch", None),
    (("running",), "record-split-handoff", "launch", 14),
    (("running", "waiting-user"), "session-lost", "resume", None),
    (("running", "waiting-user"), "split-pending-idle", "launch", 14),
    (("waiting-ui-push",), "record-split-handoff-other-session", "launch", 14),
    (("waiting-merge",), "pr-merged-split", "launch", 14),
    (("waiting-merge",), "pr-merged-checks", "launch", AFTER_MERGE_ROWS),
    (("running",), "record-split-complete-checks", "launch", AFTER_MERGE_ROWS),
    (("starting",), "start-after-merge", "launch", AFTER_MERGE_ROWS),
    (("waiting-merge",), "pr-ci-failed", "launch", 13),
    (("waiting-merge",), "pr-dirty", "launch", 13),
    (("waiting-merge",), "pr-behind", "launch", 13),
    (("main-watch",), "main-run-failed", "launch", 13),  # main's CI failed twice: one `--main-run` fixer per commit
    (("main-watch",), "pr-merged-checks", "launch", AFTER_MERGE_ROWS),  # the watch ended: the merge goes on as it always did
    (("main-watch",), "record-split-complete-checks", "launch", AFTER_MERGE_ROWS),
    (("waiting-capacity",), "capacity-available", "launch", None),
    (("waiting-retry",), "retry-due", "resume", None),
    (("starting", "running", "waiting-user", "waiting-ui-push", "waiting-merge", "waiting-retry", "needs-user", "blocked",
      "usage-limited"), "exit-wait", "resume", None),
    (("running", "waiting-user", "waiting-merge", "needs-user", "blocked"), "repair-resume", "resume", None),
    (("running", "waiting-user", "waiting-merge", "needs-user", "blocked"), "repair-launch", "launch", None),
    (("usage-limited",), "usage-reset-passed", "resume", None),
    (("usage-limited",), "usage-probe", "resume", None),
    (("needs-user", "blocked"), "record-ready-after-stop", "launch", None),
    (("waiting-user", "parked", "needs-user", "blocked", "waiting-retry", "cancelled", "finished"), "user-resume", "resume-command", None),
)
# What kinds of action a table row's action may produce.
ACTION_TYPES = {"launch": ("launch",), "resume": ("resume",), "release": (), "resume-command": ("launch",)}

# The stage whose record authorizes launching a stage (None: only the plan itself).
PREREQ = {"plan-reviewer": None, "run-plan": "plan-reviewer", "git-push": "run-plan", "split-pr": "git-push"}
START_STAGES = tuple(PREREQ)  # what a typed `start --from` accepts; plan-creator is started only by a master run
PREREQ_RESULTS = ("ready", "split-handoff", "waiting-merge")
FIRST_STAGE = "plan-creator"  # the stage a step chain starts at; its `ready` record authorizes plan-reviewer
LIMITS = {
    "max_active": 1,  # configurable up to MAX_ACTIVE_CEILING
    "max_resumes_per_stage": 2,
    "max_launches_per_chain": 20,
    "max_launches_per_day": 160,
    "fixer_rounds": 3,
    "behind_per_day": 3,
    "max_retries_per_stage": 2,
}
RETRY_WAITS = (600, 1800)  # seconds after a retryable block for the first and the second re-check
# A literal copy of stage_result.RETRY_CAUSES (the machine imports no local module; a test pins the equality).
RETRY_CAUSES = ("outside-check", "low-memory", "lock-busy")
RETRY_STAGES = (FIRST_STAGE, "plan-reviewer", "run-plan", "git-push", "split-pr")  # the only stages a retry cause is honoured for
# Literal copies of stage_result.REPAIRS and REPAIR_STAGES (a test pins the equality).
REPAIRS = ("finish-own-work", "rerun-stage", "push-again")
REPAIR_STAGES = {
    "finish-own-work": RETRY_STAGES,
    "rerun-stage": ("run-plan", "git-push", "split-pr"),
    "push-again": ("split-pr",),
}
RECHECK_REPORTED = "reported blocker"  # the `recheck` of a re-check that is not a timed retry (no cause named)
RETRY_KEYS = ("retry", "recheck_stage", "launch_recheck", "stop_kind", "exit_wait", "returned", "stop_cause",
              "repairs", "launched", "held_repair", "pending_repair",
              "limit_stop")  # the optional chain keys of a retry, of a split stop, of a launch-limit stop, of a resume waiting for an exit and of the repairs; all gone at finish and cancel
MAX_REPAIRS = 2  # repairs per stage per chain; `finish-own-work` at most once of them
REPAIR_HELD_KEY = "repair-held"  # `not_ready_key` of a repair that is held or called off (timed like a split wait)
REPAIR_HELD_REASON = "a repair could not be started for an hour: the session was never idle or the launch kept being called off"
# What a repair says to the session it resumes (constants only: no record text ever reaches the prompt).
REPAIR_PROMPTS = {
    "finish-own-work": "You stopped before finishing. Finish the work you started in this stage and write its result "
                       "record; do not repeat completed steps and do not assume any question was answered.",
}
EXIT_WAIT_ATTEMPTS = 5  # a resume called off because the stopped session was still exiting is asked for again this many times
EXIT_WAIT_REASON = "a stopped session's process kept running, so it was not resumed after 5 tries; check it"
RESUME_COPIED_REASON = "resume started a copy twice; both copies were stopped"
LIMIT_STOP_KINDS = ("daily", "per-chain")  # the two launch limits a `limit_stop` marker can name
SPLIT_PUSHED = "split-pushed"  # the one `stop_kind` there is: a split launch called off because another session pushed the next part
RETRY_CALLERS = ("running", "waiting-ui-push", "split-gap", "user-resume", "split-stop")
MAX_ACTIVE_CEILING = 5
RESUME_KEYS = ("session_id", "ask_again", "recheck", "repair", "usage")  # the only fields a saved resume may add to a launch action
AFTER_MERGE = "after-merge"  # the last stage: runs after a plan's PR merged (in no PREREQ chain and not a START_STAGE)
KNOWN_STAGES = (FIRST_STAGE, *PREREQ, "pr-review-fixer", AFTER_MERGE)
INTENT_GRACE = 600  # a launch decided but never confirmed this long ago is a stuck chain, not a slow launch
LOST_KINDS = ("failed", "vanished", "stopped-reboot")
RESUME_BACKOFF = (300, 1800)  # seconds after the loss, for the first and the second resume
ODD_GRACE = 300  # labels of a session that make no sense count only after 5 minutes, all of them without a sign of life
ODD_SESSION = "session state not recognised"
STALE_SPLIT = "split-pr record is stale"
RECORD_GRACE = 300  # a finished session gets 5 minutes to leave its record
LIVE_SLACK = 300  # a record this much older than the launch still counts as from this launch (clock skew)
FUTURE_SLACK = 300  # a record written this far ahead of `now` means a clock jump: not trusted
USAGE_HOLD = 120  # a held launch waits this long after the reset
USAGE_SPREAD = 90  # the limited chains of one episode are resumed this far apart
USAGE_WEEK = 7 * 86400  # a chain's usage limits alone keep it trying this long from its own first stop
USAGE_PROBE_EARLY = 1800  # with no reset time known, a try every 30 min for the first USAGE_PROBE_EARLY_FOR
USAGE_PROBE_LATE = 3600  # ... then every hour until the week ends
USAGE_PROBE_EARLY_FOR = 6 * 3600
USAGE_QUICK_FIRST = 1800  # a resume that hits the limit again with no reply waits 30 min the first time
USAGE_QUICK_LATER = 3600  # ... and an hour every later time
USAGE_EXHAUSTED_REASON = "usage limit: nothing resumed after 7 days"  # the week end (the tick hands the chain over)
USAGE_OBSERVATIONS = ("usage-reset-passed", "usage-probe")  # the two resumes of a held session (the hold never refuses them)
USAGE_RELEASE_KEYS = ("usage_reset_at", "usage_rate_type", "usage_release_at", "held_state", "usage_refused",
                      "usage_released", "usage_deferred_at")  # gone once the release resumes (`from_usage` of the intent puts them back)
USAGE_WEEK_KEYS = ("usage_since", "usage_quick_hits", "usage_not_before")  # kept across a release; gone after a real reply
PARK_AFTER = 48 * 3600  # a question unanswered this long (no activity at all) parks the chain
PARK_AFTER_MIN = 3600  # config key `park_after_seconds` (rehearsals) may shorten the wait, never below this
STALL_AFTER = 90 * 60  # a busy session silent this long is reported (never stopped or resumed)
BACKGROUND_HUNG = 5400  # an idle session whose own background job shows no sign of life this long (90 min) is stopped for
LOGIN_SESSION = "session login expired"
HUNG_SESSION = "session waited on its own background job too long"
WAIT_GAP = 600  # more than this between two looks at a waiting question: the watcher was off or asleep, the clock restarts
CLOSE_AFTER = 300  # a session whose stage is over is closed after this long, and only when quiet for as long
GONE_TICKS_TO_CLOSE = 3  # a session must be absent from the list on this many consecutive ticks before it is marked closed
CLOSE_AFTER_WORKING = 900  # ... quiet this long when idle but still labelled `working` (the label can stay behind)
CLEANUP_DELAY_S = 300  # a merged PR's worktree is looked at for removal this long after the merge was seen; retries double it
CLEANUP_MAX_ATTEMPTS = 5  # real failures of one removal entry, after which it is `gave-up` (deferrals count none)
CLEANUP_STATES = ("pending", "done", "kept", "gave-up")
ISSUE_CLOSE_STATES = ("pending", "done", "skipped", "gave-up")
MEMORY_RECORD_EVERY = 300  # the tick appends one claude.slice memory record when the last is this old (seconds)
MEMORY_HIGH_BYTES = 9 * 1024 ** 3  # the `memory` report counts records at or over this (the slice's soft limit region)
PARK_RETRY = 300  # a park that was called off is not tried again for this long
BREAKER_FAILURES, BREAKER_WINDOW = 3, 3600  # three failed launches in an hour trip the circuit breaker
MAX_TEXT = 300
MAX_NOTICE = 560  # a notice's text: a whole UI reason plus the sentences around it
MAX_UI_REASON = 280
# Step 7's resume texts (prompt only; any extra flag would start a copy). In doubt the ask-again text is used.
RESUME_PROMPTS = {
    True: "Your question was not answered. Ask it again; do not assume an answer.",
    False: "You were interrupted. Continue the stage from where you stopped; do not repeat completed steps; "
           "do not assume any question was answered or any decision made.",
}


RECHECK_TAIL = ("Re-run the check that failed; if it passes, continue the stage from where you stopped, otherwise write "
                "the blocked record again. Do not assume any question was answered or any decision made.")


def resume_prompt(ask_again: object, recheck: object = None, repair: object = None) -> str:
    """The fixed text of a resume. A repair names one of the constant repair texts; a re-check (`recheck` set) never reads
    `ask_again`; the cause is substituted only from the constant set, so no record text ever reaches the prompt. An
    unknown `recheck` is the cause-less text."""
    if isinstance(repair, str) and repair in REPAIR_PROMPTS:
        return REPAIR_PROMPTS[repair]
    if isinstance(recheck, str) and recheck:
        if recheck in RETRY_CAUSES:
            return f"The chain is letting you check again: the blocker you reported ({recheck}) may be gone. {RECHECK_TAIL}"
        return f"The chain is letting you check again: the cause of the stop may be gone. {RECHECK_TAIL}"
    return RESUME_PROMPTS[ask_again is not False]

AUTHORIZATIONS = {
    "push_non_ui": True,
    "accept_split": True,
    "push_ci_fixes": True,
    "resolve_conflicts": True,
    "ui_push_refusal": True,
    "capacity_wait": True,
    "never": ["merge", "approve", "auto-merge", "delete original branch", "manual rollout items beyond safe after-merge checks", "secrets",
              "permission-bypass flags", "answering a waiting session"],
}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A literal copy of stage_result.SAFE_ARG, the one definition (the machine imports no local module; a test pins the equality).
SAFE_ARG = re.compile(r"^(?!.*(?:^|/)\.{1,2}(?:/|$))[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
PARENT_KEYS = ("master_id", "master_repo", "master", "step")
MASTER_ID = re.compile(r"^m-\d{1,12}-[0-9a-f]{8}$")
QUEUE_ID = re.compile(r"^q-\d+-[0-9a-f]{8}$")  # a start-queue entry; stamped as `queue_entry` on the chain or run it started
STEP_LABEL = re.compile(r"^(?:0|[1-9][0-9]*)[a-z]?$")  # a step of a master: `3`, `6b`
PR_URL = re.compile(r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/([0-9]+)$")
PR_POLL_EVERY = 300  # a PR is read this often (the tick runs every minute; the poll is rate-limited here)
NOT_READY_LIMIT = 3600  # DRAFT, UNKNOWN, UNSTABLE, an unrecorded head: this long, then the user is asked
READY_RENOTIFY = 6 * 3600  # the same head flapping ready / not ready / ready is announced once per this window
CHECKS_INFO_AFTER = 12 * 3600 # checks that never finish: one information notice (the chain keeps watching)
UNAVAILABLE_ALERT_AFTER = 3600  # GitHub unreadable this long: tell the user, then again every UNAVAILABLE_REPEAT
UNAVAILABLE_REPEAT = 6 * 3600
CAPACITY_ALERT_AFTER = 2 * 3600  # a launch that waited this long for room is told once (the plan's design)
CAPACITY_REPEAT = 6 * 3600
READY_MERGE_STATES = ("CLEAN", "HAS_HOOKS", "BLOCKED")  # the merge states in which Step 9 says `ready` may be true
UI_VALUES = ("yes", "no", "unsure")


def _public(text: object, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text if text is not None else "")).strip()[:limit]


NAME_RE = _NAME  # public names for the master modules
public_text = _public


def _short_reason(text: object) -> str:
    """A UI reason in full, or cut between words and marked when it is very long."""
    value = _public(text, 2000)
    return value if len(value) <= MAX_UI_REASON else value[:MAX_UI_REASON - 6].rsplit(" ", 1)[0] + " [...]"


def ui_facts(evidence: object) -> tuple[str, str, str]:
    """(judgment, reason, screenshots) as a notice states them. A missing, malformed or other judgment reads as
    `unsure`, which waits for the user exactly like `yes`."""
    data = evidence if isinstance(evidence, dict) else {}
    judged = data.get("ui_change") if data.get("ui_change") in UI_VALUES else "unsure"
    reason = _short_reason(data.get("ui_reason")) if data.get("ui_change") in UI_VALUES else ""
    return judged, reason or "no valid judgment was recorded", shots_text(data.get("screenshots")) or "not reported"


def shots_text(value: object) -> str:
    """A screenshots value as a notice states it: `reused (<where>)` with the whole location (up to 200 chars; an old
    `missing:reused ...` value reads the same way), anything else cut to 40 chars."""
    text = _public(value, 220)
    if text.startswith("reused:") and text[7:].strip():
        return f"reused ({text[7:].strip()[:200]})"
    if text.startswith(("missing:reused ", "missing:reused:")) and text[15:].strip():
        return f"reused ({text[15:].strip()[:200]})"
    return text[:40]


def has_shots(evidence: object) -> bool:
    """Did the push capture screenshots? Only the exact value `captured` counts (`not-ui` and `missing:...` do not)."""
    return isinstance(evidence, dict) and evidence.get("screenshots") == "captured"


def git_push_command(repo_dir: object, branch: object) -> str | None:
    """`/git-push <repo-dir>:<branch>` when both are plain names, else None (the notice then names `make chain-show`)."""
    if isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch):
        return f"/git-push {repo_dir}:{branch}"
    return None


def ci_steps_text(found: object) -> str:
    """What the ready notice says about the checks only GitHub could make (the plan's `[ci: ...]` items), or ''."""
    if not isinstance(found, dict):
        return ""
    said = {"passed": "Ran and passed on GitHub", "not-run": "DID NOT RUN on GitHub, look before you merge",
            "unknown": "Could not be confirmed on GitHub"}
    out = ""
    for state, text in said.items():
        names = [_public(name, 60) for name, value in found.items() if value == state]
        if names:
            out += f" {text}: {', '.join(names)}."
    return out


def ready_text(chain: dict) -> str:
    """The ready-to-merge notice text (the link travels in its own field): PR number, judgment, reason, screenshots,
    head. It says the PR waits for the user's merge; it never names a merge command."""
    judged, reason, shots = ui_facts(chain.get("pr_ui"))
    head = chain.get("ready_head")
    return (f"PR {chain.get('pr')} is waiting for your merge. UI judgment {judged}: {reason.rstrip('.')}. "
            f"Screenshots: {shots}. Head {head[:7] if isinstance(head, str) else '?'}."
            f"{ci_steps_text(chain.get('ready_ci_steps'))}")


MAIN_POLL_EVERY = 60  # seconds between reads of the push runs of the merge commit
MAIN_NO_RUN_S = 1800  # no push run this long after the merge: nothing runs on main, the watch ends with no message
MAIN_WATCH_S = 6 * 3600  # the watch ends here, whatever is still going on
MAIN_FAILED = ("failure", "timed_out", "startup_failure")  # `cancelled` and `skipped` are not failures
MAIN_SHA = re.compile(r"[0-9a-f]{40}")
MAIN_KINDS = ("no-sha", "green", "no-run", "pr", "no-pr", "unlaunchable", "rerun-failed", "expired")


def main_open(chain: dict) -> dict | None:
    """The chain's main-branch watch while it is open (`main_run` with a sha and no end yet), else None."""
    m = chain.get("main_run")
    return m if isinstance(m, dict) and isinstance(m.get("sha"), str) and not m.get("done") else None


def main_poll_due(chain: dict, now: int) -> bool:
    """Is a read of the push runs of the merge commit due? Only a chain in `main-watch` with an open watch asks, every
    MAIN_POLL_EVERY seconds (a fixer already owed asks again at every tick through its launch, not through a read)."""
    m = main_open(chain)
    if chain.get("state") != "main-watch" or m is None or m.get("fixer_end") or m.get("fixer_launched") \
            or m.get("owed") is not None:
        return False
    last = m.get("polled_at")
    return not is_int(last) or now < last or now - last >= MAIN_POLL_EVERY


def main_run_problems(state: object) -> list[str]:
    """Why a chain's optional `main_run` cannot be trusted."""
    if not isinstance(state, dict):
        return ["main_run is not an object"]
    problems = []
    sha = state.get("sha")
    if sha is not None and not (isinstance(sha, str) and MAIN_SHA.fullmatch(sha)):
        problems.append("main_run sha is not a 40-hex commit id or null")
    if not is_int(state.get("since")):
        problems.append("main_run since is not an integer")
    if not isinstance(state.get("reruns"), dict):
        problems.append("main_run reruns is not an object")
    if not isinstance(state.get("fixer_launched"), bool):
        problems.append("main_run fixer_launched is not a boolean")
    done = state.get("done")
    if done is not None and done not in MAIN_KINDS:
        problems.append("main_run done is not a known end")
    return problems


def pr_poll_due(chain: dict, now: int) -> bool:
    """Is a read of the chain's PR due? Only a chain waiting for a merge reads one, every PR_POLL_EVERY seconds; a
    clock that went back or an unreadable last-read time reads at once (the read is read-only and cheap)."""
    if chain.get("state") != "waiting-merge":
        return False
    last = chain.get("pr_polled_at")
    return not is_int(last) or now < last or now - last >= PR_POLL_EVERY


@dataclass
class Decision:
    chain: dict | None  # the chain to persist (None: the input was beyond saving)
    actions: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    observation: str = "none"  # the LAUNCH_TABLE observation behind a launch/resume (or a hold)
    row_state: str = ""  # the state the observation was made in
    held: str | None = None  # why a wanted launch/resume was not done (kill switch, mode, config...)
    message: str = ""  # human text for the CLI

    @property
    def launches(self) -> list[dict]:
        return [action for action in self.actions if action["type"] in ("launch", "resume")]

    @property
    def steps(self) -> list[dict]:
        """What the CLI performs for the decision, in order: a repair's `void-split` runs before its launch."""
        return [action for action in self.actions if action["type"] in ("launch", "resume", "void-split")]


def table_row(state: str, observation: str) -> tuple | None:
    for row in LAUNCH_TABLE:
        if state in row[0] and row[1] == observation:
            return row
    return None


def row_enabled(row: tuple) -> bool:
    return row[3] is None or row[3] in ENABLED_STEPS


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def usage_held(obs: dict, stage: object, now: int) -> bool:
    """Is a launch or resume of `stage` held by a usage limit now? `usage_hold_until` holds every stage; a model limit
    gives `usage_hold_stages` ({stage: until}) and holds only the stages on that model. Both come from the episode record."""
    until = obs.get("usage_hold_until")
    if is_int(until) and now < until:
        return True
    stages = obs.get("usage_hold_stages")
    value = stages.get(stage) if isinstance(stages, dict) and isinstance(stage, str) else None
    return is_int(value) and now < value


def record_owner(record: object) -> tuple[str, str | None]:
    """Who can clear a stopped stage's record: `("claude", <repair>)` only when `clears` is `claude` and `repair` is a
    known repair that the record's stage may name; anything missing, unknown or malformed is `("user", None)`."""
    if not isinstance(record, dict) or record.get("result") not in ("blocked", "needs-user"):
        return ("user", None)
    evidence = record.get("evidence")
    if not isinstance(evidence, dict) or evidence.get("clears") != "claude":
        return ("user", None)
    repair = evidence.get("repair")
    if not isinstance(repair, str) or repair not in REPAIRS or record.get("stage") not in REPAIR_STAGES[repair]:
        return ("user", None)
    return ("claude", repair)


def _marks(c: dict) -> dict:
    """The chain's once-per-commit fix marks (`<cause>:<head>` -> when the fixer was launched for it)."""
    marks = c.get("fix_marks")
    if not isinstance(marks, dict):
        marks = c["fix_marks"] = {}
    return marks


def launches_in_allowance(c: dict) -> int:
    """Launches counted against `max_launches_per_chain`: those after the floor a user `chain-resume` saved. Only a
    user resume writes the floor (`grant_allowance`); ticks, restarts and chained sessions never do."""
    floor = c.get("launch_floor") if is_int(c.get("launch_floor")) and c["launch_floor"] >= 0 else 0
    return max(len(c["launches"]) - floor, 0)


def launches_today(c: dict, in_24h: int, now: int) -> int:
    """The 24-hour launch count minus the count a user resume saw (`day_base`), for 24 hours after that resume."""
    base = c.get("day_base")
    if isinstance(base, dict) and is_int(base.get("at")) and is_int(base.get("n")) and 0 <= now - base["at"] < 86400:
        return max(in_24h - base["n"], 0)
    return in_24h


def grant_allowance(c: dict, obs: object, now: int) -> None:
    """A user `chain-resume` is the user saying go on: a fresh per-chain allowance and a fresh daily allowance for
    this chain. The kill switch, observe mode, max active chains, usage hold and capacity still apply to the launch."""
    c["launch_floor"] = len(c["launches"])
    count = obs.get("launches_24h") if isinstance(obs, dict) else None
    if is_int(count) and count >= 0:
        c["day_base"] = {"at": now, "n": count}


# ----------------------------------------------------------------------------- chain document

def new_chain(chain_id: str, repo: str, plan: str, from_stage: str, shadow: bool, now: int,
              parent: dict | None = None, review_only: bool = False, request: str | None = None) -> dict:
    """`parent`, `review_only` and `request` are optional fields: a chain without them is written exactly as before."""
    chain = {
        "schema": SCHEMA, "chain_id": chain_id, "repo": repo, "plan": plan, "state": "starting",
        "state_since": now, "created_at": now, "updated_at": now, "from_stage": from_stage, "link": from_stage,
        "link_since": now, "shadow": shadow, "was_shadow": False, "authorizations": copy.deepcopy(AUTHORIZATIONS),
        "reason": "", "used": {}, "launches": [], "resumes": {}, "sessions": [], "intent": None,
        "resume_to": None, "resumed_at": None, "waiting_link": None, "round": 0, "signature": None,
        "not_ready_since": None, "pr": None, "behind": {}, "would_launch": [], "wait_record_id": None,
        "wait_after": 0, "held_state": None, "failures": [], "last_hold": None, "watch": {},
    }
    if parent is not None:
        chain["parent"] = copy.deepcopy(parent)
    if review_only:
        chain["review_only"] = True
    if request is not None:
        chain["request"] = request
    return chain


def chain_problems(chain: object) -> list[str]:
    """Why a chain document cannot be trusted; empty when usable."""
    if not isinstance(chain, dict):
        return ["chain is not an object"]
    problems = []
    if chain.get("schema") != SCHEMA:
        problems.append("unknown schema")
    for key, kind in (("chain_id", str), ("repo", str), ("plan", str), ("state", str), ("link", str),
                      ("used", dict), ("launches", list), ("resumes", dict), ("sessions", list),
                      ("authorizations", dict), ("would_launch", list), ("behind", dict), ("shadow", bool),
                      ("was_shadow", bool)):
        if not isinstance(chain.get(key), kind):
            problems.append(f"{key} missing or of the wrong type")
    for key in ("created_at", "updated_at", "state_since", "link_since", "round", "wait_after"):
        if not is_int(chain.get(key)):
            problems.append(f"{key} missing or not an integer")
    for key in ("repo", "plan"):
        if isinstance(chain.get(key), str) and not _NAME.match(chain[key]):
            problems.append(f"{key} is not a plain name")
    if isinstance(chain.get("state"), str) and chain["state"] not in STATES:
        problems.append(f"unknown state {chain['state']!r}")
    if chain.get("intent") is not None and not isinstance(chain.get("intent"), dict):
        problems.append("intent is not an object")
    if isinstance(chain.get("sessions"), list) and not all(isinstance(item, dict) for item in chain["sessions"]):
        problems.append("sessions holds a non-object")
    if chain.get("split_pending") is not None and split_pending_of(chain) is None:
        problems.append("split_pending is malformed")
    if "split_hold" in chain:
        problems += split_hold_problems(chain["split_hold"])
    if "after_merge" in chain:
        problems += after_merge_problems(chain["after_merge"])
    elif chain.get("link") == AFTER_MERGE:
        problems.append("link is after-merge but the chain has no after_merge")
    if "main_run" in chain:
        problems += main_run_problems(chain["main_run"])
    elif chain.get("state") == "main-watch":
        problems.append("state is main-watch but the chain has no main_run")
    if "stop_kind" in chain:
        problems += stop_kind_problems(chain["stop_kind"])
    if "exit_wait" in chain:
        problems += exit_wait_problems(chain["exit_wait"])
    if "limit_stop" in chain:
        problems += limit_stop_problems(chain["limit_stop"])
    if "returned" in chain:
        problems += returned_problems(chain["returned"])
    if "stop_cause" in chain:
        problems += stop_cause_problems(chain["stop_cause"])
    if "cleanup" in chain:
        problems += cleanup_problems(chain["cleanup"])
    if "issue_close" in chain:
        problems += issue_close_problems(chain["issue_close"])
    if "queue_entry" in chain and not (isinstance(chain["queue_entry"], str) and QUEUE_ID.match(chain["queue_entry"])):
        problems.append("queue_entry is not a queue entry id")
    return problems + _retry_chain_problems(chain) + _repair_chain_problems(chain) + _parent_problems(chain)


def _repair_entry_problems(stage: object, entry: object) -> list[str]:
    """Why one `repairs[<stage>]` entry cannot be trusted; empty when well formed."""
    if not isinstance(stage, str) or stage not in KNOWN_STAGES or not isinstance(entry, dict) \
            or set(entry) - {"tried"} != {"count", "nudged", "last", "floor"}:
        return ["repairs is malformed"]
    last, floor = entry["last"], entry["floor"]
    tried = entry.get("tried", [])
    bad = not isinstance(tried, list) or any(name not in REPAIRS for name in tried)
    bad = bad or not is_int(entry["count"]) or not 0 <= entry["count"] <= MAX_REPAIRS or not isinstance(entry["nudged"], bool)
    bad = bad or not isinstance(last, dict) or set(last) != {"repair", "reason_sha", "head", "main_sha", "at"} \
        or last["repair"] not in REPAIRS or not isinstance(last["reason_sha"], str) or not isinstance(last["head"], str) \
        or not (last["main_sha"] is None or isinstance(last["main_sha"], str)) or not is_int(last["at"])
    bad = bad or not (floor is None or (isinstance(floor, dict) and set(floor) == {"stage", "record_id", "written_at"}
                                         and isinstance(floor["stage"], str) and isinstance(floor["record_id"], str)
                                         and is_int(floor["written_at"])))
    return ["repairs is malformed"] if bad else []


def _repair_chain_problems(chain: dict) -> list[str]:
    """Why the optional repair keys (`repairs`, `launched`, `held_repair`, `pending_repair`) cannot be trusted."""
    problems = []
    found = chain.get("repairs")
    if "repairs" in chain:
        if not isinstance(found, dict):
            problems.append("repairs is malformed")
        else:
            for stage, entry in found.items():
                problems += _repair_entry_problems(stage, entry)
    if "launched" in chain:
        launched = chain["launched"]
        if not isinstance(launched, dict) or not all(
                isinstance(stage, str) and stage in KNOWN_STAGES and isinstance(item, dict)
                and set(item) == {"record_id", "repo_dir", "branch"} and all(isinstance(v, str) for v in item.values())
                for stage, item in launched.items()):
            problems.append("launched is malformed")
    pending = chain.get("pending_repair")
    if "pending_repair" in chain and not (
            isinstance(pending, dict)
            and set(pending) == {"record_id", "written_at", "reason_sha", "head", "main_sha", "repo_dir", "branch", "since"}
            and isinstance(pending["record_id"], str) and is_int(pending["written_at"]) and is_int(pending["since"])
            and isinstance(pending["reason_sha"], str) and isinstance(pending["head"], str)
            and (pending["main_sha"] is None or isinstance(pending["main_sha"], str))
            and isinstance(pending["repo_dir"], str) and SAFE_ARG.match(pending["repo_dir"])
            and isinstance(pending["branch"], str) and SAFE_ARG.match(pending["branch"])):
        problems.append("pending_repair is malformed")
    held = chain.get("held_repair")
    if "held_repair" in chain and not (
            isinstance(held, dict)
            and set(held) == {"repair", "record_id", "written_at", "reason_sha", "head", "main_sha", "repo_dir", "branch",
                              "pr", "merged_prs"}
            and held["repair"] == "push-again"
            and isinstance(held["merged_prs"], list) and all(is_int(n) and n > 0 for n in held["merged_prs"])
            and isinstance(held["record_id"], str) and is_int(held["written_at"]) and is_int(held["pr"])
            and isinstance(held["reason_sha"], str) and isinstance(held["head"], str)
            and (held["main_sha"] is None or isinstance(held["main_sha"], str))
            and isinstance(held["repo_dir"], str) and SAFE_ARG.match(held["repo_dir"])
            and isinstance(held["branch"], str) and SAFE_ARG.match(held["branch"])):
        problems.append("held_repair is malformed")
    return problems


def exit_wait_problems(found: object) -> list[str]:
    """Why a chain's `exit_wait` (a resume this chain called off because the session it stopped was still exiting) cannot
    be trusted; empty when well formed. Allowed in any non-terminal state."""
    required = {"stage", "session_id", "attempts", "resume", "record_id", "on_launch"}
    if not isinstance(found, dict) or not required <= set(found) <= {*required, "repair"} \
            or ("repair" in found and not isinstance(found["repair"], dict)):
        return ["exit_wait is malformed"]
    problems = []
    if not isinstance(found["stage"], str) or found["stage"] not in KNOWN_STAGES:
        problems.append("exit_wait stage is not a known stage")
    if not isinstance(found["session_id"], str) or not found["session_id"]:
        problems.append("exit_wait session_id is not a string")
    if not is_int(found["attempts"]) or not 1 <= found["attempts"] <= EXIT_WAIT_ATTEMPTS:
        problems.append("exit_wait attempts is not within the limit")
    resume = found["resume"]
    if not isinstance(resume, dict) or resume.get("session_id") != found["session_id"] \
            or not set(resume) <= {*RESUME_KEYS, "by_user"}:
        problems.append("exit_wait resume is malformed")
    if not (found["record_id"] is None or isinstance(found["record_id"], str)):
        problems.append("exit_wait record_id is not a string")
    on_launch = found["on_launch"]
    if not isinstance(on_launch, dict) or not all(isinstance(k, str) and isinstance(v, (int, str)) for k, v in on_launch.items()):
        problems.append("exit_wait on_launch is malformed")
    return problems


def issue_close_problems(found: object) -> list[str]:
    """Why a chain's `issue_close` (the watcher's safety-net close of a finished stronghold topic's issues: `attempts`,
    `next_at`, `state`, optionally `reason`) cannot be trusted; empty when well formed."""
    if not isinstance(found, dict) or not {"attempts", "next_at", "state"} <= set(found) <= {"attempts", "next_at", "state", "reason"} \
            or not is_int(found["attempts"]) or not is_int(found["next_at"]) or found["state"] not in ISSUE_CLOSE_STATES \
            or not (found.get("reason") is None or isinstance(found["reason"], str)):
        return ["issue_close is malformed"]
    return []


def cleanup_problems(found: object) -> list[str]:
    """Why a chain's `cleanup` (the merged PRs' worktrees queued for removal by the watcher) cannot be trusted; empty when
    well formed. Each entry: `repo_dir`, `branch`, `pr`, `head` (the merged PR's head, or None for a manifest row),
    `queued_at`, `attempts`, `next_at`, `state` and optionally `reason`."""
    if not isinstance(found, list):
        return ["cleanup is not a list"]
    keys = {"repo_dir", "branch", "pr", "head", "queued_at", "attempts", "next_at", "state"}
    for item in found:
        if not isinstance(item, dict) or not keys <= set(item) <= keys | {"reason"} \
                or not all(isinstance(item[k], str) and item[k] for k in ("repo_dir", "branch")) \
                or not (item["head"] is None or isinstance(item["head"], str)) \
                or not all(is_int(item[k]) for k in ("pr", "queued_at", "attempts", "next_at")) \
                or item["state"] not in CLEANUP_STATES \
                or not (item.get("reason") is None or isinstance(item["reason"], str)):
            return ["cleanup is malformed"]
    return []


def stop_kind_problems(found: object) -> list[str]:
    """Why a chain's `stop_kind` (what kind of stop `state_since` started: only `split-pushed` exists) cannot be trusted;
    empty when well formed. Allowed in any state: it is honoured only while its `since` equals the chain's `state_since`."""
    if not isinstance(found, dict) or set(found) != {"kind", "since"} or found["kind"] != SPLIT_PUSHED \
            or not is_int(found["since"]):
        return ["stop_kind is malformed"]
    return []


def limit_stop_problems(found: object) -> list[str]:
    """Why a chain's `limit_stop` (the launch a daily or per-chain limit refused: `since` the stop's `state_since`, `stage`
    the stage wanted, `trigger` the prerequisite stage whose record asked for it, `record_id`, `kind`, `on_launch`)
    cannot be trusted; empty when well formed. Allowed in any state: honoured only while `since == state_since`."""
    keys = {"since", "stage", "trigger", "record_id", "kind", "on_launch"}
    if not isinstance(found, dict) or set(found) != keys or not is_int(found["since"]) \
            or found["stage"] not in KNOWN_STAGES or found["kind"] not in LIMIT_STOP_KINDS \
            or not (found["trigger"] is None or found["trigger"] in KNOWN_STAGES) \
            or not (found["record_id"] is None or isinstance(found["record_id"], str)) \
            or not (found["on_launch"] is None or (isinstance(found["on_launch"], dict)
                                                   and all(isinstance(v, (int, str)) for v in found["on_launch"].values()))):
        return ["limit_stop is malformed"]
    return []


def stop_cause_problems(found: object) -> list[str]:
    """Why a chain's `stop_cause` (the cause a git-push `needs-user` record named: `stage`, `record_id`, `cause`, and `since`,
    the `state_since` of the stop it describes) cannot be trusted; empty when well formed. Honoured only while
    `since == state_since`."""
    if not isinstance(found, dict) or set(found) != {"stage", "record_id", "cause", "since"} or found["stage"] != "git-push" \
            or not isinstance(found["record_id"], str) or found["cause"] not in STOP_CAUSES or not is_int(found["since"]):
        return ["stop_cause is malformed"]
    return []


def fresh_push_cause(chain: object) -> str | None:
    """The cause (`merge-conflict` or `chain-check`) when this is the `needs-user` stop of a git-push session that named one,
    so `chain-resume` starts a fresh git-push instead of refusing; None for every other stop (no cause, another cause, a
    stage other than git-push, a stale mark: it behaves as before)."""
    if not isinstance(chain, dict) or chain.get("state") != "needs-user" or chain.get("intent") is not None \
            or chain.get("after_merge") is not None or (chain.get("waiting_link") or chain.get("link")) != "git-push":
        return None
    found = chain.get("stop_cause")
    if stop_cause_problems(found) or found["since"] != chain.get("state_since"):
        return None
    return found["cause"]


RETURNED_KEYS = {"stage", "record_id", "state", "reason", "state_since", "at", "cause", "was_used", "recheck_before"}


def returned_problems(found: object) -> list[str]:
    """Why a chain's `returned` (the stop the user settled in the stage's own chat: the state, reason and time it had, the
    record that stopped it, its cause, and what the return changed in `used` and `recheck_stage`) cannot be trusted; empty
    when well formed. Allowed while the chain runs; it ends with the next record, the restore, or the chain's end."""
    if not isinstance(found, dict) or set(found) != RETURNED_KEYS or found["stage"] not in KNOWN_STAGES \
            or not isinstance(found["record_id"], str) or found["state"] not in ("needs-user", "blocked") \
            or not isinstance(found["reason"], str) or not is_int(found["state_since"]) or not is_int(found["at"]) \
            or not (found["cause"] is None or isinstance(found["cause"], str)) \
            or not isinstance(found["was_used"], bool) \
            or not (found["recheck_before"] is None or isinstance(found["recheck_before"], str)):
        return ["returned is malformed"]
    return []


def split_stop(c: dict) -> bool:
    """Is this chain stopped by a split's own result or by another session having pushed the next part? Recognised by the
    stored `stop_kind` while it still names this very stop (`since == state_since`, state needs-user or blocked), or by
    the stage's own reason on a split-pr link. The stop's sentence is never read."""
    if c.get("intent") is not None or c.get("state") not in ("needs-user", "blocked"):
        return False
    found = c.get("stop_kind")
    if isinstance(found, dict) and not stop_kind_problems(found) and found["since"] == c["state_since"]:
        return True
    return c.get("link") == "split-pr" and _stopped_by_result(c)


def retry_problems(retry: object) -> list[str]:
    """Why a chain's `retry` (the self-clearing block being re-checked) cannot be trusted; empty when well formed."""
    if not isinstance(retry, dict):
        return ["retry is not an object"]
    problems = []
    for key in ("stage", "session_id", "record_id"):
        if not isinstance(retry.get(key), str) or not retry[key]:
            problems.append(f"retry {key} is not a string")
    if retry.get("cause") not in RETRY_CAUSES:
        problems.append("retry cause is not a known cause")
    count = retry.get("count")
    if not is_int(count) or not 0 <= count <= LIMITS["max_retries_per_stage"]:
        problems.append("retry count is not within the limit")
    if not is_int(retry.get("next_at")):
        problems.append("retry next_at is not an integer")
    if "held_s" in retry and (not is_int(retry["held_s"]) or retry["held_s"] < 0):
        problems.append("retry held_s is not a whole number of seconds")
    return problems


def _retry_chain_problems(chain: dict) -> list[str]:
    """The optional `retry`, `recheck_stage` and `launch_recheck` keys, and a `recheck` carried by a saved resume. All are
    allowed in every non-terminal state: the resumed session may move the chain anywhere while the keys are set."""
    problems = []
    if "retry" in chain:
        problems += retry_problems(chain["retry"])
    elif chain.get("state") == "waiting-retry":
        problems.append("waiting-retry without a retry")
    if "recheck_stage" in chain and (not isinstance(chain["recheck_stage"], str) or not chain["recheck_stage"]):
        problems.append("recheck_stage is not a string")
    if "launch_recheck" in chain:
        found = chain["launch_recheck"]
        if not isinstance(found, dict) or set(found) != {"stage", "session_id", "recheck", "since"} \
                or not all(isinstance(found[k], str) and found[k] for k in ("stage", "session_id")) \
                or found["recheck"] not in (*RETRY_CAUSES, RECHECK_REPORTED) or not is_int(found["since"]):
            problems.append("launch_recheck is malformed")
    intent = chain.get("intent")
    resume = intent.get("resume") if isinstance(intent, dict) else None
    if isinstance(resume, dict) and "recheck" in resume and resume["recheck"] not in (*RETRY_CAUSES, RECHECK_REPORTED):
        problems.append("intent resume recheck is not a known value")
    return problems


def after_merge_problems(state: object) -> list[str]:
    """Why a chain's optional `after_merge` (the marker of the after-merge stage: `pr` the merged PR, `since` when the
    stage was first wanted, `boxes` the count then, optional `answered_at`) cannot be trusted; empty when well formed."""
    if not isinstance(state, dict):
        return ["after_merge is not an object"]
    problems = []
    if not is_int(state.get("pr")):
        problems.append("after_merge pr is not an integer")
    if not is_int(state.get("since")):
        problems.append("after_merge since is not an integer")
    if state.get("boxes") is not None and not is_int(state.get("boxes")):
        problems.append("after_merge boxes is not an integer or null")
    for key in ("answered_at", "logged_at"):
        if key in state and not is_int(state[key]):
            problems.append(f"after_merge {key} is not an integer")
    return problems


def holds_after_merge(chain: dict) -> bool:
    """Does this chain still owe the after-merge stage (so a master must not move on)? True for an ACTIVE chain whose
    link is the stage, whose intent is a launch of it, or that saved `after_merge` (saved when the stage is first
    requested, so a launch queued, held, rolled back or stopped on an unreadable plan is held too)."""
    if chain.get("state") not in ACTIVE:
        return False
    intent = chain.get("intent")
    return chain.get("link") == AFTER_MERGE or isinstance(chain.get("after_merge"), dict) \
        or (isinstance(intent, dict) and intent.get("stage") == AFTER_MERGE)


def split_pending_of(c: dict) -> dict | None:
    """The chain's `split_pending` (a merged part whose next part waits for the earlier split session to go idle) when it
    is well formed, else None. Optional: absent in every chain saved before it existed."""
    pending = c.get("split_pending")
    if isinstance(pending, dict) and set(pending) == {"key", "pr", "since"} and isinstance(pending["key"], str) \
            and pending["key"].startswith("merge:") and len(pending["key"]) > len("merge:") \
            and is_int(pending["pr"]) and pending["pr"] > 0 and is_int(pending["since"]):
        return pending
    return None


SPLIT_HOLD_WHY = 200  # this key's own cut (every `split_gate` text fits, so the action to take is never cut)
CAPACITY_RELEASE_WHY = "room is free; checking the PR again before starting"


def split_hold_problems(hold: object) -> list[str]:
    """Why a chain's `split_hold` (why the next part of a merged split PR waits) cannot be trusted; empty when well formed."""
    if not isinstance(hold, dict) or set(hold) != {"why", "pr", "since", "needs_user"}:
        return ["split_hold is malformed"]
    if not isinstance(hold["why"], str) or not hold["why"] or len(hold["why"]) > SPLIT_HOLD_WHY \
            or not is_int(hold["pr"]) or hold["pr"] <= 0 or not is_int(hold["since"]) \
            or not isinstance(hold["needs_user"], bool):
        return ["split_hold is malformed"]
    return []


def split_hold_of(c: dict) -> dict | None:
    """The chain's `split_hold` when it is well formed and the chain is in a state that shows it, else None."""
    hold = c.get("split_hold")
    if c.get("state") in ("waiting-merge", "running") and not split_hold_problems(hold):
        return hold
    return None


def parent_problems(parent: object, review_only: bool) -> list[str]:
    """Why a chain's `parent` (the master run and step it belongs to) cannot be trusted; empty when well formed. A
    review-only chain's parent has a null `step`; every other chain's names its step."""
    if not isinstance(parent, dict) or set(parent) != set(PARENT_KEYS):
        return ["parent is not an object with master_id, master_repo, master and step"]
    problems = []
    if not isinstance(parent["master_id"], str) or not MASTER_ID.match(parent["master_id"]):
        problems.append("parent master_id is not a master run id")
    for key in ("master_repo", "master"):
        if not isinstance(parent[key], str) or not _NAME.match(parent[key]):
            problems.append(f"parent {key} is not a plain name")
    step = parent["step"]
    if review_only:
        if step is not None:
            problems.append("a review-only chain's parent has a step")
    elif not isinstance(step, str) or not STEP_LABEL.match(step):
        problems.append("parent step is not a step label")
    return problems


REQUEST_PATH = re.compile(r"^/[A-Za-z0-9._/-]+\.md$")


def request_problems(chain: dict) -> list[str]:
    """Why a chain's `request` (the absolute path of the request file a `plan` start was made from) cannot be trusted;
    empty when well formed. Only the shape is checked here: `<bucket>/open/<topic>/research/request.md`, the bucket
    being the chain's own repo. The file itself is read by the step check."""
    request = chain.get("request")
    if not isinstance(request, str) or not REQUEST_PATH.match(request):
        return ["request is not a plain absolute .md path"]
    parts = request.split("/")
    if any(part in ("", ".", "..") for part in parts[1:]) or len(parts) < 6:
        return ["request is not a plain absolute .md path"]
    if parts[-1] != "request.md" or parts[-2] != "research" or parts[-4] != "open" or not SAFE_ARG.match(parts[-3]):
        return ["request does not end in open/<topic>/research/request.md"]
    if parts[-5] != chain.get("repo"):
        return ["request is not in the chain's own plans bucket"]
    return []


def _parent_problems(chain: dict) -> list[str]:
    """The optional `parent`, `review_only` and `request` fields. A chain saved before they existed has none and is
    fine; one that starts at plan-creator needs exactly one of `parent` and `request`, and a review-only chain a parent."""
    problems = []
    review_only = chain.get("review_only")
    if "review_only" in chain and not isinstance(review_only, bool):
        problems.append("review_only is not a boolean")
    first = chain.get("from_stage") == FIRST_STAGE
    has_request = "request" in chain
    if has_request:
        if not first:
            problems.append("only a chain from plan-creator has a request")
        problems += request_problems(chain)
    if chain.get("parent") is None:
        if first and not has_request:
            problems.append("a chain from plan-creator needs a parent or a request")
        if review_only is True:
            problems.append("a review-only chain needs a parent")
        return problems
    if has_request and first:
        problems.append("a chain from plan-creator has a parent or a request, not both")
    if review_only is True and chain.get("from_stage") != "plan-reviewer":
        problems.append("a review-only chain starts at plan-reviewer")
    return problems + parent_problems(chain["parent"], review_only is True)


# ----------------------------------------------------------------------------- the machine

class _Ctx:
    def __init__(self, chain: dict, obs: object, now: int, config: object) -> None:
        self.c = copy.deepcopy(chain)
        self.obs: dict = obs if isinstance(obs, dict) else {}
        self.now = now
        self.config: dict = config if isinstance(config, dict) else {}
        self.d = Decision(chain=self.c, row_state=chain["state"])
        last_tick = self.obs.get("last_tick_at")
        self.clock_back = now < chain["updated_at"] or (is_int(last_tick) and now < last_tick)
        self.trigger_since: int | None = None  # a shadow chain's next link starts at the trigger record's time
        self.from_waiting_link: str | None = None  # `chain-resume` clears `waiting_link`; `abort_intent` puts it back

    # --- helpers
    def elapsed(self, since: int | None) -> int:
        """Seconds since `since`; 0 when the clock went backwards, so a jump back never fires a timer."""
        if not is_int(since) or self.clock_back:
            return 0
        return max(0, self.now - since)

    def park_after(self) -> int:
        value = self.config.get("park_after_seconds")
        return value if is_int(value) and PARK_AFTER_MIN <= value <= PARK_AFTER else PARK_AFTER

    def limit(self, name: str) -> int:
        if name == "max_active":
            value = self.config.get("max_active")
            return value if is_int(value) and 1 <= value <= MAX_ACTIVE_CEILING else LIMITS["max_active"]
        return LIMITS[name]

    def event(self, name: str, /, **inputs: object) -> None:
        self.d.events.append({"ts": self.now, "chain": self.c["chain_id"], "event": name, "state": self.c["state"],
                              "link": self.c.get("link"), **inputs})

    def alert(self, kind: str, text: str, *, command: str | None = None, link: str | None = None, shots: bool = False,
              episode: str | None = None, main: bool = False) -> None:
        public = re.sub(r"\s+", " ", text).strip()[:MAX_NOTICE]
        action = {"type": "alert", "kind": kind, "plan": f"{self.c['repo']}/{self.c['plan']}",
                  "stage": self.c.get("link") or "?", "text": public}
        if main:
            action["main"] = True  # an end message of the main-branch watch: its link may be the fixer's PR
            action["immediate"] = True  # and a later information notice of the chain never replaces it unread
        if shots:
            action["shots"] = True  # the notice names the plan's screenshots folder (resolved when it is sent)
        for key, value in (("command", command), ("link", link), ("episode", episode)):
            if value is not None:
                action[key] = value
        self.d.actions.append(action)

    def set_state(self, state: str, reason: str = "", public: str | None = None, command: str | None = None,
                  shots: bool = False) -> None:
        previous = self.c["state"]
        if state in ("needs-user", "blocked") and _main_fixer_stop(self, previous, reason):
            return  # the main-branch fixer's stop ends the watch (one message, no stop for the user)
        if (state == "needs-user" and previous == "waiting-merge") or (
                state in ("needs-user", "blocked") and previous not in ("needs-user", "blocked")
                and self.c.get("link") == "pr-review-fixer" and is_int(self.c.get("pr"))):
            # a PR watch that stopped, or a fixer round that stopped: chain-resume goes back to watching the PR
            self.c["resume_to"] = "waiting-merge"
        if state in ("needs-user", "blocked", "waiting-ui-push", "waiting-user", "parked") \
                and previous not in ("needs-user", "blocked"):
            self.alert("needs-you", public if public is not None else (reason or state), command=command, shots=shots)
        elif state == "finished" and self.c.get("review_only") is not True \
                and not (isinstance(self.c.get("main_run"), dict) and self.c["main_run"].get("told") is True):
            # a master review adds no routine message; nor does a chain whose main-watch end message was already sent
            self.alert("info", public if public is not None else "chain finished")
        self.c["state"], self.c["state_since"], self.c["reason"] = state, self.now, reason[:MAX_TEXT]
        self.c["last_hold"] = None
        if state not in ("waiting-merge", "running"):
            self.c.pop("split_hold", None)  # the next part no longer waits behind a merged part
        if state in TERMINAL:
            for key in RETRY_KEYS:
                self.c.pop(key, None)
        if state == "finished" and self.c.get("repo") == "stronghold" and self.c.get("shadow") is not True \
                and "issue_close" not in self.c:
            # the watcher runs the safe, repeatable `plan-lifecycle.sh close-issues` for the topic once it is in completed/
            self.c["issue_close"] = {"attempts": 0, "next_at": self.now, "state": "pending"}
        self.event("transition", to=state, reason=reason[:MAX_TEXT], frm=previous)

    def needs_user(self, reason: str, public: str | None = None, command: str | None = None) -> None:
        self.set_state("needs-user", reason, public if public is not None else reason, command=command)

    def step_stopped(self, check: object) -> None:
        """A plan-creator launch that must not happen: the step's own check said no (or could not say yes). The chain goes
        to the user with the notice that fits the cause; plan-reviewer is never reached from here."""
        reason, public = step_notice(self.c, check)
        if isinstance(self.c.get("intent"), dict) and self.c["intent"].get("phase") == "queued":
            self.c["intent"] = None  # the queued launch is called off, not left behind a stopped chain
        self.event("step-refused", cause=step_cause(check))
        self.needs_user(reason, public)

    def hold(self, why: str, observation: str, **inputs: object) -> None:
        """A wanted launch/resume that must not happen now; the chain stays as it is (logged once per cause)."""
        self.d.held = why
        self.d.observation = observation
        marker = f"{observation}:{why}"
        if self.c.get("last_hold") != marker:
            self.c["last_hold"] = marker
            self.event("held", why=why, observation=observation, **inputs)

    # --- launch gate: every launch and resume goes through here
    def request(self, observation: str, kind: str, stage: str, record_id: str | None, *, trigger: str | None = None,
                resume: dict | None = None, on_launch: dict | None = None, reuse: bool = False,
                queued: bool = False, repair: dict | None = None) -> None:
        c = self.c
        row = table_row(self.d.row_state, observation)
        if row is None:  # a coding error must not launch
            self.needs_user(f"internal: no launch row for {self.d.row_state}/{observation}")
            return
        if not row_enabled(row):
            self.d.observation = observation
            self.needs_user(f"{stage} chaining is not enabled yet (step {row[3]})", f"{stage} needs you: not automated yet")
            return
        if c["shadow"]:
            self.shadow_launch(observation, kind, stage, record_id)
            return
        key = f"{record_id}:{kind}:{stage}"
        probing = bool((on_launch or {}).get("probe"))  # a probe of an unknown reset: the one resume the hold lets through
        usage_resume = bool((resume or {}).get("usage"))  # a resume after a usage limit
        uncapped = probing or usage_resume  # neither counts toward the launch caps
        if self.obs.get("mode") != "live":
            if key not in c["would_launch"]:
                c["would_launch"].append(key)
                self.event("would-launch", stage=stage, kind=kind, record=record_id, mode="observe")
            self.d.held, self.d.observation = "mode is observe", observation
            return
        if self.obs.get("off") is not False:
            self.hold("kill switch is on or unreadable", observation, would=stage, record=record_id)
        elif self.config.get("valid") is not True:
            self.hold("config is corrupt", observation, would=stage, record=record_id)
        elif not probing and usage_held(self.obs, stage, self.now):
            self.hold("a usage limit is in force", observation, would=stage, record=record_id)
        elif c.get("intent") is not None and not queued:
            self.hold("an earlier launch is still unconfirmed", observation, would=stage, record=record_id)
        elif record_id is not None and record_id in c["used"] and not reuse and not queued:
            self.needs_user("record was already used by this chain")
        elif not uncapped and launches_in_allowance(c) >= self.limit("max_launches_per_chain"):
            self._limit_stop("per-chain", kind, stage, record_id, trigger, on_launch)
            self.needs_user(
                f"the chain stopped itself after starting {self.limit('max_launches_per_chain')} sessions since it "
                f"began or was last resumed; run {resume_command(c)} to let it go on")
        elif not uncapped and (not is_int(self.obs.get("launches_24h")) or self.obs["launches_24h"] < 0):
            self.hold("daily launch count unknown", observation, would=stage)
        elif not uncapped and launches_today(c, self.obs["launches_24h"], self.now) >= self.limit("max_launches_per_day"):
            self._limit_stop("daily", kind, stage, record_id, trigger, on_launch)
            self.needs_user(
                f"the chain stopped itself because {self.limit('max_launches_per_day')} sessions were started in "
                f"the last 24 hours; run {resume_command(c)} to let it go on")
        elif stage == FIRST_STAGE and kind == "launch" and not step_startable(self.obs.get("step_ok")):
            self.step_stopped(self.obs.get("step_ok"))  # the master's step is no longer ours to plan: nothing starts
        elif observation not in USAGE_OBSERVATIONS and is_int(self.obs.get("usage_releases_waiting")) \
                and self.obs["usage_releases_waiting"] > 0 and is_int(self.obs.get("other_active")) \
                and self.obs["other_active"] < self.limit("max_active") \
                and self.obs["other_active"] + self.obs["usage_releases_waiting"] >= self.limit("max_active"):
            # a limited chain whose release is due is owed the next free place: nothing else takes it first
            self.hold("a released chain is owed the free place first", observation, would=stage, record=record_id)
        elif self.obs.get("capacity") is not True or not is_int(self.obs.get("other_active")) \
                or self.obs["other_active"] < 0 or self.obs["other_active"] >= self.limit("max_active"):
            if queued or observation in USAGE_OBSERVATIONS or observation == "main-run-failed" or usage_resume:
                # a release the gate defers stays owed, asked for again each tick: never queued, so never `waiting-capacity`
                if observation == "usage-probe" or (observation == "exit-wait" and c["state"] == "usage-limited"
                                                    and not is_int(c.get("usage_reset_at"))):
                    c["usage_deferred_at"] = self.now  # a probe with no room passes the turn on; the probe clock stays
                self.hold("no capacity yet", observation)
            else:
                c["intent"] = {"phase": "queued", "kind": kind, "stage": stage, "record_id": record_id,
                               "trigger": trigger, "resume": resume, "on_launch": on_launch, "reuse": reuse,
                               "queued_at": self.now, "from_observation": observation}
                if repair is not None:
                    c["intent"]["repair"] = repair
                    if c.get("not_ready_key") == REPAIR_HELD_KEY:
                        c["not_ready_key"] = c["not_ready_since"] = None  # a capacity wait is not a held repair
                self.set_state("waiting-capacity", self.wait_reason())
                self.d.observation = observation
        else:
            self.commit_launch(observation, kind, stage, record_id, resume, on_launch, repair)

    def _limit_stop(self, limit_kind: str, kind: str, stage: str, record_id: str | None, trigger: str | None,
                    on_launch: dict | None) -> None:
        """A launch stopped by a daily or per-chain limit (the caller's `needs_user` follows): remember the launch the
        record asked for, so `chain-resume` goes to that stage and not back to the finished one. A queued launch is called
        off with it (the resume would otherwise be refused as an unconfirmed earlier launch). A resume of a session is not
        a stage launch and is left as it was."""
        c = self.c
        intent = c.get("intent")
        if isinstance(intent, dict) and intent.get("phase") == "queued":
            c["intent"] = None  # never a launching or launched one
        if kind != "launch":
            return
        c["limit_stop"] = {"since": self.now, "stage": stage, "trigger": trigger, "record_id": record_id,
                           "kind": limit_kind, "on_launch": copy.deepcopy(on_launch) if on_launch else None}

    def wait_reason(self) -> str:
        """Why a launch is queued: all chain slots taken, else the host (memory, the session limit, unmeasured)."""
        other, slots = self.obs.get("other_active"), self.limit("max_active")
        if is_int(other) and other >= slots:
            return f"all {slots} chain slots are in use"
        return "not enough memory or too many sessions"

    def commit_launch(self, observation: str, kind: str, stage: str, record_id: str | None, resume: dict | None,
                      on_launch: dict | None, repair: dict | None = None) -> None:
        c = self.c
        name = f"chain-{c['plan']}-{stage}"
        queued = c.get("intent") if isinstance(c.get("intent"), dict) and c["intent"].get("phase") == "queued" else None
        # from_* and on_launch let `abort_intent` put the chain back exactly as it was when a launch is called off
        # before `claude` ran (kill switch, mode change, sessions unlistable).
        c["intent"] = {"phase": "launching", "kind": kind, "stage": stage, "record_id": record_id, "name": name,
                       "resume": resume, "observation": observation, "decided_at": self.now,
                       "newly_used": record_id is not None and record_id not in c["used"],
                       "from_state": self.d.row_state, "from_state_since": c["state_since"], "from_link": c["link"],
                       "from_link_since": c["link_since"], "on_launch": on_launch or {}, "queued_intent": queued}
        if repair is not None:
            c["intent"]["repair"] = copy.deepcopy(repair)  # a called-off resume keeps it (`exit_wait`); `abort_intent` gives the charge back
        if observation == "record-ready-after-stop" \
                or (observation == "user-resume" and kind == "resume" and self.d.row_state in ("needs-user", "blocked")):
            # what lets the stop go on by itself, see `_stopped_by_result`; for a gone-session `chain-resume` it is also
            # what `abort_intent` puts back, so a retry still finds the stopped conversation (`waiting_session`)
            c["intent"]["from_reason"] = c["reason"]
        if observation == "user-resume" and kind == "resume" and isinstance(resume, dict) and resume.get("recheck") \
                and self.d.row_state in ("needs-user", "blocked") \
                and isinstance(c.get("retry"), dict) and c["retry"].get("stage") == stage:
            # a stopped stage continued by the user: its retry count starts again once the resume is confirmed, never at the
            # request. `recheck_stage` stays (set below): the used blocked record must stay history while the session answers.
            c["intent"]["pop_keys"] = ["retry"]
        if observation == "user-resume":
            # the user said go on: the repairs the stage used and a held repair end once the launch is confirmed
            if isinstance(c.get("repairs"), dict) and stage in c["repairs"]:
                c["intent"]["drop_repairs"] = stage
            if "held_repair" in c:
                c["intent"]["drop_held_repair"] = True
        if isinstance(self.from_waiting_link, str):
            c["intent"]["from_waiting_link"] = self.from_waiting_link
        held_split = c.pop("split_hold", None)  # a launch goes ahead: nothing holds the next part
        if not split_hold_problems(held_split):
            c["intent"]["from_split_hold"] = held_split  # `abort_intent` gives it back (same `since`) when the launch is called off
        stopped = c.pop("limit_stop", None)  # a launch happens: the stop is over, a marker never outlives it
        if isinstance(stopped, dict) and stopped.get("stage") == stage:
            c["intent"]["from_limit_stop"] = stopped  # what `abort_intent` and `fail_launch` put back
        self._retry_keys_for_launch(kind, stage, queued.get("from_observation") if queued else observation)
        releasing = c["state"] == "usage-limited" and observation in (*USAGE_OBSERVATIONS, "exit-wait")
        if releasing:
            # the release resumes the same conversation: put-back copy of the usage keys first (`abort_intent`), then they go
            c["intent"]["from_usage"] = {k: copy.deepcopy(c[k]) for k in USAGE_RELEASE_KEYS if k in c}
            for key in USAGE_RELEASE_KEYS:
                c.pop(key, None)
            c.pop("usage_cause", None)
            if split_pending_of(c) is not None:
                c["not_ready_since"] = self.now  # the split wait clock restarts at the release; the wait itself stays
        if "split_pending" in c and not releasing:  # any launch: a wait for the earlier session cannot outlive the session it waited for
            # the next part is being started: the wait for the earlier session is over. `abort_intent` gives it back
            # (same key, pr and since) when the launch is called off before `claude` ran.
            if isinstance(c["split_pending"], dict):
                c["intent"]["from_split_pending"] = copy.deepcopy(c["split_pending"])
            del c["split_pending"]
        c["link"], c["link_since"] = stage, self.now
        if record_id is not None:
            c["used"][record_id] = self.now
        for counter, amount in (on_launch or {}).items():
            if counter == "round":
                c["round"] += amount
            elif counter == "resume":
                c["resumes"][stage] = c["resumes"].get(stage, 0) + amount
            elif counter == "behind":
                c["behind"][amount] = c["behind"].get(amount, 0) + 1
            elif counter == "mark" and isinstance(amount, str):
                _marks(c)[amount] = self.now  # this fix is tried once per commit: the same cause at the same head stops
            elif counter == "clear_usage":
                c.pop("usage_released", None)  # the one resume owed after a usage limit is being made
            elif counter == "probe":
                # the try is on the chain until it is answered, limited again or silent (`_probe_check`); the episode counts it
                held = (c["intent"].get("from_usage") or {})
                c["usage_probe"] = {"at": self.now, "stage": stage, "rate_type": held.get("usage_rate_type"), "held_state": held.get("held_state"),
                                    "hit_at": c.get("usage_hit_at")}
                c["intent"]["probe"] = True
            elif counter == "retry" and is_int(amount) and isinstance(c.get("retry"), dict):
                c["retry"]["count"] += amount  # the one charge of a re-check, made here and never at the re-block
            elif counter == "repair" and is_int(amount) and isinstance(repair, dict):
                self._charge_repair(repair, amount)
            elif counter == "main_run" and is_int(amount) and isinstance(c.get("main_run"), dict):
                c["main_run"].update(fixer_launched=True, run=amount, owed=None)  # one fixer per commit, never owed again
        if isinstance(resume, dict) and (resume.get("recheck") or resume.get("repair")):
            c["recheck_stage"] = stage  # until a ready or continuing record of this stage is taken, its blocked record stays history
        action = {"type": "resume" if kind == "resume" else "launch", "stage": stage, "name": name,
                  "record_id": record_id, "chain": c["chain_id"], "observation": observation}
        if resume:
            action.update({k: v for k, v in resume.items() if k in RESUME_KEYS})
        if is_int((on_launch or {}).get("main_run")):
            action["main_run"] = on_launch["main_run"]  # the launch prompt names the failed run, not the chain's PR
        pending = c.get("pending_repair")
        if isinstance(repair, dict) and repair.get("repair") == "push-again" and kind == "launch" and isinstance(pending, dict):
            # push-again: the original PR and split are voided first (the CLI runs the actions in this order), then git-push
            # starts from the saved folder and branch
            self.d.actions.append({"type": "void-split", "chain": c["chain_id"], "stage": "split-pr",
                                   "record_id": pending["record_id"], "repo_dir": pending["repo_dir"],
                                   "branch": pending["branch"]})
            action.update(repo_dir=pending["repo_dir"], branch=pending["branch"], repair="push-again")
        elif isinstance(repair, dict) and isinstance(repair.get("inputs"), dict) and kind == "launch":
            action.update(repair["inputs"])  # rerun-stage: the folder and branch the chain accepted the stage with
            action["repair"] = "rerun-stage"
        if isinstance(repair, dict) and repair.get("stop") and kind == "launch":
            # the CLI stops these (idle guard first) before anything else of the repair runs: on the `void-split` action when
            # there is one (it runs first), else on the launch
            if action.get("repair") == "push-again":
                self.d.actions[-1]["stop_sessions"] = list(repair["stop"])
            action["stop_sessions"] = list(repair["stop"])  # the launch repeats it: a stop already made is a no-op
        self.d.actions.append(action)
        self.d.observation = observation
        self.set_state("running", f"launching {stage}")
        self.event("launch-decided", stage=stage, kind=kind, record=record_id, name=name)

    def _charge_repair(self, repair: dict, amount: int) -> None:
        """The one charge of a repair, made when its launch is committed (never at the request): the count, the `nudged`
        mark, what was repaired (`last`) and, for a fresh launch, the floor older records of the launched stage stay
        under. The previous entry is kept in the intent so a called-off launch gives it back exactly."""
        c, stage = self.c, repair["stage"]
        repairs = c.setdefault("repairs", {})
        c["intent"]["from_repair"] = {"stage": stage, "entry": copy.deepcopy(repairs.get(stage))}
        entry = repairs.get(stage) or {"count": 0, "nudged": False, "last": None, "floor": None}
        entry["count"] += amount
        entry["nudged"] = entry["nudged"] or repair["repair"] == "finish-own-work"
        entry["tried"] = [*_tried(entry), repair["repair"]]
        entry["last"] = {"repair": repair["repair"], "reason_sha": repair["reason_sha"], "head": repair["head"],
                         "main_sha": repair["main_sha"], "at": self.now}
        if repair.get("floor") is not None:
            entry["floor"] = copy.deepcopy(repair["floor"])
        repairs[stage] = entry
        self.event("repair-charged", stage=stage, repair=repair["repair"], count=entry["count"])

    def _retry_keys_for_launch(self, kind: str, stage: str, observation: str) -> None:
        """A fresh launch of the stage the retry keys name starts over: they go, so a stale count never carries on. For the
        user's `chain-resume` the pop waits for `confirm_launch` (the intent says which keys), so a refused launch keeps them."""
        c = self.c
        if kind != "launch":
            return
        stale = [key for key in ("retry", "recheck_stage")
                 if (isinstance(c.get(key), dict) and c[key].get("stage") == stage) or c.get(key) == stage]
        if not stale:
            return
        if observation == "user-resume":
            c["intent"]["pop_keys"] = stale
        else:
            for key in stale:
                c.pop(key, None)

    def shadow_launch(self, observation: str, kind: str, stage: str, record_id: str | None) -> None:
        c = self.c
        if self.obs.get("mode") == "live":
            self.needs_user(f"shadow chain; run {resume_command(self.c)} to continue it live")
            return
        key = f"{record_id}:{kind}:{stage}"
        self.d.observation = observation
        if key not in c["would_launch"]:
            c["would_launch"].append(key)
            self.event("would-launch", stage=stage, kind=kind, record=record_id)
        if stage == "pr-review-fixer":
            return  # a shadow chain keeps watching the PR; it is never moved onto a fixer it does not run
        c["link"] = stage
        c["link_since"] = self.trigger_since if is_int(self.trigger_since) else self.now
        c.pop("split_pending", None)  # a shadow chain never launches: the wait would repeat this every tick
        if record_id is not None:
            c["used"][record_id] = self.now
        self.set_state("running", f"would launch {stage}")


STEP_CAUSES = ("plan-exists", "master", "step", "request")


def step_startable(check: object) -> bool:
    """Is this the step check's clear yes? An absent, malformed or negative answer is a no (fail closed)."""
    return isinstance(check, dict) and check.get("ok") is True


def step_cause(check: object) -> str:
    cause = check.get("kind") if isinstance(check, dict) else None
    return cause if cause in STEP_CAUSES else "unchecked"


def step_notice(chain: dict, check: object) -> tuple[str, str]:
    """(reason, notice text) for a plan-creator launch the step check refused. The text names the cause and the exact
    command; `chain-resume` is never offered on this chain (the plan-reviewer start belongs to a new chain)."""
    plan = f"{chain['repo']}/{chain['plan']}"
    cancel = f"make chain-cancel PLAN={plan}"
    detail = _public(check.get("reason"), 160) if isinstance(check, dict) else ""
    cause = step_cause(check)
    if chain.get("request") is not None or cause == "request":
        if cause == "plan-exists":
            return "plan already exists", (f"plan already exists: nothing was started; cancel this chain ({cancel}), "
                                           f"then `make chain-start PLAN={plan}` starts the existing plan at plan-reviewer")
        if cause == "request":
            return (f"the request file cannot be used: {detail}",
                    f"the request file cannot be used ({detail or 'no detail'}): nothing was started; cancel this chain "
                    f"with `{cancel}`")
    if cause == "plan-exists":
        text = (f"plan already exists: cancel this chain ({cancel}), then `make chain-start PLAN={plan}` "
                "(it starts at plan-reviewer); the master run's `chain-resume` allows that one extra chain for the step")
        return "plan already exists", text
    if cause == "master":
        return (f"master not open or unparseable: {detail}",
                f"master not open or unparseable ({detail or 'no detail'}): nothing was started; cancel this chain with "
                f"`{cancel}`")
    if cause == "step":
        return (f"step no longer ready ({detail})",
                f"step no longer ready ({detail or 'no detail'}): nothing was started; cancel this chain with `{cancel}`")
    return ("the step could not be checked",
            f"the step could not be checked ({detail or 'no answer'}): nothing was started; `{resume_command(chain)}` "
            f"checks again, or cancel this chain with `{cancel}`")


def _verdict(x: _Ctx, stage: str, *, any_session: bool = False, since: int | None = None) -> tuple[str, dict | None, str]:
    """(kind, record, why) for the record of `stage`: current | notcont | missing | bad.

    A record older than the link is ignored as missing. A live chain accepts only a record written by a session it
    launched or resumed; the caller opts out for the user's own /git-push and for a former shadow chain."""
    c = x.c
    if since is None and stage in ("pr-review-fixer", "split-pr", AFTER_MERGE) and not c["shadow"]:
        since = c["link_since"]  # launched only by this machine (or continued by the user's own session after the link began): no slack, so an earlier round's or part's record is history
    records = x.obs.get("records")
    verdict = records.get(stage) if isinstance(records, dict) else None
    if not isinstance(verdict, dict):
        return "bad", None, f"no readable {stage} record verdict"
    status, record, exit_code = verdict.get("status"), verdict.get("record"), verdict.get("exit")
    if status == "missing":
        return "missing", None, ""
    if status in ("malformed", "stale"):
        old = written_at(verdict)  # a record from before this link began is history, whatever its verdict
        if old is not None and old < (since if since is not None else (c["link_since"] if c["shadow"] else c["link_since"] - LIVE_SLACK)):
            return "missing", None, ""
        return "bad", None, f"{stage} record is {status}"
    if status not in ("current", "not-continuing") or not isinstance(record, dict):
        return "bad", None, f"{stage} record verdict unreadable"
    if exit_code != (0 if status == "current" else 1):
        return "bad", None, f"{stage} record verdict is inconsistent"
    if not is_int(record.get("written_at")) or record.get("stage") != stage \
            or not isinstance(record.get("record_id"), str) or not isinstance(record.get("result"), str) \
            or not isinstance(record.get("evidence"), dict) or not isinstance(record.get("session_id"), str) \
            or not isinstance(record.get("reason", ""), str):
        return "bad", None, f"{stage} record is malformed"
    written = record["written_at"]
    floor = since if since is not None else (c["link_since"] if c["shadow"] else c["link_since"] - LIVE_SLACK)
    if written < floor:
        return "missing", None, ""
    if not c["shadow"] and _under_repair_floor(c, stage, record):
        return "missing", None, ""  # a repaired stage's older records are history: a fresh launch reads only newer ones
    if stage == "split-pr":
        waiting = split_pending_of(c)
        if known_merge_record(record, waiting["pr"] if waiting is not None else None, c["used"]):
            return "missing", None, ""  # about a merge the chain already knows: history, never a second merge
    if written > x.now + FUTURE_SLACK:
        return "bad", None, f"{stage} record is dated in the future (clock jump)"
    if stage in ("pr-review-fixer", "split-pr", AFTER_MERGE) and record["record_id"] in c["used"] and not c["shadow"]:
        return "missing", None, ""  # already acted on (an earlier round's or part's): never read again as the next answer
    if record["record_id"] in c["used"] and not c["shadow"] and recheck_pending(c, stage):
        return "missing", None, ""  # the blocked record behind a retry or re-check: a new record has a new id
    if not c["shadow"] and not any_session:
        mine = {s.get("session_id") for s in c["sessions"] if s.get("stage") == stage and s.get("session_id")}
        if not record["session_id"] or record["session_id"] not in mine:
            return "bad", None, f"{stage} record is from another session"
    return ("current" if status == "current" else "notcont"), record, ""


def _under_repair_floor(c: dict, stage: str, record: dict) -> bool:
    """Is this record of `stage` the repaired record itself, or no newer than it, for a repair that launched `stage` fresh?"""
    repairs = c.get("repairs")
    for entry in repairs.values() if isinstance(repairs, dict) else ():
        floor = entry.get("floor") if isinstance(entry, dict) else None
        if isinstance(floor, dict) and floor.get("stage") == stage \
                and (record["record_id"] == floor.get("record_id") or record["written_at"] <= floor.get("written_at", 0)):
            return True
    return False


def recheck_pending(c: dict, stage: str) -> bool:
    """Is a retry or a re-check of this stage's blocked record under way (so that record, once used, is history)?"""
    retry = c.get("retry")
    return (isinstance(retry, dict) and retry.get("stage") == stage) or c.get("recheck_stage") == stage


def known_merge_record(rec: object, pending_pr: object, used: object) -> bool:
    """Is this a `split-pr` `waiting-merge` record about a merge the chain already knows: its PR is the pending merged PR
    (`pending_pr`, kept in `split_pending` by the machine and in `from_split_pending` by the launch guard), or
    `merge:pr<PR>` is already in `used`? Such a record is history: with a merged row now accepted by the record check,
    reading it again would replay the merge. The machine and the CLI's launch guard share this one rule."""
    if not isinstance(rec, dict) or rec.get("stage") != "split-pr" or rec.get("result") != "waiting-merge":
        return False
    evidence = rec.get("evidence")
    pr = evidence.get("pr") if isinstance(evidence, dict) else None
    if not is_int(pr) or pr <= 0:
        return False
    return pr == pending_pr or (isinstance(used, dict) and f"merge:pr{pr}" in used)


def split_gap_record(c: dict, verdict: object, merged_pr: int | None, floor: object) -> bool:
    """Is this `split-pr` record verdict the earlier split session's final result, written just before the merge of
    `merged_pr` was noticed? Shared by the machine and the CLI's launch guard, so both read the same record the same way.

    `floor` is the caller's "never older than" time: the machine passes `c["link_since"]`, the CLI passes the intent's
    `from_link_since` (its chain's `link_since` has already moved to the launch time). Fails closed: anything unreadable,
    stale, malformed, used, from another session, older than the floor, or a `waiting-merge` for the merged PR itself is
    False, and the caller keeps its status quo wait."""
    if not isinstance(verdict, dict) or not is_int(floor):
        return False
    status, rec = verdict.get("status"), verdict.get("record")
    if status not in ("current", "not-continuing") or verdict.get("exit") != (0 if status == "current" else 1) \
            or not isinstance(rec, dict):
        return False
    evidence, rid, session = rec.get("evidence"), rec.get("record_id"), rec.get("session_id")
    if rec.get("stage") != "split-pr" or not isinstance(rid, str) or not isinstance(evidence, dict) \
            or not isinstance(session, str) or not is_int(rec.get("written_at")) or rec["written_at"] < floor \
            or rid in c.get("used", {}):
        return False
    if not c.get("was_shadow"):
        mine = {s.get("session_id") for s in c.get("sessions", []) if s.get("stage") == "split-pr" and s.get("session_id")}
        if session not in mine:
            return False
    result = rec.get("result")
    if result in ("split-complete", "needs-user", "blocked"):
        return True
    pr = evidence.get("pr")
    return result == "waiting-merge" and is_int(pr) and pr > 0 and pr != merged_pr


def _gap_record(x: _Ctx, merged_pr: int | None) -> tuple[str, dict] | None:
    """(kind, record) of the split result written before the merge was noticed (kind `current` or `notcont`), or None."""
    c = x.c
    kind, rec, _why = _verdict(x, "split-pr", any_session=c["was_shadow"], since=c["link_since"])
    if kind not in ("current", "notcont") or rec is None:
        return None
    if not split_gap_record(c, x.obs["records"]["split-pr"], merged_pr, c["link_since"]):
        return None
    x.event("split-gap-record", record=rec["record_id"], result=rec["result"], pr=merged_pr)
    return kind, rec


def _ui_approved(evidence: dict) -> bool:
    """Did the user approve screenshots of the built app in the session that built this UI change?"""
    return evidence.get("ui_change") in ("yes", "unsure") and evidence.get("screenshots") == "captured" \
        and evidence.get("ui_approved") is True


def _remember_approval(c: dict, rec: dict) -> None:
    """Keep the commit whose screenshots the user approved, for the push session's policy; None when there is none."""
    c["ui_approved_head"] = rec["head"] if _ui_approved(rec["evidence"]) else None


def _pushable(rec: dict) -> bool:
    """May the chain itself start `/git-push` on this run-plan record? Only a judgment of exactly `no`, or UI work whose
    screenshots the user approved, tied to a branch and a commit; anything else leaves the push to the user."""
    evidence = rec.get("evidence")
    return isinstance(evidence, dict) and (evidence.get("ui_change") == "no" or _ui_approved(evidence)) \
        and isinstance(rec.get("head"), str) and bool(rec["head"]) and isinstance(rec.get("branch"), str) \
        and bool(rec["branch"]) and git_push_command(rec.get("repo_dir"), rec["branch"]) is not None


def _head_moved_record(x: _Ctx, stage: str) -> dict | None:
    """The `run-plan` `ready` record when it is stale ONLY because the branch commit moved on after it: the UI judgment
    was made for another head, so it is never trusted to launch a push and the push is the user's. Any other bad
    verdict (several reasons, another stage, a malformed or foreign record) stays a fault."""
    c = x.c
    if stage != "run-plan" or c["was_shadow"]:
        return None
    records = x.obs.get("records")
    verdict = records.get(stage) if isinstance(records, dict) else None
    if not isinstance(verdict, dict) or verdict.get("status") != "stale" \
            or verdict.get("reasons") != ["branch commit changed since the record"]:
        return None
    rec = verdict.get("record")
    if c["repo"] == "stronghold" and not (isinstance(rec, dict) and rec.get("branch")):
        return None  # only a stronghold plan with a branch has a commit that can move (a branchless one rides main)
    if not isinstance(rec, dict) or rec.get("stage") != stage or rec.get("result") != "ready" \
            or not isinstance(rec.get("record_id"), str) or not is_int(rec.get("written_at")) \
            or not isinstance(rec.get("evidence"), dict) or not isinstance(rec.get("session_id"), str):
        return None
    mine = {s.get("session_id") for s in c["sessions"] if s.get("stage") == stage and s.get("session_id")}
    if rec["session_id"] not in mine or rec["written_at"] < c["link_since"] - LIVE_SLACK \
            or rec["written_at"] > x.now + FUTURE_SLACK:
        return None
    return rec


def _push_exists(x: _Ctx, rec: dict) -> bool:
    """Is there already a `git-push` record for this plan and branch written at or after the run-plan record? Then the
    user pushed first (or a push is already recorded) and the chain must not start a second one."""
    return push_recorded(x.obs.get("records"), rec, x.c)


def _is_chains_own_push(chain: dict, found: dict) -> bool:
    """Is the `git-push` record `found` the chain's own (a session it launched, a record it already used) or no newer
    than a repair's floor? Then it is not the user's push."""
    mine = {s.get("session_id") for s in chain["sessions"] if s.get("stage") == "git-push"}
    return found.get("session_id") in mine or found.get("record_id") in chain["used"] \
        or (is_int(found.get("written_at")) and _under_repair_floor(chain, "git-push", found))


def push_recorded(records: object, rec: dict, chain: dict | None = None) -> bool:
    """Does `records["git-push"]` hold a record for the branch of the run-plan record `rec`, written at or after it?
    The launcher calls this again right before `claude` starts, with records read under the state lock. For a chain that
    repaired a stage (`repairs`), a record that is the chain's own (a session it launched, or one it already used) or no
    newer than a repair's floor is not the user's push: it never blocks the repair's own launch."""
    verdict = records.get("git-push") if isinstance(records, dict) else None
    found = verdict.get("record") if isinstance(verdict, dict) else None
    if isinstance(found, dict) and isinstance(chain, dict) and chain.get("repairs") and _is_chains_own_push(chain, found):
        return False
    return isinstance(found, dict) and is_int(found.get("written_at")) and found["written_at"] >= rec["written_at"] \
        and found.get("branch") == rec.get("branch") and found.get("repo_dir") == rec.get("repo_dir")


def repair_push_recorded(records: object, chain: dict) -> bool:
    """For a repair launch of `git-push` (no `run-plan` record authorizes it): is there a `git-push` record that is not this
    chain's own, not already used and newer than the repair's floor? Then another session pushed and the repair's push is
    not started. Only `push_recorded`'s own-record and floor exceptions apply; a chain with no repair floor sees any record."""
    verdict = records.get("git-push") if isinstance(records, dict) else None
    found = verdict.get("record") if isinstance(verdict, dict) else None
    if not isinstance(found, dict) or not is_int(found.get("written_at")):
        return False
    return not _is_chains_own_push(chain, found)


def _adopt_newer_push(x: _Ctx) -> None:
    """A newer `pr-opened` record of a `/git-push` for the SAME PR (the user pushed again while the chain waits for the
    merge) moves the head the chain may announce, so the PR is never held back for a head the chain no longer expects.
    Another PR, another branch or a record that is not current changes nothing."""
    c = x.c
    if c["link"] != "git-push" or not isinstance(c.get("pr_branch"), str):
        return
    kind, rec, _why = _verdict(x, "git-push", any_session=True, since=c["link_since"])
    if kind != "current" or rec is None or rec["result"] != "pr-opened" or rec["record_id"] in c["used"]:
        return
    if rec["evidence"].get("pr") != c["pr"] or rec.get("branch") != c["pr_branch"] \
            or rec.get("repo_dir") != c.get("pr_repo_dir") or not isinstance(rec.get("head"), str) or not rec["head"]:
        return
    c["used"][rec["record_id"]] = x.now
    if rec["head"] != c.get("pr_head"):
        x.event("pr-head-followed", head=rec["head"][:12], record=rec["record_id"])
        _follow_pr(x, "git-push", rec)


def _wait_for_user_push(x: _Ctx, rec: dict, reason: str, headline: str = "UI work waits for your push") -> None:
    """Hold at `waiting-ui-push`: the push is the user's. Remembers the record that caused the wait (a user's
    `/git-push` for the SAME plan and branch, from any session, written at or after it, ends the wait) and tells the
    user the command, the judgment and its reason. Nothing is pushed."""
    c = x.c
    evidence = rec["evidence"]
    judged, why, _shots = ui_facts(evidence)
    if judged == "no":  # only reachable when the judgment is not tied to a branch and a commit
        why = f"not tied to a commit ({why})"
    command = git_push_command(rec.get("repo_dir"), rec.get("branch"))
    c["wait_record_id"], c["wait_after"] = rec["record_id"], rec["written_at"]
    c["wait_branch"] = rec.get("branch") if isinstance(rec.get("branch"), str) else None
    c["wait_repo_dir"] = rec.get("repo_dir") if isinstance(rec.get("repo_dir"), str) else None
    c["link"], c["link_since"] = "git-push", rec["written_at"]
    c["used"][rec["record_id"]] = x.now
    x.set_state("waiting-ui-push", reason,
                f"{headline}. UI judgment {judged}: {why.rstrip('.')}. The chain pushed nothing; "
                "after you run it the chain follows the PR.", command=command, shots=has_shots(evidence))


def _follow_pr(x: _Ctx, stage: str, rec: dict) -> None:
    """Start following the PR a `pr-opened` or `waiting-merge` record names. The head the record states is the head
    the user is later told to merge; a different head is never announced as ready."""
    c, evidence = x.c, rec["evidence"]
    if c.get("pr") != evidence["pr"]:  # the rounds limit is per PR: the next part of a split starts with fresh rounds
        c["round"], c["signature"] = 0, None
    c["pr"] = evidence["pr"]
    head = rec.get("head")
    c["pr_head"] = head if isinstance(head, str) and head else None
    c["pr_head_adopt"] = False
    for key, name in (("pr_repo_dir", "repo_dir"), ("pr_branch", "branch")):
        c[key] = rec.get(name) if isinstance(rec.get(name), str) and rec[name] else None
    if "ui_change" in evidence or not isinstance(c.get("pr_ui"), dict):  # a rerun-only record keeps the earlier facts
        c["pr_ui"] = {"ui_change": evidence.get("ui_change"), "ui_reason": _short_reason(evidence.get("ui_reason")),
                      "screenshots": _public(evidence.get("screenshots"), 220)}
    for key in ("ready_head", "ready_url", "not_ready_key", "not_ready_since", "pr_polled_at", "pr_unavail_since",
                "pr_unavail_alert_at", "stuck_notified", "ready_told_head", "ready_told_at", "ready_quiet", "ready_ci_steps"):
        c[key] = None
    c["link"], c["link_since"] = stage, x.now


def _note_launched(c: dict, stage: str, rec: dict) -> None:
    """Remember what the chain accepted to launch `stage` from: the authorizing record's id, repo folder and branch. Only
    safe values are kept; a record without them leaves the entry as it was (a repair then reads the record as the user's)."""
    repo_dir, branch = rec.get("repo_dir"), rec.get("branch")
    if isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch):
        c.setdefault("launched", {})[stage] = {"record_id": rec["record_id"], "repo_dir": repo_dir, "branch": branch}


def _advance(x: _Ctx, stage: str, rec: dict, observation: str | None = None, since: int | None = None) -> None:
    """A current, attributable, continuing record of `stage`: move the chain on."""
    c = x.c
    c.pop("split_hold", None)  # a newer record of the split is taken
    result, rid, evidence = rec["result"], rec["record_id"], rec["evidence"]
    x.trigger_since = since if since is not None else rec["written_at"]
    if rid in c["used"]:
        x.needs_user("record was already used by this chain")
        return
    if recheck_pending(c, stage):  # the stage recovered: a later block of it starts at count 0
        c.pop("retry", None)
        c.pop("recheck_stage", None)
        x.event("retry-cleared", stage=stage, record=rid)
    key = (stage, result)
    if key == (FIRST_STAGE, "ready"):
        if c["from_stage"] != FIRST_STAGE:  # only a step chain plans first; any other chain reaching this is a fault
            x.needs_user(f"unexpected result {result!r} from {stage}")
            return
        x.request(observation or "record-ready", "launch", "plan-reviewer", rid, trigger=stage)
    elif key == ("plan-reviewer", "ready") and c.get("review_only") is True:
        c["used"][rid] = x.now  # a master is reviewed, never built: the chain ends here, also after a resume
        x.set_state("finished", "master reviewed")
    elif key == ("plan-reviewer", "ready"):
        x.request(observation or "record-ready", "launch", "run-plan", rid, trigger=stage)
    elif key == ("run-plan", "ready"):
        if c["repo"] == "stronghold" and not rec.get("branch"):
            # a branchless plan: the record proved its files are on main: no branch to push, no PR to follow
            c["used"][rid] = x.now
            x.set_state("finished", "stronghold plan done: its work is already on main")
            judged, reason, shots = ui_facts(evidence)
            seen = f" Screenshots: {shots}." if judged != "no" else ""
            x.alert("info", f"{_stronghold_boxes_lead(x)}plan done, reviewed and on main. UI judgment {judged}: {reason.rstrip('.')}.{seen}",
                    shots=has_shots(evidence))
        elif _push_exists(x, rec):  # the user already ran /git-push for this branch: a second push would be a duplicate
            _wait_for_user_push(x, rec, "a /git-push for this branch already exists",
                                "A /git-push for this branch already exists, so the chain pushes nothing")
        elif _pushable(rec):
            _remember_approval(c, rec)
            _note_launched(c, "git-push", rec)
            x.request(observation or "record-ready", "launch", "git-push", rid, trigger=stage)
            if x.d.launches or (c["state"] == "waiting-capacity" and not c["shadow"]):
                # a real launch (or one queued for capacity), not observe or shadow: say what is pushed and why
                judged, reason, _shots = ui_facts(evidence)
                approved = " (you approved the screenshots)" if _ui_approved(evidence) else ""
                x.alert("info", f"pushing the branch: UI judgment {judged}{approved}: {reason}",
                        command=git_push_command(rec.get("repo_dir"), rec.get("branch")), shots=has_shots(evidence))
        else:  # unapproved UI work, a missing or malformed judgment, or one not tied to a head, all wait for the user
            _wait_for_user_push(x, rec, "UI change (or unsure): the push is the user's")
    elif key == ("git-push", "ready") and c["repo"] == "stronghold":
        # the branch landed on main (the record names the landed commit): no split, after-merge stage or PR wait
        c["used"][rid] = x.now
        x.set_state("finished", "stronghold plan landed on main")
        x.alert("info", _landed_notice(x, evidence))
    elif key == ("git-push", "split-handoff"):
        default = "record-split-handoff-other-session" if x.d.row_state == "waiting-ui-push" else "record-split-handoff"
        # every later launch of the split (one per merged part) resumes from the same handoff file and branch
        c["split_handoff"] = evidence.get("handoff") if isinstance(evidence.get("handoff"), str) else None
        c["split_branch"] = rec.get("branch") if isinstance(rec.get("branch"), str) else None
        c["split"] = True  # the link changes when a fixer works on a part, so a split is remembered here
        _note_launched(c, "split-pr", rec)
        if isinstance(c.get("launched"), dict) and "git-push" in c["launched"]:
            _note_launched(c, "git-push", rec)  # a git-push that moved the branch: its own handoff names the new one
        x.request(observation or default, "launch", "split-pr", rid, trigger=stage)
    elif key == ("pr-review-fixer", "pr-opened") and main_open(c) is not None and c["main_run"].get("fixer_launched"):
        _main_fixer_record(x, rec)  # the main-branch fixer: its own path, never the chain's PR
    elif key in (("git-push", "pr-opened"), ("split-pr", "waiting-merge"), ("pr-review-fixer", "pr-opened")):
        if key == ("split-pr", "waiting-merge") and x.d.row_state == "starting" and 14 not in ENABLED_STEPS:
            x.d.observation = observation or ""
            x.needs_user("split chaining is not enabled yet (step 14)", "split-pr needs you: not automated yet")
            return
        pr = evidence.get("pr")
        if not is_int(pr) or pr <= 0:
            x.needs_user(f"{stage} record has no usable PR number")
            return
        if stage == "split-pr":
            c["split"] = True
        if stage == "pr-review-fixer" and not _fixer_record_ok(x, rec):
            return
        c["used"][rid] = x.now
        _follow_pr(x, stage, rec)
        x.set_state("waiting-merge", f"watching PR {c['pr']}")
        if stage == "split-pr" and str(evidence.get("part")) == "1" and isinstance(rec.get("reason"), str) and rec["reason"]:
            # nobody saw the split's 2d question: the first part's record carries the parts, deploys and manual rollout
            x.alert("info", f"split started, part 1 is PR {c['pr']}: {rec['reason']}")
    elif key == ("split-pr", "split-complete"):
        _merged_done(x, observation or "record-split-complete-checks", "all parts merged",
                     "split complete: every part merged", rec)
    elif key == (AFTER_MERGE, "ready"):
        _after_merge_ready(x, rec)
    else:
        x.needs_user(f"unexpected result {result!r} from {stage}")


def _landed_notice(x: _Ctx, evidence: dict) -> str:
    """The finished notice of a landed stronghold chain. Unticked after-merge boxes are named first (plan and count) because
    the after-merge stage never runs for the stronghold: an unreadable plan says the count is unknown, never zero."""
    sha = str(evidence.get("landed_sha", ""))[:7]
    return _public(f"{_stronghold_boxes_lead(x)}plan landed on main at {sha}.", MAX_NOTICE)


def _stronghold_boxes_lead(x: _Ctx) -> str:
    """The sentence naming `<repo>/<plan>` and how many after-merge boxes are unticked ('' when none)."""
    state = x.obs.get("stronghold_after_merge")
    count = state.get("count") if isinstance(state, dict) else None
    plan = f"{x.c['repo']}/{x.c['plan']}"
    if not is_int(count):
        return f"{plan}: the number of unticked after-merge boxes is unknown (plan unreadable); check it by hand. "
    if count > 0:
        return f"{plan}: {count} unticked after-merge box{'es' if count != 1 else ''} left for you (the chain does not run them). "
    return ""


def leave_command(chain: dict) -> str:
    """The user's answer "leave the rest of the after-merge items" (created by Step 7; the notices name it first)."""
    return f"make chain-leave PLAN={chain['repo']}/{chain['plan']}"


def after_merge_notice(chain: dict, summary: str) -> str:
    """The text of an after-merge stop: the leave command first and whole, then the summary, cut to what is left. The
    chain-resume command travels in the alert's own `command` field, so neither command is ever cut."""
    lead = f"{LEAVE_LEAD}{leave_command(chain)}; "
    return lead + _public(summary, max(MAX_NOTICE - len(lead), 0))


def _after_merge_state(c: dict) -> dict | None:
    state = c.get("after_merge")
    return state if isinstance(state, dict) and not after_merge_problems(state) else None


def _finish_merged(x: _Ctx, reason: str, public: str, rec: dict | None) -> None:
    """The chain ends at a merge exactly as it did before the after-merge stage existed."""
    if rec is not None:
        x.c["used"][rec["record_id"]] = x.now
    x.set_state("finished", reason, public)


def queue_cleanup(x: _Ctx, repo_dir: object, branch: object, pr: object, head: object, *, manifest: bool = False) -> None:
    """Queue the worktree of a merged PR for removal by the watcher (`stage_chain_cleanup.run_cleanup`). Pure: only the
    chain's `cleanup` list changes. One entry per `(repo_dir, branch, pr)`: a merge site that runs again (split gate busy,
    unreadable after-merge items, `split-complete`) leaves the existing entry exactly as it is. Nothing is queued for a
    shadow chain or without a PR number (a stronghold branch that landed on main); a missing repo, branch or (unless
    `manifest`, a split-manifest row that holds no head) head, or a repo or branch that is not a plain name
    (`SAFE_ARG`, the guard `git_push_command` uses), queues nothing and logs one event."""
    c = x.c
    if c["shadow"] or not is_int(pr) or pr <= 0:
        return
    if not (isinstance(repo_dir, str) and SAFE_ARG.match(repo_dir) and isinstance(branch, str) and SAFE_ARG.match(branch)) \
            or not (manifest or is_str_head(head)):
        x.event("cleanup-not-queued", pr=pr, why="the PR's repository, branch or head is unknown or not a plain name")
        return
    entries = c.get("cleanup")
    if not isinstance(entries, list):
        entries = c["cleanup"] = []
    if any(isinstance(e, dict) and (e.get("repo_dir"), e.get("branch"), e.get("pr")) == (repo_dir, branch, pr)
           for e in entries):
        return
    entries.append({"repo_dir": repo_dir, "branch": branch, "pr": pr, "head": head if is_str_head(head) else None,
                    "queued_at": x.now, "attempts": 0, "next_at": x.now + CLEANUP_DELAY_S, "state": "pending"})
    x.event("cleanup-queued", pr=pr, branch=branch)


def _queue_followed(x: _Ctx, head: object) -> None:
    """The PR the chain follows has merged: queue its worktree. `head` is the polled document's head when the caller has
    one, else the head the chain recorded; the removal pass checks the PR again at removal time."""
    c = x.c
    queue_cleanup(x, c.get("pr_repo_dir"), c.get("pr_branch"), c.get("pr"), head if is_str_head(head) else c.get("pr_head"))


def _queue_manifest_parts(x: _Ctx, rec: dict) -> None:
    """A `split-complete` record: every manifest part with status `merged` (followed by the chain or not) is queued. The
    manifest holds no head, so such an entry has `head: None` and the pass compares the merged PR's head with the
    worktree. `repo_dir` is the record's, else the chain's own. No rows key in the observation (not looked at) queues
    nothing and says nothing; an unreadable manifest queues nothing more and logs one event."""
    info = x.obs.get("after_merge")
    if not isinstance(info, dict) or "rows" not in info:
        return
    rows = info["rows"]
    if not isinstance(rows, list):
        x.event("cleanup-manifest-unreadable")
        return
    repo_dir = rec.get("repo_dir") if isinstance(rec.get("repo_dir"), str) and rec["repo_dir"] else x.c.get("pr_repo_dir")
    for row in rows:
        if isinstance(row, dict):
            queue_cleanup(x, repo_dir, row.get("branch"), row.get("pr"), None, manifest=True)


def _merged_done(x: _Ctx, observation: str, finish_reason: str, finish_public: str, rec: dict | None = None,
                 head: object = None) -> None:
    """The one place a merge ends a chain (a non-split PR merged, a `merged` event, a `split-complete` record): the
    merged PR's worktree is queued for removal (a `split-complete` record queues its manifest's merged parts instead),
    then the main-branch watch runs first (`_enter_main_watch`), then the chain goes on as it always did
    (`_merged_after`): finished when the plan has no after-merge items left, else one `after-merge` session first. `rec`
    is the split-complete record, whose id is then the launch key; without it the key is `after-merge:pr<N>`.
    `observation` names the caller's launch-table row (`pr-merged-checks`, `record-split-complete-checks`). `head` is
    the merged PR's head as the caller read it."""
    if rec is None:
        _queue_followed(x, head)
    else:
        _queue_manifest_parts(x, rec)
    if _enter_main_watch(x, observation, finish_reason, finish_public, rec):
        return
    _merged_after(x, observation, finish_reason, finish_public, rec)


def _merged_after(x: _Ctx, observation: str, finish_reason: str, finish_public: str, rec: dict | None) -> None:
    """What a merge does once the main-branch watch (if any) is over: see `_merged_done`."""
    c = x.c
    info = x.obs.get("after_merge")
    count = info.get("count") if isinstance(info, dict) else None
    count = count if is_int(count) and count >= 0 else None
    enabled = AFTER_MERGE_ROWS in ENABLED_STEPS
    if not enabled or c["shadow"] or c["repo"] == "stronghold" or count == 0:
        if enabled and c["shadow"] and count is not None and count >= 1:
            x.event("would-launch", stage=AFTER_MERGE, kind="launch", boxes=count, record=rec["record_id"] if rec else None)
        _finish_merged(x, finish_reason, finish_public, rec)
        return
    split = is_split(c)
    seen = info.get("pr") if isinstance(info, dict) and split else None  # a non-split chain's PR is its own
    pr = seen if is_int(seen) and seen > 0 else (None if split else c.get("pr"))  # a split's PR is its LAST part's
    if count is None or not is_int(pr) or pr <= 0:
        error = info.get("error") if isinstance(info, dict) else None
        _after_merge_unreadable(x, observation, error or "the plan or the split manifest could not be read")
        return
    state = _after_merge_state(c) or {}
    c["after_merge"] = {**{k: v for k, v in state.items() if k in ("answered_at",)},
                        "pr": pr, "since": state.get("since", x.now), "boxes": count}
    if not split:
        c["link"] = AFTER_MERGE  # a split keeps its link until the launch commits, so `_watching` re-reads its record
    key = rec["record_id"] if rec is not None else f"after-merge:pr{pr}"
    x.request(observation, "launch", AFTER_MERGE, key)


# ----------------------------------------------------------------------------- the main-branch watch (item 19)

def _enter_main_watch(x: _Ctx, observation: str, reason: str, public: str, rec: dict | None) -> bool:
    """A merge was seen: watch the push runs of the merge commit first. True when the chain now waits in `main-watch`.
    Never for a stronghold or shadow chain, and never twice for one chain (a watch that exists, ended or not, is the
    only one: `chain-resume` and a second merge event never make another). A merge with no commit id says so once."""
    c = x.c
    if c["shadow"] or c["repo"] == "stronghold" or 13 not in ENABLED_STEPS or "main_run" in c:
        return False
    sha = c.get("merge_commit")
    base = {"sha": None, "since": x.now, "reruns": {}, "fixer_launched": False}
    if not (isinstance(sha, str) and MAIN_SHA.fullmatch(sha)):
        c["main_run"] = {**base, "done": "no-sha", "told": False}
        x.alert("info", "a PR merged but its merge commit is unknown, so the runs on main are not watched")
        x.event("main-watch-skipped", why="no merge commit")
        return False
    then = {"observation": observation, "reason": reason, "public": public, "rid": rec["record_id"] if rec else None}
    c["main_run"] = {**base, "sha": sha, "then": then, "repo_dir": c.get("pr_repo_dir"), "owed": None, "told": False}
    x.set_state("main-watch", f"watching the runs on main for {sha[:7]}")
    x.event("main-watch-started", sha=sha[:7])
    return True


def _main_fixer_stop(x: _Ctx, previous: str, reason: str) -> bool:
    """A needs-user or blocked stop while the main-branch fixer runs (or is owed): never a stop for the user. The watch
    is told to end (`fixer_end`) and the chain waits in `main-watch`, where the next pass sends the one end message.
    True when the stop was taken over."""
    c = x.c
    m = main_open(c)
    if m is None or m.get("fixer_end") or previous in ("needs-user", "blocked"):
        return False
    if m.get("fixer_launched") and c.get("link") == "pr-review-fixer":
        why = "ended"
    elif previous == "main-watch" and m.get("owed") is not None:
        why = "unlaunchable"
    else:
        return False
    m["fixer_end"], m["fixer_reason"] = why, reason[:MAX_TEXT]
    c["state"], c["state_since"], c["reason"] = "main-watch", x.now, f"the main-branch fixer {why}: {reason}"[:MAX_TEXT]
    c["last_hold"] = None
    x.event("transition", to="main-watch", reason=c["reason"], frm=previous)
    return True


def _main_fixer_launch_over(c: dict, intent: dict, why: str) -> bool:
    """A refused or unconfirmed launch of the main-branch fixer (`fail_launch`, `unknown_launch`): the watch ends as
    "fixer ended without a PR" on the next pass. True when the intent was one."""
    m = main_open(c)
    if m is None or not is_int((intent.get("on_launch") or {}).get("main_run")):
        return False
    m.update(fixer_end="ended", fixer_reason=why[:MAX_TEXT])
    return True


def _main_watch(x: _Ctx) -> None:
    """One pass over a chain in `main-watch`: finish what an ended watch still owes, end it on its clocks, or judge the
    push runs a read brought and ask for the one fixer when a rerun failed again."""
    c = x.c
    m = c.get("main_run")
    if not isinstance(m, dict):
        x.needs_user("internal: main-watch without main_run")
        return
    if m.get("done"):
        _main_continue(x)  # an after-merge read that failed is retried here every pass
        return
    if m.get("fixer_end"):
        _main_end(x, "unlaunchable" if m["fixer_end"] == "unlaunchable" else "no-pr")
        return
    poll = x.obs.get("pr")
    event = poll.get("event") if isinstance(poll, dict) else None
    if event == "main-rerun-failed":
        _main_end(x, "rerun-failed")
    elif x.elapsed(m.get("since")) >= MAIN_WATCH_S:
        _main_end(x, "unlaunchable" if m.get("owed") is not None else "expired")
    elif m.get("owed") is not None:
        _main_ask_fixer(x, m)  # deferred (capacity, usage hold, off switch): asked again every pass, never queued
    elif event == "main-runs":
        _main_runs(x, m, poll)


def _main_runs(x: _Ctx, m: dict, poll: dict) -> None:
    c = x.c
    m["polled_at"] = x.now
    runs = poll.get("runs")
    if poll.get("error") or not isinstance(runs, list):
        m["read_errors"] = m.get("read_errors", 0) + 1  # a failed read is never "no run"
        x.event("main-read-failed", error=_public(poll.get("error") or "no answer", 120), in_a_row=m["read_errors"])
        return
    m["read_errors"] = 0
    runs = [r for r in runs if isinstance(r, dict) and is_int(r.get("id"))]
    if not runs:
        if x.elapsed(m["since"]) >= MAIN_NO_RUN_S:
            _main_end(x, "no-run")
        return
    fresh, again, pending = [], [], False
    for run in runs:
        attempt = run.get("attempt") if is_int(run.get("attempt")) else 1
        saved = m["reruns"].get(str(run["id"]))
        if run.get("status") != "completed" or (isinstance(saved, dict) and attempt <= saved.get("attempt", 0)):
            pending = True  # still going, or still the conclusion from before the rerun: never counted again
        elif run.get("conclusion") in MAIN_FAILED:
            (again if saved is not None else fresh).append(run)
    if pending:
        return
    for run in fresh:
        attempt = run.get("attempt") if is_int(run.get("attempt")) else 1
        m["reruns"][str(run["id"])] = {"attempt": attempt, "at": x.now}  # saved as attempted before the command is sent
        m["url"] = run.get("url") if isinstance(run.get("url"), str) else m.get("url")
        x.d.actions.append({"type": "rerun", "chain": c["chain_id"], "run_id": run["id"], "repo_dir": m.get("repo_dir")})
        x.event("main-rerun-decided", run=run["id"])
    if fresh:
        return
    if again:
        m["owed"] = again[0]["id"]
        m["url"] = again[0].get("url") if isinstance(again[0].get("url"), str) else m.get("url")
        _main_ask_fixer(x, m)
        return
    _main_end(x, "green")


def _main_ask_fixer(x: _Ctx, m: dict) -> None:
    x.request("main-run-failed", "launch", "pr-review-fixer", f"main-run:{m['owed']}", on_launch={"main_run": m["owed"]})


def _main_fixer_record(x: _Ctx, rec: dict) -> None:
    """The main-branch fixer's `pr-opened` record, on its own path (`_fixer_record_ok` is about the chain's PR). It must
    name the run the fixer was sent for; it ends the watch and is never followed as a PR."""
    c, m, evidence = x.c, x.c["main_run"], rec["evidence"]
    pr = evidence.get("pr")
    if evidence.get("main_run") != m.get("run") or not is_int(pr) or pr <= 0:
        x.needs_user("the fixer's record names another run or has no PR", "the main-branch fixer's record does not match its run")
        return
    c["used"][rec["record_id"]] = x.now
    x.d.row_state = c["state"] = "main-watch"
    _main_end(x, "pr", pr=pr)


def _main_end(x: _Ctx, kind: str, pr: int | None = None) -> None:
    """The watch is over: exactly one message for a non-success end (none for green or no run), then the chain goes on
    as a merge does today."""
    c, m = x.c, x.c["main_run"]
    m["done"], m["owed"] = kind, None
    sha = m["sha"][:7]
    url = m.get("url") or None
    why = _public(m.get("fixer_reason") or "", 100)
    texts = {"pr": f"the runs on main failed twice at {sha}; the fixer opened PR {pr}",
             "no-pr": f"the runs on main failed twice at {sha}; the fixer ended without a PR" + (f" ({why})" if why else ""),
             "unlaunchable": f"the runs on main failed twice at {sha}; the fixer cannot be launched",
             "rerun-failed": f"the runs on main failed at {sha}; the command to rerun them failed",
             "expired": f"the runs on main at {sha} were not all done after 6 hours; the watch ended"}
    m["told"] = kind in texts
    if kind in texts:
        link = None
        if kind == "pr" and isinstance(c.get("pr_url"), str):
            link = re.sub(r"/pull/\d+$", f"/pull/{pr}", c["pr_url"])
        elif kind != "pr":
            link = url
        x.alert("info", texts[kind], link=link, main=True)
    x.event("main-watch-ended", kind=kind, sha=sha)
    _main_continue(x)


def _main_continue(x: _Ctx) -> None:
    then = x.c["main_run"].get("then") or {}
    rid = then.get("rid")
    _merged_after(x, then.get("observation") or "pr-merged-checks", then.get("reason") or "PR merged",
                  then.get("public") or "PR merged", {"record_id": rid} if isinstance(rid, str) else None)


def _after_merge_unreadable(x: _Ctx, observation: str, error: str) -> None:
    """A merge whose plan items (or split's last PR) cannot be read: hold and retry for AFTER_MERGE_READ_RETRY_S, then
    ask the user. Never finished, never launched. The marker is saved on the first miss so the stage stays recoverable
    (`pr` is the chain's own PR until a real last part is read)."""
    c = x.c
    state = _after_merge_state(c)
    placeholder = state["pr"] if state is not None else c.get("pr")
    if not is_int(placeholder) or placeholder <= 0:
        x.needs_user("a merge was seen but the chain has no PR number to check", command=resume_command(c))
        return
    state = {k: v for k, v in (state or {}).items() if k in ("answered_at", "logged_at")} | {
        "pr": placeholder, "since": state["since"] if state is not None else x.now, "boxes": None}
    c["after_merge"] = state
    if not is_split(c):
        c["link"] = AFTER_MERGE
    waited = x.elapsed(state["since"])
    if waited > AFTER_MERGE_READ_RETRY_S:
        x.needs_user(f"could not read the plan's after-merge items: {_public(error, 120)}",
                     f"a PR merged but the plan's after-merge items could not be read for {waited // 60} min: "
                     f"{_public(error, 160)}. Run {resume_command(c)} when the plan is readable", command=resume_command(c))
        return
    x.d.observation = observation
    x.d.held = "the plan's after-merge items cannot be read yet"
    if not is_int(state.get("logged_at")) or x.elapsed(state["logged_at"]) >= AFTER_MERGE_LOG_EVERY:
        state["logged_at"] = x.now
        x.event("after-merge-unreadable", error=_public(error, 160), waited=waited)


def _after_merge_ready(x: _Ctx, rec: dict) -> None:
    """The stage said `ready`: finished, once its record is about the PR the chain saved."""
    c = x.c
    state = _after_merge_state(c)
    named = rec["evidence"].get("pr")
    if state is None or named != state["pr"]:
        wanted = state["pr"] if state is not None else "?"
        x.needs_user(f"the after-merge record names PR {named}, not {wanted}", command=resume_command(c))
        return
    c["used"][rec["record_id"]] = x.now
    c["after_merge"].pop("answered_at", None)
    x.set_state("finished", "after-merge checks done", "after-merge checks are done")


def _fixer_record_ok(x: _Ctx, rec: dict) -> bool:
    """A fixer `pr-opened` record is believed only when it is about the PR the chain follows, changed the head (or is a
    rerun-only record, which pushes nothing) and does not repeat the failure the previous round reported. Otherwise the
    user is told; a fix that did not fix is never announced as progress."""
    c, evidence = x.c, rec["evidence"]
    if evidence.get("pr") != c.get("pr"):
        x.needs_user("the fixer's record names another PR", "a fixer finished but its record is about another PR")
        return False
    head = rec.get("head")
    if not is_str_head(head) or (head == c.get("pr_head") and "rerun_of" not in evidence):
        x.needs_user("the fixer says it pushed but the PR head did not change",
                     f"the fixer finished on PR {c['pr']} but the PR is unchanged, so nothing was fixed")
        return False
    signature = evidence.get("signature")
    if isinstance(signature, str) and signature and signature == c.get("signature"):
        x.needs_user(f"the same failure came back after a fix: {_public(signature, 120)}",
                     f"PR {c['pr']} fails the same way after a fix round ({_public(signature, 120)}). Look at it; "
                     f"Run {resume_command(c)} to let the chain try again")
        return False
    c["signature"] = signature if isinstance(signature, str) and signature else None
    return True


def _nothing_to_fix(x: _Ctx, rec: dict) -> bool:
    """The fixer found nothing left to fix (the PR changed since the watcher looked): back to polling, the round it used
    stays counted (so this cannot loop), the commit mark is lifted for the head, and the next poll is prompt."""
    c, evidence = x.c, rec["evidence"]
    if rec["result"] != "needs-user" or evidence.get("outcome") != "nothing-to-fix" or evidence.get("pr") != c.get("pr") \
            or evidence.get("round") != c.get("round") or rec.get("head") != c.get("pr_head") \
            or not is_str_head(c.get("pr_head")) or rec["record_id"] in c["used"]:
        return False
    c["used"][rec["record_id"]] = x.now
    marks = _marks(c)
    for key in [k for k in marks if k.endswith(f":{c['pr_head']}")]:
        del marks[key]
    for key in ("ready_head", "not_ready_key", "not_ready_since", "pr_polled_at", "pr_unavail_since"):
        c[key] = None
    c["link_since"] = x.now
    x.event("fixer-nothing-to-fix", record=rec["record_id"], round=c["round"])
    x.set_state("waiting-merge", "the fixer found nothing left to fix; watching the PR again")
    return True


def _goes_on(stage: str) -> str:
    """What to do about a stopped review or build. A stopped push or split still needs `chain-resume`."""
    return ". Settle it in its chat; the chain goes on by itself once the stage finishes cleanly" \
        if stage in (FIRST_STAGE, "plan-reviewer", "run-plan") else ""


def _retry_refusal(x: _Ctx, stage: str, rec: dict, caller: str) -> str | None:
    """Why a blocked record's retry cause is not honoured (None: it is). The causes are fixed, the five stages are the
    only ones retried, the record must be from a session this chain launched for the stage, a shadow chain never resumes
    anything, and only the running/watching call site may start a retry."""
    c = x.c
    if caller != "running":
        return caller if caller in RETRY_CALLERS else "unknown-caller"
    if stage not in RETRY_STAGES:
        return "stage"
    if c["shadow"]:
        return "shadow"
    if not any(s.get("stage") == stage and s.get("session_id") == rec["session_id"] for s in c["sessions"]):
        return "session"
    return None


def _blocked_with_cause(x: _Ctx, stage: str, rec: dict, caller: str) -> bool:
    """A `blocked` record that names a self-clearing cause: wait quietly, then ask the same conversation to check again,
    twice. True when handled (waiting, or the limit alert); False for the plain blocked path (the cause is not honoured)."""
    c = x.c
    cause = rec["evidence"].get("retry")
    if cause is None:
        return False
    refused = _retry_refusal(x, stage, rec, caller) if cause in RETRY_CAUSES else "cause"
    if refused is not None:
        x.event("retry-ignored", stage=stage, cause=str(cause)[:40], **({"why": refused} if refused in ("shadow", "stage", "session", "cause") else {"caller": refused}))
        return False
    previous = c.get("retry")
    count = previous["count"] if isinstance(previous, dict) and previous.get("stage") == stage else 0
    if count >= x.limit("max_retries_per_stage"):
        say = _public(rec.get("reason"), 200) or "no reason given"
        c["retry"] = {**previous, "cause": cause, "record_id": rec["record_id"], "session_id": rec["session_id"]}
        c["used"][rec["record_id"]] = x.now
        x.set_state("blocked", f"{stage} reported blocked",
                    f"{stage} is still blocked after {x.limit('max_retries_per_stage')} re-checks: {say}")
        return True
    c["retry"] = {"stage": stage, "session_id": rec["session_id"], "cause": cause, "count": count,
                  "next_at": rec["written_at"] + RETRY_WAITS[count], "record_id": rec["record_id"]}
    c["used"][rec["record_id"]] = x.now
    x.event("retry-wait", cause=cause, count=count, next_at=c["retry"]["next_at"])
    x.set_state("waiting-retry", f"{stage} blocked ({cause}); checks again by itself")
    return True


def _repair_exhausted(entry: dict, repair: str, reason_sha: str, head: str, main_sha: str | None) -> bool:
    """Has this stage used its repairs: two charged, `finish-own-work` already tried, or the same repair for the same reason,
    head and `main` as the last one (nothing changed, so another try would only repeat it)?"""
    last = entry["last"]
    return entry["count"] >= MAX_REPAIRS or (repair == "finish-own-work" and entry["nudged"]) \
        or (last["repair"], last["reason_sha"], last["head"], last["main_sha"]) == (repair, reason_sha, head, main_sha)


def _tried(entry: dict) -> list[str]:
    """The repairs a stage's entry has used, in order (an entry without the list names its last one)."""
    tried = entry.get("tried")
    if isinstance(tried, list) and tried:
        return list(tried)
    last = entry.get("last")
    return [last["repair"]] if isinstance(last, dict) else []


def _repair_limit(x: _Ctx, stage: str, record_id: str, entry: dict) -> None:
    """The repair bound was reached: one constant alert and the chain waits for the user. The record is history."""
    x.c["used"][record_id] = x.now
    x.event("repair-limit", stage=stage, count=entry["count"], repair=entry["last"]["repair"])
    x.needs_user(f"{stage} stopped again after {entry['count']} repairs ({', '.join(_tried(entry))}): needs you")


def _repair_timer(x: _Ctx) -> bool:
    """Time a repair that is wanted but not started (the session is not idle, the launch keeps being called off): after
    NOT_READY_LIMIT the user is asked, once. False when that happened."""
    c = x.c
    if c.get("not_ready_key") != REPAIR_HELD_KEY or not is_int(c.get("not_ready_since")) \
            or c["not_ready_since"] > x.now + FUTURE_SLACK:
        c["not_ready_key"], c["not_ready_since"] = REPAIR_HELD_KEY, x.now
        return True
    waited = x.elapsed(c["not_ready_since"])
    if waited < NOT_READY_LIMIT:
        return True
    c["not_ready_key"] = c["not_ready_since"] = None
    x.event("repair-held-limit", waited=waited)
    x.needs_user(REPAIR_HELD_REASON)
    return False


def _old_session_ready(x: _Ctx) -> bool:
    """Is the session being repaired free to be resumed or replaced? A busy or waiting one is not; one still labelled live
    but not shown idle (`idle` from the classification) is not either. Anything that ended, or no view of it, is."""
    session = x.obs.get("session")
    if not isinstance(session, dict):
        return True
    kind = session.get("kind")
    if kind in ("busy", "waiting", "unknown"):
        return session_idle(session, x.now)
    return True


def _owned_session_idle(session: dict, now: int) -> bool:
    """Is one listed live chain session idle by the rule `_read_idle` applies right before a stop: a background session, not
    busy, not waiting, awaiting nothing, labelled `blocked` or `done` (or `working` with status `idle`, quiet for
    CLOSE_AFTER_WORKING) and with its background work read and none live? Anything unread is not idle. A mirror of
    `stage_chain_sessions.idle_entry`, the authoritative rule (`IdleRuleAgreementTests` pins the agreement)."""
    background = session.get("background")
    if session.get("kind") != "background" or session.get("status") in ("busy", "waiting") or session.get("waitingFor") \
            or not isinstance(background, dict) or background.get("live") != 0:
        return False
    if session.get("state") in ("blocked", "done"):
        return True
    progress = session.get("progress_at")
    return session.get("state") == "working" and session.get("status") == "idle" and is_int(progress) \
        and now - progress >= CLOSE_AFTER_WORKING


def _fresh_repair_wait(x: _Ctx) -> tuple[bool, list[str], bool]:
    """(ready, sessions to stop, an open question) for a fresh-launch repair: the stopped stage's session (the view in
    `obs["session"]`) and every live session this chain owns for the stage being launched or the stopped stage
    (`obs["repair_sessions"]`, read by the CLI) must be idle. A question being asked is its own case: it is never timed."""
    ready, asking = _old_session_ready(x), _session_asks(x.obs.get("session"))
    live = x.obs.get("repair_sessions")
    stops: list[str] = []
    if "repair_sessions" in x.obs and live is None:
        ready = False  # the sessions could not be listed: nothing is stopped or launched on a guess
    if isinstance(live, dict):
        for sid, session in sorted(live.items()):
            if not isinstance(session, dict):
                ready = False
            elif _owned_session_idle(session, x.now):
                stops.append(sid)
            else:
                ready = False
                asking = asking or session.get("status") == "waiting" or bool(session.get("waitingFor"))
    return ready, stops, asking


def _session_asks(session: object) -> bool:
    """Does this session wait for the user's answer (an open question)?"""
    return isinstance(session, dict) and (session.get("kind") == "waiting" or bool(session.get("waitingFor")))


def _repair_ready(x: _Ctx, name: str) -> tuple[bool, list[str]]:
    """Wait for the old session(s) of this repair (timed, an open question exempt) and say whether it may be requested, with
    the sessions a fresh launch stops first. `finish-own-work` resumes the one session, so it stops nothing."""
    observation = "repair-resume" if name == "finish-own-work" else "repair-launch"
    if name == "finish-own-work":
        ready, stops, asking = _old_session_ready(x), [], _session_asks(x.obs.get("session"))
    else:
        ready, stops, asking = _fresh_repair_wait(x)
    return _repair_gate(x, ready, asking, observation), stops


def session_idle(session: dict, now: int) -> bool:
    """Is this live session idle, so it may be resumed or replaced? It is not busy or waiting, awaits nothing and has no
    live background work, and its label is `blocked` or `done` (`idle` from the classification), or `working` with status
    `idle` and quiet (`progress_at`) for CLOSE_AFTER_WORKING, the rule `closable_sessions` and the close path use. A
    mirror of `stage_chain_sessions.idle_entry`, the authoritative rule (`IdleRuleAgreementTests` pins the agreement)."""
    if _live_work(session) is not None:
        return False
    if session.get("idle") is True:
        return True
    progress = session.get("progress_at")
    return session.get("quiet_idle") is True and is_int(progress) and now - progress >= CLOSE_AFTER_WORKING


_MOVED = re.compile(r"^(?P<base>.+?)(?:-r(?P<n>\d+))?$")


def _moved_from(older: str, newer: str) -> bool:
    """Is `newer` the branch `older` moved to (`<branch>-r<N>`, a later `N` than `older`'s own suffix)?"""
    old, new = _MOVED.match(older), _MOVED.match(newer)
    if old is None or new is None or new["n"] is None or old["base"] != new["base"]:
        return False
    return int(new["n"]) > (int(old["n"]) if old["n"] is not None else 1)


def _safe_pair(repo_dir: object, branch: object) -> tuple[str, str] | None:
    """The folder and branch as a pair when both are strings that pass `SAFE_ARG`, else None."""
    if isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch):
        return (repo_dir, branch)
    return None


def _launch_sources(x: _Ctx) -> list[tuple[str | None, str | None]]:
    """Every source naming what the chain accepted to launch `split-pr` for this plan: `launched["split-pr"]`, the saved
    split branch, the git-push `split-handoff` record, the handoff file and the manifest lines (the last three read by the
    CLI into `obs["launch_sources"]`)."""
    c, found = x.c, x.obs.get("launch_sources")
    out: list[tuple[str | None, str | None]] = []
    item = c["launched"].get("split-pr") if isinstance(c.get("launched"), dict) else None
    if isinstance(item, dict):
        out.append((item.get("repo_dir"), item.get("branch")))
    if isinstance(c.get("split_branch"), str):
        out.append((None, c["split_branch"]))
    if isinstance(found, dict):
        for key in ("handoff_record", "handoff_file", "manifest"):
            part = found.get(key)
            if isinstance(part, dict):
                out.append((part.get("repo_dir"), part.get("branch")))
    return out


def _push_again_inputs(x: _Ctx) -> tuple[str, str] | None:
    """The folder and branch a `push-again` launches git-push from (Contracts "launch inputs"): the saved `git-push` entry;
    else what the chain accepted to launch the split with, every source naming a value agreeing on it, a split made before
    the handoff lines existed covered by the plan's `branch:` paired with this chain's own `split-pr` record's folder. A
    plan `branch:` that is a later `-r<N>` of the found branch wins (a moved branch). Nothing safe, nothing found, or a
    disagreement: None, and the record reads as the user's."""
    c, found = x.c, x.obs.get("launch_sources")
    plan_branch = found.get("plan_branch") if isinstance(found, dict) and isinstance(found.get("plan_branch"), str) else None
    launched = c.get("launched") if isinstance(c.get("launched"), dict) else {}
    saved = launched.get("git-push")
    if isinstance(saved, dict):
        pair = _safe_pair(saved.get("repo_dir"), saved.get("branch"))
        if pair is None:
            return None
        return (pair[0], plan_branch) if plan_branch and _moved_from(pair[1], plan_branch) \
            and SAFE_ARG.match(plan_branch) else pair
    sources = _launch_sources(x)
    dirs = {d for d, _b in sources if isinstance(d, str)}
    branches = {b for _d, b in sources if isinstance(b, str)}
    if plan_branch is not None and not branches:
        branches = {plan_branch}  # a split made before the handoff lines existed
        own = found.get("split_record_repo_dir") if isinstance(found, dict) else None
        dirs = dirs or ({own} if isinstance(own, str) else set())
    elif plan_branch is not None and branches and all(b == plan_branch or _moved_from(b, plan_branch) for b in branches):
        branches = {plan_branch}  # the branch moved: the older forms do not count as disagreeing
    if len(dirs) != 1 or len(branches) != 1:
        return None
    return _safe_pair(next(iter(dirs)), next(iter(branches)))


def _repair_floor(rec: dict, launched_stage: str) -> dict:
    """The floor a repair launch records: records of `launched_stage` no newer than `rec` are not the user's."""
    return {"stage": launched_stage, "record_id": rec["record_id"], "written_at": rec["written_at"]}


def _repair_gate(x: _Ctx, ready: bool, asking: bool, observation: str) -> bool:
    """May this repair be requested now? An open question holds it untimed; otherwise the hold is timed (`_repair_timer`,
    which asks the user once after NOT_READY_LIMIT) and an old session that is not idle holds it. True: go ahead."""
    if asking and not ready:
        x.c["not_ready_key"] = x.c["not_ready_since"] = None
        x.hold("the session being repaired is not idle", observation)
        return False
    if not _repair_timer(x):
        return False
    if not ready:
        x.hold("the session being repaired is not idle", observation)
        return False
    return True


def _request_repair(x: _Ctx, name: str, stage: str, rec_id: str, session_id: str | None, info: dict,
                    stops: list[str] | None = None) -> None:
    """Ask the launch gate for one repair. A resume is the session's own; a fresh launch carries the saved inputs and the
    old sessions the CLI stops (through the idle guard) before it launches."""
    on_launch = {"repair": 1}
    if name == "finish-own-work":
        x.request("repair-resume", "resume", stage, rec_id, resume={"session_id": session_id, "repair": name},
                  on_launch=on_launch, reuse=True, repair=info)
    else:
        launch_stage = "git-push" if name == "push-again" else stage
        if stops:
            info = {**info, "stop": list(stops)}
        x.request("repair-launch", "launch", launch_stage, rec_id, on_launch=on_launch, reuse=True, repair=info)


def _follow_row(x: _Ctx, pr: int, repo_dir: str, branch: str) -> None:
    """Follow one manifest row's PR as a held repair waits for it: the chain's `pr`, `pr_repo_dir` and `pr_branch` change
    together and the head, the ready and poll keys start over, so the first poll adopts that PR's head."""
    c = x.c
    if c.get("pr") != pr:
        c["round"], c["signature"] = 0, None
    c["pr"], c["pr_head"], c["pr_head_adopt"] = pr, None, False
    c["pr_repo_dir"], c["pr_branch"] = repo_dir, branch
    for key in ("ready_head", "ready_url", "not_ready_key", "not_ready_since", "pr_polled_at", "pr_unavail_since",
                "pr_unavail_alert_at", "stuck_notified", "ready_told_head", "ready_told_at", "ready_quiet", "ready_ci_steps"):
        c[key] = None
    c["link"], c["link_since"], c["split"] = "split-pr", x.now, True


def _pushed_todo(x: _Ctx, merged: list[int]) -> list[dict] | str:
    """The manifest's `pushed` rows whose PR is not in `merged` (a row in `merged` counts as merged whatever it says), or
    why the manifest cannot be trusted (an unreadable manifest, a `pushed` row with no readable PR number)."""
    info = x.obs.get("split_info")
    if not isinstance(info, dict):
        return []
    if info.get("error"):
        return "the split manifest could not be read"
    rows = [r for r in (info.get("rows") or []) if isinstance(r, dict) and r.get("status") == "pushed"]
    if any(not is_int(r.get("pr")) or r["pr"] <= 0 for r in rows):
        return "a pushed part of the split has no readable PR number"
    return [r for r in rows if r["pr"] not in merged]


def _hold_for_pushed(x: _Ctx, rec: dict, caller: str, inputs: tuple[str, str], reason_sha: str, head: str,
                     main_sha: str | None) -> bool:
    """`push-again` while a part of the split is `pushed` with an open PR: nothing is voided until it merges. The repair is
    saved (`held_repair`, nothing charged, no alert) and the chain follows that PR as it follows any part, so the
    conflict fixer and the ready notice apply. True when handled here (held, or the manifest cannot be trusted)."""
    c = x.c
    merged = [c["pr"]] if caller == "split-gap" and is_int(c.get("pr")) else []
    todo = _pushed_todo(x, merged)
    if isinstance(todo, str):
        c["used"][rec["record_id"]] = x.now
        x.needs_user(f"{todo}, so the split cannot be set aside; look at the manifest")
        return True
    if not todo:
        return False
    row = todo[0]
    c["used"][rec["record_id"]] = x.now  # acted on: a resume or another tick never reads this record again
    c["not_ready_key"] = c["not_ready_since"] = None  # a held PR is never timed as a held repair
    c["held_repair"] = {"repair": "push-again", "record_id": rec["record_id"], "written_at": rec["written_at"],
                        "reason_sha": reason_sha, "head": head, "main_sha": main_sha, "pr": row["pr"],
                        "repo_dir": inputs[0], "branch": str(row.get("branch") or inputs[1]), "merged_prs": merged}
    if not SAFE_ARG.match(c["held_repair"]["branch"]):
        del c["held_repair"]
        c["used"].pop(rec["record_id"], None)
        x.needs_user("a pushed part of the split has no usable branch name")
        return True
    _follow_row(x, row["pr"], inputs[0], c["held_repair"]["branch"])
    x.event("repair-held-for-pr", pr=row["pr"], record=rec["record_id"])
    x.set_state("waiting-merge", f"push-again waits for part PR {row['pr']} to merge")
    return True


def _held_merged(x: _Ctx, head: object = None) -> None:
    """The PR a held repair follows merged: it joins `merged_prs`; another `pushed` row not yet merged is followed next,
    else the repair is due (charged when it launches). Never starts `split-pr`. The merged part's worktree is queued
    for removal first: following the next row replaces `pr` and `pr_branch`."""
    c = x.c
    _queue_followed(x, head)
    held = c["held_repair"]
    if is_int(c.get("pr")) and c["pr"] not in held["merged_prs"]:
        held["merged_prs"].append(c["pr"])
    todo = _pushed_todo(x, held["merged_prs"])
    if isinstance(todo, str):
        del c["held_repair"]
        x.needs_user(f"{todo}, so the split cannot be set aside; look at the manifest")
        return
    if todo:
        row = todo[0]
        held["pr"], held["branch"] = row["pr"], str(row.get("branch") or held["branch"])
        _follow_row(x, row["pr"], held["repo_dir"], held["branch"])
        x.event("repair-held-for-pr", pr=row["pr"], record=held["record_id"])
        return
    _take_held(x)


def _take_held(x: _Ctx) -> None:
    """Every part PR the held repair waited for merged: it is admitted now (bounds re-checked), saved as `pending_repair`
    and requested by `_pending_repair`."""
    c = x.c
    held = c.pop("held_repair")
    entry = c.get("repairs", {}).get("split-pr") if isinstance(c.get("repairs"), dict) else None
    if entry is not None and _repair_exhausted(entry, "push-again", held["reason_sha"], held["head"], held["main_sha"]):
        _repair_limit(x, "split-pr", held["record_id"], entry)
        return
    inputs = _push_again_inputs(x)
    if inputs is None:
        x.needs_user("the held repair has no known folder and branch to push again from")
        return
    c["pending_repair"] = {"record_id": held["record_id"], "written_at": held["written_at"],
                           "reason_sha": held["reason_sha"], "head": held["head"], "main_sha": held["main_sha"],
                           "repo_dir": inputs[0], "branch": inputs[1], "since": x.now}
    x.event("repair-held-due", record=held["record_id"])
    _pending_repair(x)


def _repair_admission(x: _Ctx, stage: str, rec: dict, caller: str) -> tuple[str, tuple[str, str] | None] | None:
    """Admission of a stopped record Claude can clear: (repair name, launch folder and branch or None) when the repair may
    be requested, else None (the record reads as the user's; the refusal is logged as a `repair-ignored` event).
    Admission is `_retry_refusal`'s, with one addition: a moved-main `split-pr` record is also read at the split call sites."""
    owner, name = record_owner(rec)
    c = x.c
    if owner != "claude" or rec["evidence"].get("retry") is not None:
        return None
    moved = (stage, name, rec["result"]) == ("split-pr", "push-again", "blocked") and caller in ("split-gap", "split-stop")
    if c["shadow"] or (caller != "running" and not moved):
        x.event("repair-ignored", stage=stage, caller=caller)
        return None
    if not any(s.get("stage") == stage and s.get("session_id") == rec["session_id"] for s in c["sessions"]):
        x.event("repair-ignored", stage=stage, why="session")
        return None
    inputs, problems = _repair_inputs(x, stage, name)
    if problems:
        x.event("repair-ignored", stage=stage, why="inputs")  # the launch folder and branch are not known: the user's
        return None
    return name, inputs


def _repair_inputs(x: _Ctx, stage: str, name: str | None) -> tuple[tuple[str, str] | None, list[str]]:
    """(launch folder and branch, problems) of the repair `name`: a key that launches `git-push` or `split-pr` needs them;
    `finish-own-work` (a resume) and any other key need none."""
    if name == "push-again":
        return _push_again_problems(x)
    if name == "rerun-stage" and stage in ("git-push", "split-pr"):
        return _rerun_stage_problems(x, stage)
    return None, []


def _push_again_problems(x: _Ctx) -> tuple[tuple[str, str] | None, list[str]]:
    """The inputs of a `push-again` (`_push_again_inputs`), or why there are none."""
    inputs = _push_again_inputs(x)
    return inputs, ([] if inputs is not None else ["the folder and branch to push again from are not known"])


def _rerun_stage_problems(x: _Ctx, stage: str) -> tuple[tuple[str, str] | None, list[str]]:
    """The folder and branch the chain launched `stage` with (a `rerun-stage` launches it again), or why there are none."""
    item = x.c["launched"].get(stage) if isinstance(x.c.get("launched"), dict) else None
    if not isinstance(item, dict):
        return None, [f"the chain has no saved launch of {stage}"]
    return (item["repo_dir"], item["branch"]), []


def _try_repair(x: _Ctx, stage: str, rec: dict, caller: str) -> bool:
    """A stopped record the stage said Claude can clear (`record_owner`): ask for the one repair it names. True when the
    record was handled here (a repair requested, held or stopped at its bound); False leaves today's path to the record."""
    admitted = _repair_admission(x, stage, rec, caller)
    if admitted is None:
        return False
    name, launched = admitted
    _request_admitted_repair(x, stage, rec, caller, name, launched)
    return True


def _request_admitted_repair(x: _Ctx, stage: str, rec: dict, caller: str, name: str,
                             launched: tuple[str, str] | None) -> None:
    """The request step of an admitted repair: stop at its bound, hold for a pushed part, wait for the old session(s), or
    ask the launch gate for the repair (`push-again` saves its inputs as `pending_repair` first)."""
    c, evidence = x.c, rec["evidence"]
    reason_sha = hashlib.sha256(str(rec.get("reason", "")).encode()).hexdigest()
    head = evidence.get("head") if isinstance(evidence.get("head"), str) else ""
    main_sha = evidence.get("main_sha") if isinstance(evidence.get("main_sha"), str) else None
    entry = c.get("repairs", {}).get(stage) if isinstance(c.get("repairs"), dict) else None
    if entry is not None and _repair_exhausted(entry, name, reason_sha, head, main_sha):
        _repair_limit(x, stage, rec["record_id"], entry)
        return
    if name == "push-again" and launched is not None \
            and _hold_for_pushed(x, rec, caller, launched, reason_sha, head, main_sha):
        return
    ok, stops = _repair_ready(x, name)
    if not ok:
        return
    info = {"stage": stage, "repair": name, "reason_sha": reason_sha, "head": head, "main_sha": main_sha, "floor": None}
    if name != "finish-own-work":
        info["floor"] = _repair_floor(rec, "git-push" if name == "push-again" else stage)
    if name == "push-again" and launched is not None:
        c["pending_repair"] = {"record_id": rec["record_id"], "written_at": rec["written_at"], "reason_sha": reason_sha,
                               "head": head, "main_sha": main_sha, "repo_dir": launched[0], "branch": launched[1],
                               "since": x.now}
    elif launched is not None:
        info["inputs"] = {"repo_dir": launched[0], "branch": launched[1]}
    x.event("repair-requested", stage=stage, repair=name, record=rec["record_id"])
    _request_repair(x, name, stage, rec["record_id"], rec["session_id"], info, stops)


def _pending_repair(x: _Ctx) -> bool:
    """A `push-again` that was admitted and saved: until it launches, the only launch the chain asks for is git-push from
    its folder and branch, with the repaired record's id as the authorizing id. The `split-pr` record is not judged again.
    A stop raised after it was saved (`needs-user`/`blocked` at or after `since`) keeps the key and launches nothing."""
    c = x.c
    pending = c.get("pending_repair")
    if pending is None or c.get("intent") is not None \
            or c["state"] not in ("running", "waiting-user", "waiting-merge", "needs-user", "blocked"):
        return False
    if c["state"] in ("needs-user", "blocked") and c["state_since"] >= pending["since"]:
        return True
    ok, stops = _repair_ready(x, "push-again")
    if not ok:
        return True
    _request_repair(x, "push-again", "split-pr", pending["record_id"], None, _pending_info(pending), stops)
    return True


def _pending_info(pending: dict) -> dict:
    """The repair info of an admitted `push-again`, from its saved `pending_repair` (one source for the tick and the resume)."""
    return {"stage": "split-pr", "repair": "push-again", "reason_sha": pending["reason_sha"], "head": pending["head"],
            "main_sha": pending["main_sha"],
            "floor": {"stage": "git-push", "record_id": pending["record_id"], "written_at": pending["written_at"]}}


def _refusal_nudge(x: _Ctx, session: dict, kind: object) -> bool:
    """The session said, in its own note (`obs["refusal"]`), that it stopped before it finished. A finished session, or a
    live one that shows idle, is resumed once with the constant prompt; a busy or waiting one is left alone. True when handled."""
    c, note, stage = x.c, x.obs.get("refusal"), x.c["link"]
    sid = stage_session(c, stage)
    if c["shadow"] or stage not in RETRY_STAGES or not isinstance(note, dict) or sid is None \
            or note.get("session_id") != sid or not is_int(note.get("at")):
        return False
    launched_at = max((s["at"] for s in c["sessions"] if s.get("stage") == stage and is_int(s.get("at"))), default=0)
    if note["at"] < launched_at or kind in LOST_KINDS or not session_idle(session, x.now):
        return False
    entry = c.get("repairs", {}).get(stage) if isinstance(c.get("repairs"), dict) else None
    if entry is not None and _repair_exhausted(entry, "finish-own-work", "", "", None):
        _repair_limit(x, stage, f"refusal:{sid}:{note['at']}", entry)
        return True
    if not _repair_gate(x, True, False, "repair-resume"):
        return True
    info = {"stage": stage, "repair": "finish-own-work", "reason_sha": "", "head": "", "main_sha": None, "floor": None}
    x.event("repair-requested", stage=stage, repair="finish-own-work", record=None)
    _request_repair(x, "finish-own-work", stage, f"refusal:{sid}:{note['at']}", sid, info)
    return True


def _not_continuing(x: _Ctx, stage: str, rec: dict, caller: str = "plain") -> None:
    """A valid record that is not a continuing result. `caller` names where it was read: only the running/watching call
    site (`running`) may turn a retryable block into a wait; the default fails closed to a plain stop and alert."""
    x.c.pop("split_hold", None)  # a newer record of the split is taken
    if stage == AFTER_MERGE:
        _after_merge_stop(x, rec)
    elif stage == "pr-review-fixer":
        if _nothing_to_fix(x, rec):
            return
        x.c["used"][rec["record_id"]] = x.now  # acted on: a later round or a resume never reads this stop again
        say = _public(rec.get("reason"), 200) or "no reason given"
        word = "could not finish" if rec["result"] == "blocked" else "needs a decision on"
        text = (f"the fixer {word} PR {x.c.get('pr')} (round {x.c['round']} of {LIMITS['fixer_rounds']}): {say}. "
                f"Nothing more is tried until you decide; run {resume_command(x.c)} to let the chain try again")
        if rec["result"] == "blocked":
            x.set_state("blocked", f"pr-review-fixer reported blocked: {say}", text)
        else:
            x.needs_user(f"pr-review-fixer needs a decision: {say}", text)
    elif (stage, rec["result"]) == ("git-push", "needs-user") and rec["evidence"].get("wait") == "ui-push":
        c = x.c
        if c["state"] == "waiting-ui-push":
            if rec["record_id"] != c["wait_record_id"]:
                c["wait_record_id"], c["wait_after"] = rec["record_id"], rec["written_at"]
                x.event("wait-refreshed", record=rec["record_id"])
            return
        _wait_for_user_push(x, rec, "UI change (or unsure): the push is the user's")
    elif _try_repair(x, stage, rec, caller):
        return
    elif rec["result"] == "blocked":
        if not _blocked_with_cause(x, stage, rec, caller):
            x.set_state("blocked", f"{stage} reported blocked", f"{stage} is blocked{_goes_on(stage)}")
    else:  # needs-user, or ready with open items: the record text may hold a question, so it is not copied out
        x.needs_user(f"{stage} needs a decision", f"{stage} needs you{_goes_on(stage)}")
        cause = rec["evidence"].get("cause")
        if (stage, rec["result"]) == ("git-push", "needs-user") and cause in STOP_CAUSES:
            x.c["stop_cause"] = {"stage": stage, "record_id": rec["record_id"], "cause": cause, "since": x.c["state_since"]}


def _after_merge_stop(x: _Ctx, rec: dict) -> None:
    """The after-merge session stopped for the user (`needs-user`) or failed a check (`blocked`). The record is handled
    (marked used, the user's earlier answer consumed); the notice is built here, never copied from the record's question
    (kept whole in the record and shown by `chain-show`). The stored reasons stay the generic ones `_stopped_by_result`
    and its tests know."""
    c = x.c
    c["used"][rec["record_id"]] = x.now
    state = c.get("after_merge")
    if isinstance(state, dict):
        state.pop("answered_at", None)
    if rec["result"] == "blocked":
        say = _public(rec.get("reason"), 200) or "no reason given"
        x.set_state("blocked", "after-merge reported blocked", after_merge_notice(c, f"an after-merge check failed: {say}"),
                    command=resume_command(c))
        return
    left = rec["evidence"].get("left_items")
    items = f"{left} item(s)" if is_int(left) and left >= 0 else "some items"
    x.needs_user("after-merge needs a decision", after_merge_notice(c, f"{items} after the merge need you"),
                 command=resume_command(c))


def _bad_after_merge(x: _Ctx, why: str) -> None:
    """The after-merge record is stale: a box was ticked or edited after it was written. The user can answer (the chain
    names both commands), and `chain-resume` launches a session that checks again. A stale `blocked` record is a normal
    stop (its failed check is still the news), not an untrusted record. Any other bad verdict goes to `_bad`."""
    c = x.c
    verdict = x.obs.get("records", {}).get(AFTER_MERGE) if isinstance(x.obs.get("records"), dict) else None
    verdict = verdict if isinstance(verdict, dict) else {}
    rec = verdict.get("record")
    mine = {s.get("session_id") for s in c["sessions"] if s.get("stage") == AFTER_MERGE and s.get("session_id")}
    if isinstance(rec, dict) and rec.get("result") == "blocked" and rec.get("stage") == AFTER_MERGE \
            and isinstance(rec.get("record_id"), str) and rec["record_id"] not in c["used"] \
            and isinstance(rec.get("evidence"), dict) and rec.get("session_id") in mine and is_int(rec.get("written_at")):
        _after_merge_stop(x, rec)
        return
    reasons = verdict.get("reasons")
    reason = _public(reasons[0], 120) if isinstance(reasons, list) and reasons and isinstance(reasons[0], str) else why
    x.needs_user(f"after-merge record is stale: {reason}",
                 after_merge_notice(c, f"the after-merge record is out of date ({reason}); a new check goes over the "
                                       "items again"), command=resume_command(c))


def _stopped_by_result(c: dict) -> bool:
    """Did the stage's own result stop this chain (it needs a decision, or reported a failure)? Any other stop (a limit,
    a failed launch, a lost session, a fixer round, a converted shadow chain) needs the user's `chain-resume`."""
    return c["link"] != "pr-review-fixer" and c.get("intent") is None \
        and c.get("reason") in (f"{c['link']} reported blocked", f"{c['link']} needs a decision")


def waiting_session(chain: dict) -> tuple[str, str] | None:
    """The `(stage, full session id)` a chain stopped by its own stage's question is waiting on, or None. Same case as
    `_stopped_by_result` (needs-user or blocked, a review or build stage, the stage's own reason, no pending intent, not
    an after-merge chain) plus a recorded session of that stage. The stage is the one `user_resume` derives."""
    if not isinstance(chain, dict) or chain.get("state") not in ("needs-user", "blocked") \
            or chain.get("intent") is not None or chain.get("after_merge") is not None:
        return None
    stage = chain.get("waiting_link") or chain.get("link")
    if stage not in (FIRST_STAGE, "plan-reviewer", "run-plan") \
            or chain.get("reason") not in (f"{stage} needs a decision", f"{stage} reported blocked"):
        return None
    entries = chain.get("sessions")
    last = next((s for s in reversed(entries if isinstance(entries, list) else [])
                 if isinstance(s, dict) and s.get("stage") == stage and isinstance(s.get("session_id"), str)
                 and s["session_id"]), None)
    return (stage, last["session_id"]) if last else None


def stage_session(chain: dict, stage: str) -> str | None:
    """The full id of the last recorded session of `stage`, or None."""
    entries = chain.get("sessions")
    last = next((s for s in reversed(entries if isinstance(entries, list) else [])
                 if isinstance(s, dict) and s.get("stage") == stage and isinstance(s.get("session_id"), str)
                 and s["session_id"]), None)
    return last["session_id"] if last else None


def recheck_session(chain: object) -> tuple[str, str, str] | None:
    """`(stage, session_id, recheck)` when `chain-resume` continues the stage's own conversation with the re-check prompt,
    else None. Used only by `resume_help` and `user_resume`; `waiting_session` keeps its own meaning (a stage's question).
    A chain with no pending intent that is not an after-merge chain, in exactly three cases:
      (a) `blocked`, reason `<stage> reported blocked`, one of the five retried stages; `recheck` is the cause kept in
          `retry` (kept at the limit and at wait expiry), else `reported blocker`;
      (b) `needs-user` with LOGIN_SESSION or HUNG_SESSION (the stage is the chain's link): `reported blocker`;
      (c) `needs-user` with a valid `launch_recheck` (`since == state_since`) naming this stage and session.
    A stage that asked for a decision, an odd-session stop and every other reason give None."""
    if not isinstance(chain, dict) or chain.get("intent") is not None or chain.get("after_merge") is not None:
        return None
    state, reason = chain.get("state"), chain.get("reason")
    stage = chain.get("waiting_link") or chain.get("link")
    if stage not in RETRY_STAGES:
        return None
    sid = stage_session(chain, stage)
    if sid is None:
        return None
    if state == "blocked" and reason == f"{stage} reported blocked":
        retry = chain.get("retry")
        cause = retry.get("cause") if isinstance(retry, dict) and retry.get("stage") == stage else None
        return stage, sid, cause if cause in RETRY_CAUSES else RECHECK_REPORTED
    if state == "needs-user" and reason in (LOGIN_SESSION, HUNG_SESSION) and stage == chain.get("link"):
        return stage, sid, RECHECK_REPORTED
    found = chain.get("launch_recheck")
    if state == "needs-user" and isinstance(found, dict) and found.get("stage") == stage \
            and found.get("session_id") == sid and found.get("since") == chain.get("state_since") \
            and found.get("recheck") in (*RETRY_CAUSES, RECHECK_REPORTED):
        return stage, sid, found["recheck"]
    return None


def decision_stage(chain: object) -> str | None:
    """The stage of a `needs-user` chain whose own stage asked for a decision (`<stage> needs a decision`): only the user
    answers that, in its chat. None for every other chain."""
    if not isinstance(chain, dict) or chain.get("state") != "needs-user" or chain.get("intent") is not None \
            or chain.get("after_merge") is not None:
        return None
    stage = chain.get("waiting_link") or chain.get("link")
    return stage if stage in RETRY_STAGES and chain.get("reason") == f"{stage} needs a decision" else None


def resume_subject(chain: object) -> str | None:
    """The full session id whose facts decide what `chain-resume` does for this chain (so the status line and the command
    read the same session), or None when no session's facts matter."""
    if not isinstance(chain, dict):
        return None
    retry = chain.get("retry")
    if chain.get("state") == "waiting-retry":
        return retry.get("session_id") if isinstance(retry, dict) and isinstance(retry.get("session_id"), str) else None
    found = recheck_session(chain)
    if found is not None:
        return found[1]
    stage = decision_stage(chain)
    return stage_session(chain, stage) if stage else None


OPEN_MODES = ("continue", "working", "waiting", "terminal", "live-work")


def _open_session(mode: str, facts: object) -> bool:
    """A session that may still be open: any open mode, or a listed session whose state could not be read (it is not
    known to be gone, so a decision it asked for is never answered by a fresh session beside it)."""
    return mode in OPEN_MODES or (mode == "unread" and isinstance(facts, dict) and facts.get("listed") is True
                                  and facts.get("entry_kind") is not None)  # a missing entry keeps today's path


def session_mode(facts: object) -> str:
    """What a session's facts (`session_facts` of the CLI) allow, as one word. `continue`: open, idle, no live background
    work (`found` True and `live` 0; `found` None is never idle); `reopen`: ended, its conversation found; `gone`: ended,
    the conversation not found or not checked; `working`, `waiting` (a question), `terminal` (open in a terminal),
    `live-work` (idle but its background job is live); `unread`: nothing can be said (fails closed)."""
    if not isinstance(facts, dict) or facts.get("listed") is not True:
        return "unread"
    gone = facts.get("session_gone")
    if gone is True:
        conversation = facts.get("conversation")
        return "reopen" if isinstance(conversation, dict) and conversation.get("found") is True else "gone"
    if gone is not False:
        return "unread"
    if facts.get("entry_kind") == "interactive":
        return "terminal"
    kind = facts.get("kind")
    if kind == "busy":
        return "working"
    if kind == "waiting":
        return "waiting"
    background = facts.get("background") if isinstance(facts.get("background"), dict) else {}
    if kind == "unknown" and not facts.get("why") and facts.get("entry_kind") == "background" \
            and facts.get("status") == "idle" \
            and background.get("found") is True and is_int(background.get("live")) and background["live"] >= 0:
        return "continue" if background["live"] == 0 else "live-work"
    return "unread"


def _no_resume_reason(mode: str, named: str | None) -> str:
    """What the user does instead, for a stop `chain-resume` would not act on (`next:` and the refusal share the mode)."""
    if mode in ("live-work", "gone", "unread") and named is not None:
        return named
    return {"working": "wait: it is working", "waiting": "answer it in its chat", "terminal": "continue it in your terminal",
            "live-work": "wait: its background job is still running",
            "gone": "its conversation could not be reopened; check it yourself"}.get(
                mode, "wait: the session could not be read just now")


def resume_help(chain: object, facts: object) -> tuple[str, str]:
    """What `chain-resume` does for this chain given its session's facts, and the line to show when it does nothing:
    `("continue"|"reopen"|"fresh"|"none", reason)`. `continue` stops and resumes the open idle session, `reopen` resumes the
    ended conversation, `fresh` is the old launch path (`_prereq`), `none` acts on nothing. The one predicate behind
    `user_resume` and the `next:` line, so they cannot disagree."""
    if not isinstance(chain, dict):
        return "none", "-"
    mode = session_mode(facts)
    if chain.get("state") == "waiting-retry":
        return (mode, "") if mode in ("continue", "reopen") else ("none", _no_resume_reason(mode, None))
    found, named = recheck_session(chain), named_stop_line(chain)
    if found is None:
        if named is not None:
            return "none", named
        if decision_stage(chain) is None or fresh_push_cause(chain) is not None:
            return "fresh", ""  # a push stop that named its cause starts a fresh push, whatever its session is doing
        if _open_session(mode, facts):
            return "none", "answer it in its chat"
        return ("reopen", "") if mode == "reopen" and waiting_session(chain) is not None else ("fresh", "")
    if mode in ("continue", "reopen"):
        return mode, ""
    if mode == "gone" and named is None:
        return "fresh", ""
    return "none", _no_resume_reason(mode, named)


def _stopped(x: _Ctx) -> None:
    """`needs-user` or `blocked` after a stage's own result: when the user settled it and the same stage then left a
    clean result, the chain moves on by itself. Anything else leaves the chain exactly as it is.

    A new session starts only after a review or a build that finished in the chain's own session: a stage the user ran
    in a session of their own may be carried on there by hand. Results that start nothing count from any session."""
    c = x.c
    if not _stopped_by_result(c) or x.clock_back:
        return
    if not c["shadow"] and (x.obs.get("mode") != "live" or x.obs.get("off") is not False
                            or x.config.get("valid") is not True):
        return
    stage = c["link"]
    kind, rec, _why = _verdict(x, stage, any_session=True, since=c["state_since"] + 1)  # strictly after the stop
    if kind != "current" or rec is None or rec["record_id"] in c["used"]:
        return
    own = any(s.get("stage") == stage and s.get("session_id") == rec["session_id"] for s in c["sessions"])
    trial = _Ctx(c, x.obs, x.now, x.config)  # decided on a copy: a launch that is held or not allowed changes nothing
    trial.c["state"] = "running"
    trial.event("stop-cleared", stage=stage, record=rec["record_id"], result=rec["result"])
    _advance(trial, stage, rec, "record-ready-after-stop")
    starts = bool(trial.d.launches) or trial.c["state"] == "waiting-capacity"
    if trial.d.held or (starts and not (own and stage in (FIRST_STAGE, "plan-reviewer", "run-plan"))):
        return
    trial.c["resume_to"] = None
    x.c, x.d = trial.c, trial.d


def _split_stop_records(x: _Ctx) -> bool:
    """A chain stopped at a split (another session pushed the next part, or the split's own result stopped it) keeps
    watching the split session's later records. True when the chain is such a stop, so `_stopped` is not asked about it.

    Only a current, unused record of a split-pr session of this chain, not older than the split's own floor (the
    `split_gap_record` rule) is taken: `waiting-merge` for a part not yet merged follows that PR, `split-complete` goes
    to the after-merge checks (which may launch from this stop), `blocked`/`needs-user` is today's stop for that result.
    Everything else (another session, used, old, malformed, unreadable) leaves the chain exactly as it is, with no alert.
    A launch that is held (kill switch, observe mode, invalid config, usage hold) leaves the stop and the record alone."""
    c = x.c
    if not split_stop(c):
        return False
    if x.clock_back or (not c["shadow"] and (x.obs.get("mode") != "live" or x.obs.get("off") is not False
                                              or x.config.get("valid") is not True)):
        return True
    pending = split_pending_of(c)
    floor = pending["since"] if pending is not None else c["link_since"]
    kind, rec, _why = _verdict(x, "split-pr", any_session=True, since=floor)
    if kind not in ("current", "notcont") or rec is None \
            or not split_gap_record(c, x.obs["records"]["split-pr"], c.get("pr"), floor):
        return True
    if kind == "notcont" and rec["written_at"] <= c["state_since"]:
        return True  # the record that caused this very stop (or an older one) is not a later result
    trial = _Ctx(c, x.obs, x.now, x.config)  # decided on a copy: a launch that is held changes nothing
    trial.c["state"] = "running"
    trial.event("stop-cleared", record=rec["record_id"], result=rec["result"])
    if kind == "current":
        _advance(trial, "split-pr", rec, "record-ready-after-stop")
    else:
        trial.c["used"][rec["record_id"]] = x.now  # acted on: a resume never reads this stop again
        _not_continuing(trial, "split-pr", rec, "split-stop")
    if trial.d.held:
        return True
    if isinstance(trial.c.get("intent"), dict):
        trial.c["intent"]["from_resume_to"] = c.get("resume_to")  # a launch called off puts the stop's way back
    trial.c.pop("split_pending", None)
    trial.c["not_ready_key"] = trial.c["not_ready_since"] = None
    trial.c["resume_to"] = None
    x.c, x.d = trial.c, trial.d
    return True


def _bad(x: _Ctx, why: str) -> None:
    x.needs_user(why, f"a result record could not be trusted ({why})")


def _odd_may_pass(x: _Ctx, session: dict) -> bool:
    """Is an unrecognised reading still too fresh to stop for, or the session (or a test run of its repo) still active?"""
    since, progress = session.get("since"), session.get("progress_at")
    if not is_int(since):
        return False
    return x.elapsed(since) < ODD_GRACE or (is_int(progress) and x.elapsed(progress) < ODD_GRACE)


def _live_work(session: dict) -> dict | None:
    """The session's own background work when the watcher read it and some is live, else None (unread counts as none)."""
    background = session.get("background")
    if isinstance(background, dict) and is_int(background.get("live")) and background["live"] > 0:
        return background
    return None


def _work_silence(x: _Ctx, session: dict, background: dict) -> int | None:
    """Seconds since the last sign of life of an idle session that has live background work: the newer of its last
    transcript/subagent progress and the start of its oldest job (`oldest_at` alone when progress is unknown). None when
    neither is known."""
    stamps = [v for v in (session.get("progress_at"), background.get("oldest_at")) if is_int(v)]
    return x.elapsed(max(stamps)) if stamps else None


def _idle_work(x: _Ctx, session: dict) -> tuple[dict, int] | None:
    """(background, silent seconds) of an idle session with live background work whose silence is known, else None."""
    background = _live_work(session)
    silent = _work_silence(x, session, background) if background is not None else None
    return (background, silent) if background is not None and silent is not None else None


def _job_kinds(background: dict) -> str:
    kinds = background.get("kinds")
    names = [k for k in kinds if isinstance(k, str)] if isinstance(kinds, list) else []
    return ", ".join(dict.fromkeys(names)) or "unknown"


def _login_stop(x: _Ctx, session: dict) -> None:
    """An idle session whose last turn died on an expired login: after ODD_GRACE, one named stop (the login wins over
    any background work it still lists)."""
    if _odd_may_pass(x, session):
        return
    background = session.get("background")
    x.event("session-login-expired", live=background.get("live") if isinstance(background, dict) else None,
            progress_at=session.get("progress_at"))
    x.needs_user(LOGIN_SESSION, f"the {x.c['link']} session's login expired; run /login in it")


def _background_wait(x: _Ctx, background: dict, silent: int) -> None:
    """An idle session with live background work of its own counts as working until BACKGROUND_HUNG of silence; after
    that it is one named stop. Nothing is resumed or launched either way."""
    c = x.c
    kinds = _job_kinds(background)
    if silent < BACKGROUND_HUNG:
        marker = "background-wait"
        if c.get("last_hold") != marker:  # logged once per spell, not on every tick
            c["last_hold"] = marker
            x.event("session-background-wait", live=background.get("live"), kinds=kinds, silent_seconds=silent)
        return
    x.event("session-background-hung", live=background.get("live"), kinds=kinds, silent_seconds=silent)
    x.needs_user(HUNG_SESSION, f"the {c['link']} session waited more than {BACKGROUND_HUNG // 60} minutes on its own "
                               f"background job ({kinds}); check the job or cancel the chain")


def _named_stop_over(x: _Ctx, session: object, reason: str) -> bool:
    """A chain stopped as LOGIN_SESSION or HUNG_SESSION goes back to running only on a clear condition that cannot
    re-raise the same stop at once (the two stops have distinct, non-overlapping clears), or when the stage's own session
    left its result after the stop. Nothing is launched here; no message is sent."""
    c = x.c
    if c.get("intent") is not None or x.clock_back:
        return False
    kind, rec, _why = _verdict(x, c["link"], since=c["state_since"] + 1)  # the stage's own session, strictly after the stop
    if kind == "current" and rec is not None and rec["record_id"] not in c["used"]:
        return _clear_named_stop(x, "own record", record=rec["record_id"])
    if not isinstance(session, dict):
        return False
    seen = session.get("kind")
    if seen in ("busy", "waiting", "finished"):
        if reason == LOGIN_SESSION and session.get("login_expired") is True:
            return False
        return _clear_named_stop(x, f"session reads {seen}")
    if reason == HUNG_SESSION:
        progress = session.get("progress_at")
        if is_int(progress) and progress > c["state_since"]:
            return _clear_named_stop(x, "newer progress", progress_at=progress)
        return False
    idle = _idle_work(x, session)
    if seen == "unknown" and session.get("login_expired") is False and idle is not None and idle[1] < BACKGROUND_HUNG:
        return _clear_named_stop(x, "login works and its background job is live", live=idle[0].get("live"))
    return False


def _clear_named_stop(x: _Ctx, why: str, **inputs: object) -> bool:
    x.event("stop-cleared", why=why, **inputs)
    x.c["resume_to"] = None
    x.set_state("running", "the session can be read again")
    return True


def named_stop_line(chain: dict) -> str | None:
    """What the user does for a LOGIN_SESSION / HUNG_SESSION stop, else None. The one wording `next_action` and the
    refusal of `chain-resume` share."""
    reason = chain.get("reason")
    if reason not in (LOGIN_SESSION, HUNG_SESSION):
        return None
    sid = _last_session_id(chain)
    short = _public(sid[:8], 8) if sid else "?"
    if reason == LOGIN_SESSION:
        return f"run /login in session {short}"
    return f"check its background job in session {short}, or make chain-cancel PLAN={chain['repo']}/{chain['plan']}"


USER_RETURN_REASON = "the user answered in the stage's own session"


def _stop_record(x: _Ctx, stage: str) -> dict | None:
    """The `blocked` or `needs-user` record that stopped this chain, when the chain's own newest session of `stage` wrote it
    (never another session's, never an older link's). Unlike `_verdict` it is still returned once the record is `used`."""
    c = x.c
    records = x.obs.get("records")
    verdict = records.get(stage) if isinstance(records, dict) else None
    rec = verdict.get("record") if isinstance(verdict, dict) else None
    if not isinstance(verdict, dict) or verdict.get("status") != "not-continuing" or verdict.get("exit") != 1 \
            or not isinstance(rec, dict) or rec.get("stage") != stage or rec.get("result") not in ("blocked", "needs-user") \
            or not is_int(rec.get("written_at")) or not isinstance(rec.get("record_id"), str) \
            or not isinstance(rec.get("session_id"), str) or not rec["session_id"] \
            or not isinstance(rec.get("evidence"), dict):
        return None
    if rec["written_at"] < c["link_since"] - LIVE_SLACK or rec["written_at"] > x.now + FUTURE_SLACK \
            or rec["session_id"] != stage_session(c, stage):
        return None
    return rec


def return_candidate(chain: object) -> bool:
    """Can this chain's stop be settled by the user in the stage's own chat? Only a stop the stage's own result made (same
    case as `_stopped_by_result`), on a live chain's link that is not a split, a fixer round or the after-merge checks (those
    sessions are over once they stop): the cheap test before anyone reads a conversation file."""
    return isinstance(chain, dict) and chain.get("state") in ("needs-user", "blocked") and chain.get("shadow") is False \
        and chain.get("link") not in ("pr-review-fixer", AFTER_MERGE) and chain.get("after_merge") is None \
        and chain.get("intent") is None and not split_stop(chain) and _stopped_by_result(chain)


def _user_return(x: _Ctx) -> bool:
    """The one place a stopped chain goes back to `running` after the user answered in the stage's own session. Used by the
    tick (`_dispatch`) and by `stage-chain.sh policy` (`user_return`), so they cannot disagree.

    All of these hold: the chain is live (not observe mode, not off, a valid config, the clock sane) and `return_candidate`;
    the stop's record came from the chain's own newest session of the link; `obs["user_turn"]` names that session and
    record and a user turn after the record's `written_at`; and that session is observed busy now. The record is then
    superseded (marked used with its re-check pending, as `recheck_stage` keeps a used record as history), so `_verdict`
    never stops the chain on it again, and what is needed to put the stop back is saved in `returned`."""
    c = x.c
    if x.clock_back or not return_candidate(c) or x.obs.get("mode") != "live" or x.obs.get("off") is not False \
            or x.config.get("valid") is not True:
        return False
    stage = c["link"]
    rec = _stop_record(x, stage)
    turn = x.obs.get("user_turn")
    session = x.obs.get("session")
    if rec is None or not isinstance(turn, dict) or turn.get("session_id") != rec["session_id"] \
            or turn.get("record_id") != rec["record_id"] or not is_int(turn.get("at")) or turn["at"] <= rec["written_at"] \
            or turn["at"] > x.now + FUTURE_SLACK:
        return False
    if not isinstance(session, dict) or session.get("kind") != "busy" or session.get("quiet_idle") is True:
        return False
    cause = rec["evidence"].get("cause")
    retry = c.get("retry")
    if not isinstance(cause, str) and isinstance(retry, dict) and isinstance(retry.get("cause"), str):
        cause = retry["cause"]
    c["returned"] = {"stage": stage, "record_id": rec["record_id"], "state": c["state"], "reason": c["reason"],
                     "state_since": c["state_since"], "at": x.now, "cause": cause if isinstance(cause, str) else None,
                     "was_used": rec["record_id"] in c["used"],
                     "recheck_before": c["recheck_stage"] if isinstance(c.get("recheck_stage"), str) else None}
    c["used"][rec["record_id"]] = x.now
    c["recheck_stage"] = stage
    x.event("returned-to-running", stage=stage, record=rec["record_id"], turn_at=turn["at"])
    x.set_state("running", USER_RETURN_REASON)
    return True


def user_return(chain: object, obs: object, now: int, config: object) -> Decision | None:
    """`stage-chain.sh policy` for a stopped chain: the same return the tick makes, or None when the chain does not return.
    The caller saves `decision.chain` under the store lock before it grants anything."""
    if not isinstance(chain, dict) or chain_problems(chain) or not is_int(now):
        return None
    x = _Ctx(chain, obs, now, config)
    try:
        return _done(x) if _user_return(x) else None
    except Exception:  # noqa: BLE001 - a crash must never read as a grant
        return None


def _return_stop_back(x: _Ctx) -> bool:
    """A returned session that went idle and left no newer record: the chain is exactly as it was stopped (state, reason,
    time, the record's cause, and the used and re-check marks), with no alert. True when it did. Reached only when the
    stage's record verdict is `missing` (a newer record, good or bad, is read by `_watching` first)."""
    c = x.c
    found = c.get("returned")
    session = x.obs.get("session")
    if not isinstance(found, dict) or returned_problems(found) or found["stage"] != c["link"] \
            or not isinstance(session, dict) or x.clock_back:
        return False
    if session.get("kind") == "finished":
        quiet = x.elapsed(session.get("finished_at")) >= RECORD_GRACE
    else:
        progress = session.get("progress_at")
        quiet = session.get("kind") in ("unknown", "busy") and session_idle(session, x.now) and is_int(progress) \
            and x.elapsed(progress) >= RECORD_GRACE
    if not quiet or x.elapsed(found["at"]) < RECORD_GRACE:
        return False
    if found["was_used"]:
        c["used"].setdefault(found["record_id"], found["at"])
    else:
        c["used"].pop(found["record_id"], None)
    if found["recheck_before"] is None:
        c.pop("recheck_stage", None)
    else:
        c["recheck_stage"] = found["recheck_before"]
    c["state"], c["reason"], c["state_since"] = found["state"], found["reason"], found["state_since"]
    del c["returned"]
    x.event("returned-stop-restored", stage=found["stage"], record=found["record_id"], cause=found["cause"])
    return True


def _odd_stop_over(x: _Ctx) -> bool:
    """A chain stopped only because its session could not be read, or over a split part that turned out to be merged
    already, goes back to watching once the session is readable. Nothing is launched here."""
    session, reason, records = x.obs.get("session"), str(x.c.get("reason") or ""), x.obs.get("records")
    if reason in (LOGIN_SESSION, HUNG_SESSION):
        return _named_stop_over(x, session, reason)
    verdict = records.get("split-pr") if isinstance(records, dict) else None
    merged = reason == STALE_SPLIT and x.c["link"] == "split-pr" and isinstance(verdict, dict) \
        and verdict.get("status") in ("current", "not-continuing")  # a merged part's record is current now
    if not (merged or reason.startswith(ODD_SESSION)) or x.c.get("intent") is not None or x.clock_back \
            or not isinstance(session, dict) or session.get("kind") not in ("busy", "waiting", "finished"):
        return False
    x.c["resume_to"] = None
    x.set_state("running", "the session can be read again")
    return True


def _watch_session(x: _Ctx) -> None:
    """Watching state, no usable record yet: classify the session."""
    c = x.c
    session = x.obs.get("session")
    if not isinstance(session, dict):
        return  # nothing observed: wait
    kind = session.get("kind")
    last = max((s["at"] for s in c["sessions"] if s.get("stage") == c["link"] and is_int(s.get("at"))), default=None)
    for key in ("lost_at", "finished_at"):
        seen = session.get(key)
        if kind in (*LOST_KINDS, "finished") and last is not None and is_int(seen) and seen <= last:
            return  # that loss belongs to a session older than the latest launch or resume: wait for a fresh view
    intent = c.get("park_intent")
    if isinstance(intent, dict):  # a park was decided: did the stop land, or did the session carry on?
        if kind in ("stopped-user", "stopped-unclear") and intent.get("session_id") == _last_session_id(c):
            _finish_park(x, raced=True)  # the process ended between the stop and the save: how it went is unknown
            return
        if kind in ("busy", "waiting"):
            c["park_intent"] = None
            x.event("park-called-off", why="the session is still running")
    if kind in ("busy", "waiting"):
        c.pop("usage_released", None)  # the session is alive: no resume is owed
    if c["state"] != "usage-limited" and c["sessions"] and any(k in c for k in USAGE_WEEK_KEYS):
        resumed = c["sessions"][-1]  # real work after a usage resume ends the run of limits (and its week)
        if resumed.get("kind") == "resume" and resumed.get("usage") is True and _reply_after(_last_reply(session), resumed.get("at")):
            _clear_week(c)
    if kind not in ("stopped-user", "stopped-unclear") and c.get("park_intent") is None and _limit_seen(x, session):
        return  # a usage limit is read before every kind branch: the session is listed busy, idle, finished or lost alike
    if _refusal_nudge(x, session, kind):  # ranked before the no-record alert below: the session said it stopped early
        return
    if kind == "busy":
        if c["state"] == "waiting-user":
            x.set_state("running", "session is busy again")
        _stall_check(x, session)
    elif kind == "waiting":
        if c["state"] != "waiting-user":
            c["wait_since"] = c["wait_seen_at"] = x.now
            x.set_state("waiting-user", "a question is waiting", "a session is waiting for your answer")
        else:
            _maybe_park(x, session)
    elif kind == "finished":
        if x.elapsed(session.get("finished_at")) >= RECORD_GRACE:
            x.needs_user("no result record 5 minutes after the session finished",
                         "a session finished without leaving a result" + _named_session(c))
    elif kind in LOST_KINDS:
        _resume_lost(x, session, kind)
    elif kind == "stopped-user":
        x.needs_user("the session was stopped", "a session was stopped")
    elif kind == "stopped-unclear":
        x.needs_user("the session is stopped, and a reboot happened since it was last seen running: it cannot be told "
                     "whether you stopped it or the reboot did, so it is not resumed", "a session is stopped")
    elif kind == "unknown" and isinstance(session.get("why"), str) and session["why"]:
        x.needs_user(f"the session cannot be confirmed: {session['why']}"[:MAX_TEXT],
                     "a session cannot be confirmed as still running")
    elif kind == "unknown" and session.get("login_expired") is True:
        _login_stop(x, session)
    elif kind == "unknown" and (idle := _idle_work(x, session)) is not None:
        _background_wait(x, *idle)
    elif kind == "unknown" and _odd_may_pass(x, session):
        return
    else:
        labels = session.get("labels")
        x.needs_user(f"{ODD_SESSION} ({labels})" if isinstance(labels, str) else ODD_SESSION,
                     "a session is in a state I do not recognise")


def _named_session(c: dict) -> str:
    """` (session <name> <short id>)` for a plan-creator stop: it can end before the plan file exists, so no record is
    written and the user needs the session to open. Other stages keep their text."""
    if c["link"] != FIRST_STAGE:
        return ""
    last = next((s for s in reversed(c["sessions"]) if s.get("stage") == FIRST_STAGE), None)
    if last is None:
        return ""
    short = last.get("short_id") or (last.get("session_id") or "")[:8]
    return f" (session {_public(last.get('name'), 80)} {_public(short, 8)})".replace("  ", " ").replace(" )", ")")


def _last_session_id(c: dict) -> str | None:
    last = next((s for s in reversed(c["sessions"]) if s.get("stage") == c["link"] and s.get("session_id")), None)
    return last["session_id"] if last else None


def _stall_check(x: _Ctx, session: dict) -> None:
    """A busy session with no sign of life (transcript, subagent files, hostq output) for STALL_AFTER: tell the user
    once per quiet spell. It is never stopped or resumed: a long tool call writes nothing and is not a fault."""
    c = x.c
    progress = session.get("progress_at")
    if not is_int(progress) or x.elapsed(progress) < STALL_AFTER or c.get("stall_notified_for") == progress:
        return
    quiet = x.elapsed(progress)
    c["stall_notified_for"] = progress
    x.event("stalled", quiet_seconds=quiet)
    x.alert("info", f"the {c['link']} session shows no activity for {quiet // 60} minutes; it is left running")


def _restart_wait_clock(x: _Ctx, why: str) -> None:
    x.c["wait_since"] = x.c["wait_seen_at"] = x.now
    x.event("wait-clock-restarted", why=why)


def _maybe_park(x: _Ctx, session: dict) -> None:
    """A question that has waited PARK_AFTER with no sign of life at all is parked: the session is stopped and the
    conversation kept. The machine only decides; the CLI re-checks everything right before the stop. The clock is
    `wait_since`: any activity moves it forward, a gap between two looks (watcher off, host asleep) or a clock that
    went backwards restarts it, and an unknown activity time never parks."""
    c = x.c
    since, seen = c.get("wait_since"), c.get("wait_seen_at")
    if not is_int(since) or not is_int(seen):
        c["wait_since"] = c["wait_seen_at"] = x.now
        return
    if x.clock_back or x.now < seen:
        _restart_wait_clock(x, "the clock went backwards")
        return
    if x.now - seen > WAIT_GAP:
        _restart_wait_clock(x, "the watcher did not look for a while")
        return
    c["wait_seen_at"] = x.now
    progress = session.get("progress_at")
    if not is_int(progress):
        return
    c["wait_since"] = since = max(since, min(progress, x.now))  # activity (a second question, a subagent) restarts it
    sid = _last_session_id(c)
    if x.now - since < x.park_after() or sid is None or c["shadow"]:
        return
    if x.obs.get("mode") != "live":
        x.hold("mode is observe", "park", would="park")
    elif x.obs.get("off") is not False:
        x.hold("kill switch is on or unreadable", "park", would="park")
    elif x.config.get("valid") is not True:
        x.hold("config is corrupt", "park", would="park")
    elif is_int(c.get("park_try_at")) and x.elapsed(c["park_try_at"]) < PARK_RETRY:
        return
    else:
        c["park_try_at"] = x.now
        c["park_intent"] = {"session_id": sid, "at": x.now}  # on disk before the stop: a crash cannot lose the decision
        x.d.actions.append({"type": "park", "chain": c["chain_id"], "session_id": sid, "progress_at": progress})
        x.event("park-decided", waited=x.now - since)


def _finish_park(x: _Ctx, raced: bool) -> None:
    c = x.c
    intent = c.get("park_intent")
    c["parked_session"] = (intent.get("session_id") if isinstance(intent, dict) else None) or _last_session_id(c)
    c["parked_at"], c["park_intent"], c["park_raced"] = x.now, None, bool(raced)
    waited = duration_words(x.park_after())
    text = (f"no answer for {waited}: the session was stopped and its conversation kept; "
            f"{resume_command(x.c)} resumes it and it asks the question again")
    if raced:
        text += ". It was stopped just as activity showed up: if you answered, check the conversation first"
    x.set_state("parked", text, f"was parked after {waited} with no answer; run {resume_command(x.c)} to ask the question again")


def park_done(chain: dict, now: int, raced: bool, config: dict | None = None) -> Decision:
    """The stop landed: the chain is parked. `raced` means activity showed up around the stop. `config` only gives the
    parking wait the message names."""
    x = _Ctx(chain, {}, now, config or {})
    _finish_park(x, raced)
    x.d.events.append({"ts": now, "chain": chain["chain_id"], "event": "parked", "raced": bool(raced)})
    return _done(x)


def park_called_off(chain: dict, why: str, now: int, restart_clock: bool) -> dict:
    """The park was called off before the stop (a re-check failed): the chain stays `waiting-user`. When the cause
    was activity the wait clock restarts; otherwise it is tried again after PARK_RETRY."""
    c = copy.deepcopy(chain)
    c["park_intent"] = None
    if restart_clock:
        c["wait_since"] = c["wait_seen_at"] = now
    c["reason"] = f"park called off: {why}"[:MAX_TEXT] if c["state"] == "waiting-user" else c["reason"]
    c["updated_at"] = max(now, c["updated_at"])
    return c


def _transcript_ok(x: _Ctx, session: dict, stage: str, released: bool = False) -> bool:
    """False when the chain was handed to the user or held. A lost session whose conversation is gone, unreadable or
    ends in an error is never resumed blindly. A missing `transcript` means the caller did not look (the CLI always
    does). Only the entry's type and error are ever kept; a usage limit has no known marker, so unless a reset time
    is readable the chain goes to the user."""
    c = x.c
    tr = session.get("transcript")
    if tr is None:
        return True
    if not isinstance(tr, dict) or tr.get("found") is None:
        x.needs_user("the session's conversation could not be read, so it is not resumed",
                     "a session was lost and its conversation cannot be read")
        return False
    if tr["found"] is not True:
        x.needs_user(f"the conversation is gone; run {stage_command(c, stage)} yourself",
                     "a session was lost and its conversation is gone")
        return False
    last = tr.get("last")
    if isinstance(last, dict) and last.get("error"):
        entry_type, error = str(last.get("type"))[:40], str(last["error"])[:80]
        x.event("crash-last-entry", last_type=entry_type, last_error=error)
        if isinstance(last.get("limit"), dict):
            return True  # a usage limit: `_watch_session` read it first (a handled entry is the limit that was waited out)
        x.needs_user(f"the session ended with an error ({entry_type}: {error}); whether it is a usage limit and "
                     "when it resets cannot be read, so it is not retried",
                     "a session ended with an error and is not retried")
        return False
    return True


def _limit_seen(x: _Ctx, session: dict) -> bool:
    """The session's transcript ends in a usage limit this chain has not handled yet: the chain waits for its reset
    (`usage-limited`); however often it comes, a limit alone never stops the chain (the week keys `usage_since`,
    `usage_quick_hits` and `usage_not_before` pace it). A limit not newer than `usage_handled_at` is the one already
    waited out and is ignored; an entry with no time is handled once. True when the chain was moved."""
    c = x.c
    tr = session.get("transcript")
    last = tr.get("last") if isinstance(tr, dict) else None
    limit = last.get("limit") if isinstance(last, dict) else None
    if not isinstance(limit, dict):
        return False
    hit, handled = limit.get("hit_at"), c.get("usage_handled_at")
    if is_int(hit):
        if is_int(handled) and hit <= handled:
            return False
    elif c.get("usage_none_handled") is True:
        return False
    stamp = hit if is_int(hit) else x.now
    c["usage_handled_at"] = stamp
    if not is_int(hit):
        c["usage_none_handled"] = True
    stage = c["link"]
    reset = limit.get("reset_at")
    reset = reset if is_int(reset) else None  # an unreadable reset holds all the same: the prober tries at the early or late pace
    probe = c.pop("usage_probe", None)
    open_probe = isinstance(probe, dict) and "result" not in probe  # an answered marker is not a probe's limit
    reply = tr.get("last_reply_at") if isinstance(tr, dict) else None
    since = usage_since_of(c, x.now)  # read before `usage_hit_at` is overwritten below
    c.pop("usage_holds", None)  # the old 3-a-day count is gone: a limit alone never stops a chain
    if open_probe and not _reply_after(reply, probe.get("at")):
        c["usage_since"] = since  # a failed probe's limit is neither quick nor a new run
    elif _quick_hit(c, reply):
        c["usage_quick_hits"] = hits = (c["usage_quick_hits"] if is_int(c.get("usage_quick_hits")) else 0) + 1
        c["usage_since"] = since
        c["usage_not_before"] = stamp + (USAGE_QUICK_FIRST if hits == 1 else USAGE_QUICK_LATER)
    else:  # real work came first: a new run of limits, a new week
        c["usage_quick_hits"] = 0
        c.pop("usage_not_before", None)
        c["usage_since"] = stamp
    c["held_state"] = c["state"] if c["state"] in ("starting", "running") else "running"
    c["usage_reset_at"], c["usage_hit_at"] = reset, stamp
    c["usage_rate_type"] = limit.get("rate_type") if isinstance(limit.get("rate_type"), str) else None
    taken = x.obs.get("usage_slots_taken")
    c["usage_release_at"] = reset + USAGE_HOLD + (taken if is_int(taken) and taken > 0 else 0) * USAGE_SPREAD \
        if reset is not None else None
    c.pop("last_hold", None)  # an old "no capacity" marker must not read as this hold's release waiting for room
    x.event("usage-limit-read", stage=stage, reset_at=reset, rate_type=c["usage_rate_type"], source=limit.get("source"),
            probe=open_probe)
    x.set_state("usage-limited", "the usage limit was hit; the chain waits for its reset")
    return True  # the one message about it is the episode's (`register_usage`), never one per chain


def _reply_after(reply: object, at: object) -> bool:
    """A real reply later than `at`."""
    return is_int(reply) and is_int(at) and reply > at


def _quick_hit(c: dict, reply: object) -> bool:
    """A limit read with no real reply since the chain's last usage resume (only a marked usage resume counts: crash,
    repair and re-check resumes never make a hit quick)."""
    last = c["sessions"][-1] if c["sessions"] else None
    if not isinstance(last, dict) or last.get("kind") != "resume" or last.get("usage") is not True \
            or last.get("stage") != c["link"] or not is_int(last.get("at")):
        return False
    return not is_int(reply) or reply <= last["at"]


def usage_since_of(chain: dict, now: int) -> int:
    """First stop of the chain's current run of limits: `usage_since`, else `usage_hit_at`, else `now` (a chain held
    before `usage_since` existed stays readable)."""
    for key in ("usage_since", "usage_hit_at"):
        if is_int(chain.get(key)):
            return chain[key]
    return now


def usage_week_end(chain: dict, now: int) -> int:
    """When trying ends for this chain: a week from its first stop, and never before a known reset plus the hold and the
    longest probe gap. Derived on every read, never stored. It reads the reset, not `usage_release_at` (renewed slots
    would push the end forward for ever)."""
    end = usage_since_of(chain, now) + USAGE_WEEK
    reset = chain.get("usage_reset_at")
    return max(end, reset + USAGE_HOLD + USAGE_PROBE_LATE) if is_int(reset) else end


def _usage_stop(x: _Ctx, reason: str, public: str) -> None:
    """A usage stop for the user: it remembers the stage and session, so `chain-resume` continues that conversation."""
    c = x.c
    sid = stage_session(c, c["link"])
    for key in USAGE_RELEASE_KEYS:
        c.pop(key, None)
    if sid is not None:
        c["usage_cause"] = {"stage": c["link"], "session_id": sid, "at": x.now}
    x.needs_user(reason, public)


def _resume_lost(x: _Ctx, session: dict, kind: str) -> None:
    c = x.c
    stage = c["link"]
    released = c.get("usage_released") is True  # the one resume owed after a usage limit is not a crash retry
    used = c["resumes"].get(stage, 0)
    last = next((s for s in reversed(c["sessions"]) if s.get("stage") == stage and s.get("session_id")), None)
    if used >= x.limit("max_resumes_per_stage") and not released:
        x.needs_user(f"{stage} lost its session {used} times", f"{stage} keeps losing its session")
        return
    if last is None:
        x.needs_user("lost session has no saved session id", "a session was lost and cannot be resumed")
        return
    if not _transcript_ok(x, session, stage, released):
        return
    if kind != "stopped-reboot" and not released:
        lost = session.get("lost_at")
        if not is_int(lost):
            x.needs_user("loss time unknown", "a session was lost at an unknown time")
            return
        if x.elapsed(lost) < RESUME_BACKOFF[min(used, len(RESUME_BACKOFF) - 1)]:
            return
    ask_again = session.get("waiting_seen") is not False  # in doubt: ask again
    x.request("session-lost", "resume", stage, None, resume={"session_id": last["session_id"], "ask_again": ask_again},
              on_launch={"clear_usage": 1} if released else {"resume": 1})


def _watching(x: _Ctx) -> None:
    c = x.c
    if "usage_probe" in c:
        _probe_check(x)
        if c["state"] == "usage-limited":
            return  # the try was not answered: the chain waits for the next one
    stage = c["link"]
    pending = split_pending_of(c)
    if pending is not None and pending["pr"] != c.get("pr"):  # the chain follows another PR now: the wait is history
        x.event("split-pending-dropped", pending_pr=pending["pr"], pr=c.get("pr"))
        del c["split_pending"]
        pending = None
    if pending is not None:  # a merged part's next part waits on the earlier split session: its record, or the gate
        stage = "split-pr"
        kind, rec, why = _verdict(x, stage, any_session=c["was_shadow"], since=max(pending["since"], c["link_since"]))
        if kind == "missing":  # a result written before the merge was noticed still counts, when the shared rule says so
            gap = _gap_record(x, pending["pr"])
            if gap is not None:
                kind, rec = gap
                if kind == "notcont":
                    c["used"][rec["record_id"]] = x.now  # a resume must not read this stop again
    else:
        kind, rec, why = _verdict(x, stage, any_session=c["was_shadow"])
    if kind != "missing" and "returned" in c:
        del c["returned"]  # a newer record (or a fault) answers the user's turn: there is no stop to put back
    if kind in ("current", "notcont") and pending is not None:
        del c["split_pending"]  # the old session answered with a record: that is the result, nothing is waited for
    if kind in ("current", "notcont") and c["state"] == "waiting-user":
        x.d.row_state = "running"  # a finished stage's record means the question is over
        c["state"] = "running"
    moved = _head_moved_record(x, stage) if kind == "bad" else None
    if moved is not None:  # the work moved on after the judgment: the judgment no longer covers it, the push is the user's
        _wait_for_user_push(x, moved, "the branch changed after the run-plan record: the push is the user's",
                            "The branch changed after the UI judgment, so the push waits for you")
    elif kind == "bad" and stage == AFTER_MERGE and why == f"{AFTER_MERGE} record is stale":
        _bad_after_merge(x, why)
    elif kind == "bad":
        _bad(x, why)
    elif kind == "current":
        _advance(x, stage, rec)
    elif kind == "notcont":
        _not_continuing(x, stage, rec, "running" if pending is None else "split-gap")
    elif pending is not None:
        _split_pending(x, pending)  # the one owner of the old session: `_watch_session` is not asked about it
    elif "returned" in c and _return_stop_back(x):
        return  # the user's turn ended with no new record: the chain is stopped as it was, and nobody is told again
    else:
        _watch_session(x)


def put_split_hold(c: dict, why: str, now: int, needs_user: bool = False) -> None:
    """Write `split_hold` on the chain `c` (the one writer; the machine and the CLI's call-offs share it). Stores why the
    next part of the split does not start now (the merged PR is `c["pr"]`). `since` stays while the hold lasts for the
    same PR; `why` follows the latest reason."""
    if not is_int(c.get("pr")) or c["pr"] <= 0:
        return
    before = c.get("split_hold")
    since = before["since"] if not split_hold_problems(before) and before["pr"] == c["pr"] else now
    c["split_hold"] = {"why": _public(why, SPLIT_HOLD_WHY) or "the next part waits", "pr": c["pr"], "since": since,
                       "needs_user": needs_user is True}


def _gate_hold(x: _Ctx, gate: object, why: str) -> None:
    """A holding gate verdict (`hold`, `other`, `continued`, or no answer): stored with its own, longer text."""
    full = _public(gate.get("why"), SPLIT_HOLD_WHY) if isinstance(gate, dict) and gate.get("why") else why
    put_split_hold(x.c, full, x.now, isinstance(gate, dict) and gate.get("needs_user") is True)


def _held_after_request(x: _Ctx) -> None:
    """After a launch request for the next part: a launch that went ahead or is queued for room clears the hold; a launch
    the chain itself holds (kill switch, corrupt config, owed usage release, observe mode...) stores why."""
    c = x.c
    if x.d.launches or c["state"] == "waiting-capacity":
        c.pop("split_hold", None)
    elif x.d.held and c["state"] in ("waiting-merge", "running"):
        put_split_hold(x.c, x.d.held, x.now)


def _split_pending(x: _Ctx, pending: dict) -> None:
    """A part merged while the earlier /split-pr session was working, and that session left no newer record. The CLI
    reads the sessions (`split_gate`) and the machine decides:
      free / stop -> one launch of the next part (keyed by the merge, marked used and saved before anything starts);
      anything else (the old session busy or recently active, an open terminal session, another session on the split,
      sessions unreadable) -> wait, and ask the user after NOT_READY_LIMIT.
    The old session is never resumed or reported lost from here: a vanished or stopped one reads `free`."""
    c = x.c
    session = x.obs.get("session")
    if isinstance(session, dict) and session.get("kind") not in ("stopped-user", "stopped-unclear") \
            and c.get("park_intent") is None and _limit_seen(x, session):
        return  # the split session hit the usage limit: the chain holds and keeps this wait (the release does not drop it)
    gate = x.obs.get("split_gate")
    kind = gate.get("kind") if isinstance(gate, dict) else None
    why = _public(gate.get("why"), 120) if isinstance(gate, dict) and gate.get("why") else "the sessions could not be checked"
    if kind in ("free", "stop"):
        x.request("split-pending-idle", "launch", "split-pr", pending["key"])
        _held_after_request(x)
        if x.d.launches or (c["state"] == "waiting-capacity" and not c["shadow"]):
            judged, reason, shots = ui_facts(c.get("pr_ui"))
            x.alert("info", f"The earlier /split-pr session went idle after PR {pending['pr']} merged; starting the next "
                            f"part of the split. This part's UI judgment {judged}: {reason.rstrip('.')}. Screenshots: {shots}.",
                    link=c.get("pr_url"))
        return
    x.hold(why, "split-pending-idle", pr=pending["pr"])  # logged once per cause; the chain stays as it is
    _gate_hold(x, gate, why)
    if isinstance(gate, dict) and gate.get("busy") is True:
        # the earlier session is working right now (it may build the next part for hours): never a reason to ask; the
        # clock for the other waits starts when it stops being busy
        c["not_ready_key"], c["not_ready_since"] = "split-pending-busy", x.now
        return
    base = c["not_ready_since"] if c.get("not_ready_key") == "split-pending-busy" and is_int(c.get("not_ready_since")) \
        else pending["since"]
    waited = x.elapsed(base)
    if waited >= NOT_READY_LIMIT:
        c["not_ready_key"] = c["not_ready_since"] = None
        # `chain-resume` goes back to watching the merged PR, which reads the sessions afresh and starts a new wait clock
        del c["split_pending"]
        c["resume_to"] = "waiting-merge"
        x.needs_user(f"PR {pending['pr']} merged but the next part was not started for {waited // 60} min: {why}",
                     f"PR {pending['pr']} merged but the next part of the split cannot start: {why}. Finish or stop that "
                     f"session, then run {resume_command(c)}")


def _starting(x: _Ctx) -> None:
    c = x.c
    stage = c["from_stage"]
    c["link"] = stage
    if stage == FIRST_STAGE:  # the plan does not exist yet: only this stage may start without one
        x.trigger_since = c["created_at"]
        x.request("start-accepted-first-record-valid", "launch", FIRST_STAGE, None)
        return
    if stage == "plan-reviewer":
        if x.obs.get("plan_ok") is True:
            x.trigger_since = c["created_at"]
            x.request("start-accepted-first-record-valid", "launch", "plan-reviewer", None)
        else:
            x.needs_user("the plan is no longer open and parseable")
        return
    if stage == AFTER_MERGE:  # `chain-after-merge` (Step 7): the plan's merge is already known, no record authorizes this
        found = _prereq(x, stage)
        if isinstance(found, str):
            x.needs_user(found, "the after-merge checks could not start: " + found, command=resume_command(c))
        else:
            x.request("start-after-merge", "launch", AFTER_MERGE, f"after-merge:pr{c['after_merge']['pr']}")
        return
    found = _prereq(x, stage)
    if isinstance(found, str):
        x.needs_user(found, "a chain could not start: its record is not current")
        return
    prereq, rec = found
    _advance(x, prereq, rec, "start-accepted-first-record-valid", since=c["created_at"])


def _prereq(x: _Ctx, stage: str) -> tuple[str, dict] | str:
    """The current record that authorizes launching `stage`, or why there is none."""
    if stage == AFTER_MERGE:
        # no record authorizes the stage: the chain's own `after_merge` marker and a plan with items left do. The EMPTY
        # prereq and record (as for plan-reviewer) keep a queued `chain-resume` free of a trigger it could never re-prove
        info = x.obs.get("after_merge")
        count = info.get("count") if isinstance(info, dict) else None
        if _after_merge_state(x.c) is None:
            return "the chain has no usable after-merge marker"
        if not is_int(count) or count < 0:
            return "the plan's after-merge items cannot be read: " + _public(info.get("error") if isinstance(info, dict) else None, 120)
        return ("", {}) if count >= 1 else "the plan has no after-merge items left"
    options = ("git-push", "split-pr") if stage == "split-pr" else (PREREQ.get(stage),)
    problem = f"the record that {stage} needs is missing or not current"
    for prereq in options:
        if prereq is None:
            continue
        kind, rec, why = _verdict(x, prereq, any_session=True, since=0)
        if kind == "bad":
            return why
        if kind == "current" and rec is not None and rec["result"] in PREREQ_RESULTS:
            return prereq, rec
    return problem


def _foreign_record(x: _Ctx) -> dict | None:
    """The newest git-push record when it is not for the branch this chain waits on (whatever its verdict says about
    it): such a record is ignored, never followed and never read as a fault of this chain. A chain that does not know
    its branch follows nothing (fail closed)."""
    c = x.c
    records = x.obs.get("records")
    verdict = records.get("git-push") if isinstance(records, dict) else None
    rec = verdict.get("record") if isinstance(verdict, dict) else None
    if not isinstance(rec, dict) or not is_int(rec.get("written_at")) or rec["written_at"] < c["wait_after"]:
        return None
    mine = (c.get("wait_branch"), c.get("wait_repo_dir"))
    if isinstance(mine[0], str) and isinstance(mine[1], str) and rec.get("branch") == mine[0] and rec.get("repo_dir") == mine[1]:
        return None
    return rec


def written_at(verdict: object) -> int | None:
    """When the record behind a `stage-result check` verdict was written: from the record, or for a malformed one (which
    carries none) from the epoch its file name starts with. None when neither says."""
    if not isinstance(verdict, dict):
        return None
    record = verdict.get("record")
    if isinstance(record, dict) and is_int(record.get("written_at")):
        return record["written_at"]
    path = verdict.get("path")
    found = re.match(r"^(\d{1,12})-", path.rsplit("/", 1)[-1]) if isinstance(path, str) else None
    return int(found.group(1)) if found else None


def _waiting_ui_push(x: _Ctx) -> None:
    c = x.c
    foreign = _foreign_record(x)
    if foreign is not None:
        if c.get("ignored_record") != foreign.get("record_id"):
            c["ignored_record"] = foreign.get("record_id") if isinstance(foreign.get("record_id"), str) else "?"
            x.event("wait-ignored-record", record=c["ignored_record"], branch=str(foreign.get("branch"))[:60])
        return
    records = x.obs.get("records")
    newest = records.get("git-push") if isinstance(records, dict) else None
    written = written_at(newest)
    if written is not None and written < c["wait_after"]:
        return  # history from before the wait, stale or malformed or not: not the user's answer
    kind, rec, why = _verdict(x, "git-push", any_session=True, since=c["wait_after"])
    if kind == "bad":
        _bad(x, why)
    elif kind == "missing" or (rec is not None and rec["record_id"] == c["wait_record_id"]):
        return
    elif kind == "current":
        _advance(x, "git-push", rec)
    else:
        _not_continuing(x, "git-push", rec, "waiting-ui-push")


def _pr_document(c: dict, exit_code: object, data: object) -> dict | None:
    """The `pr-state.sh --json` document when it is whole and about THIS chain's PR, else None (read as unavailable,
    never as a verdict). A merged or closed PR needs less than an open one: the decision rests on state and merged_at."""
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("state"), str):
        return None
    found = PR_URL.match(data["url"]) if isinstance(data.get("url"), str) else None
    if found is None or int(found.group(3)) != c.get("pr"):
        return None
    if data["state"] in ("MERGED", "CLOSED"):
        return data
    if data["state"] != "OPEN" or exit_code not in (3, 5):
        return None
    if not isinstance(data.get("head"), str) or not data["head"] or not isinstance(data.get("merge_state"), str) \
            or not all(isinstance(data.get(k), bool) for k in ("ready", "ci_finished", "behind")) \
            or not isinstance(data.get("failed"), list) or not isinstance(data.get("checks"), dict):
        return None
    return data


def _not_ready(x: _Ctx, key: str, why: str, limit: int | None = NOT_READY_LIMIT) -> None:
    """The PR is open but not ready to merge. The same cause is timed from when it first showed (a change of cause
    restarts the clock); after `limit` the user is asked. `limit` None only ever informs."""
    c = x.c
    if c.get("not_ready_key") != key or not is_int(c.get("not_ready_since")) \
            or c["not_ready_since"] > x.now + FUTURE_SLACK:
        c["not_ready_key"], c["not_ready_since"] = key, x.now
        x.event("pr-not-ready", cause=key)
    waited = x.elapsed(c["not_ready_since"])
    if limit is not None and waited >= limit:
        x.needs_user(f"PR {c['pr']} has been not ready for {waited // 60} min: {why}",
                     f"PR {c['pr']} is not ready to merge: {why}")
    elif limit is None and waited >= CHECKS_INFO_AFTER and c.get("stuck_notified") != key:
        c["stuck_notified"] = key
        x.alert("info", f"PR {c['pr']}: {why} for {waited // 3600} h; still watching", link=c.get("pr_url"))


def _pr_unavailable(x: _Ctx, poll: dict) -> None:
    """GitHub could not be read: keep the state, say so after an hour (then every six), never read it as a verdict."""
    c = x.c
    if not is_int(c.get("pr_unavail_since")) or c["pr_unavail_since"] > x.now + FUTURE_SLACK:
        c["pr_unavail_since"], c["pr_unavail_alert_at"] = x.now, None
        x.event("pr-unavailable", error=_public(poll.get("error"), 120))
    waited = x.elapsed(c["pr_unavail_since"])
    last = c.get("pr_unavail_alert_at")
    due = waited >= UNAVAILABLE_ALERT_AFTER if not is_int(last) else x.elapsed(last) >= UNAVAILABLE_REPEAT
    if due:
        c["pr_unavail_alert_at"] = x.now
        x.alert("info", f"PR {c['pr']} cannot be read from GitHub for {waited // 3600} h (the chain keeps trying): "
                        f"{_public(poll.get('error'), 90)}")


def _pr_poll(x: _Ctx, poll: dict) -> None:
    """One read of the chain's PR (`pr-state.sh --json`, Step 9). Decided only from `state`, `merged_at`, `ready`,
    `ci_finished`, `behind`, `draft`, `merge_state`, `head`; never from `verdict`, never from an exit code alone."""
    c = x.c
    c["pr_polled_at"] = x.now
    exit_code, data = poll.get("exit"), poll.get("data")
    doc = _pr_document(c, exit_code, data) if exit_code in (0, 1, 3, 5) else None
    if doc is None:
        _pr_unavailable(x, poll)
        return
    c["pr_unavail_since"] = c["pr_unavail_alert_at"] = None
    c["pr_url"] = doc["url"]
    if exit_code == 0 and doc["state"] == "MERGED" and isinstance(doc.get("merged_at"), str) and doc["merged_at"]:
        c["ready_head"] = None
        if isinstance(doc.get("merge_commit"), str) and MAIN_SHA.fullmatch(doc["merge_commit"]):
            c["merge_commit"] = doc["merge_commit"]  # the deploy watch finds the push runs of this commit (`head` finds none)
        x.event("pr-merged", head=_public(doc.get("head"), 12))
        if isinstance(c.get("held_repair"), dict):
            _held_merged(x, doc.get("head"))  # never `split-pr` while a repair is held
        elif is_split(c):
            _split_continue(x, f"merge:pr{c['pr']}", doc.get("head"))
        else:
            _merged_done(x, "pr-merged-checks", "PR merged", f"PR {c['pr']} merged", head=doc.get("head"))
        return
    if exit_code == 1 and doc["state"] == "CLOSED" and not doc.get("merged_at"):
        c["ready_head"] = None
        c.pop("held_repair", None)  # a held repair is dropped: the user decides
        x.needs_user(f"PR {c['pr']} was closed without merging", f"PR {c['pr']} was closed without merging")
        return
    if doc["state"] != "OPEN":  # exit code and document disagree (a merged PR on exit 1, a closed one on exit 0)
        _pr_unavailable(x, {"error": "pr-state.sh exit code and state disagree"})
        return
    head, merge_state = doc["head"], doc["merge_state"]
    if exit_code == 3 and doc["ready"] and not doc["failed"]:  # "CI failed" with a ready document: they contradict
        _pr_unavailable(x, {"error": "pr-state.sh exit 3 but the document says ready"})
    elif doc.get("draft") is not False or merge_state in ("DRAFT", "UNKNOWN"):  # never fixed, never announced
        c["ready_head"] = None
        _not_ready(x, f"merge-state:{merge_state}", f"merge state {merge_state}, draft {doc.get('draft')}")
    elif is_str_head(c.get("pr_head")) and head != c["pr_head"]:  # the user (or someone) pushed: not the head the chain knows
        c["ready_head"] = None
        _not_ready(x, "head-changed", f"the PR head {head[:7]} is not the {c['pr_head'][:7]} this chain recorded")
    else:
        if not is_str_head(c.get("pr_head")):
            c["pr_head"] = head  # a resume that lost the recorded head (a stop for another cause) takes the PR as it stands
            x.event("pr-head-adopted", head=head[:12])
        _pr_classify(x, doc)


def is_split(c: dict) -> bool:
    """Is this chain working through a split? The link names the last stage, which a fixer on a part PR replaces, so the
    chain remembers a split itself (`split`, set when the split starts or its first part is followed)."""
    return c.get("split") is True or c.get("link") == "split-pr"


def _split_continue(x: _Ctx, key: str, head: object = None) -> None:
    """A part PR of a split merged: start the next part, exactly once. The CLI reads the sessions (`split_gate`) and the
    machine decides:
      free / stop  -> one launch, keyed by `merge:pr<N>` (a repeated tick, a restart or the user also saying "merged" in
                      the old session cannot make a second one: the key is used, the intent is saved first);
      continued    -> the old /split-pr session is working again (the user carried on by hand): nothing is launched and
                      the key stays usable; `split_pending` is saved and the chain watches that session for its next
                      record, starting the next part itself once it goes idle without one (`_split_pending`);
      anything else (another session works on this plan, sessions unreadable, no answer) -> wait, and ask after an hour.
    A merge never launches while a session of the split could be working: the gate fails closed."""
    c = x.c
    _queue_followed(x, head)  # before the gap path: its `_advance` replaces `pr` and `pr_branch` with the next part's
    gap = _gap_record(x, c.get("pr"))
    if gap is not None:  # the split session already left its result, a few seconds before this merge was noticed
        c.pop("split_pending", None)
        c["not_ready_key"] = c["not_ready_since"] = None
        if gap[0] == "current":
            _advance(x, "split-pr", gap[1], "pr-merged-checks")  # the chain is `waiting-merge`: that row, never the `running` one
        else:
            c["used"][gap[1]["record_id"]] = x.now  # a resume must not read this stop again
            _not_continuing(x, "split-pr", gap[1], "split-gap")
        return
    gate = x.obs.get("split_gate")
    kind = gate.get("kind") if isinstance(gate, dict) else None
    why = _public(gate.get("why"), 120) if isinstance(gate, dict) and gate.get("why") else "the sessions could not be checked"
    if kind in ("free", "stop"):
        c["not_ready_key"] = c["not_ready_since"] = None
        x.request("pr-merged-split", "launch", "split-pr", key)
        _held_after_request(x)
        if x.d.launches or (c["state"] == "waiting-capacity" and not c["shadow"]):
            judged, reason, shots = ui_facts(c.get("pr_ui"))
            x.alert("info", f"PR {c['pr']} merged; starting the next part of the split. This part's UI judgment {judged}: "
                            f"{reason.rstrip('.')}. Screenshots: {shots}.", link=c.get("pr_url"))
    elif kind == "continued" and is_int(c.get("pr")) and c["pr"] > 0:
        # the key is NOT used: the next part is started once, from `_split_pending`, if that session goes idle without
        # leaving a record. A re-read of the same merge (a queued launch sent back) keeps the original clock.
        before = split_pending_of(c)
        since = before["since"] if before is not None and before["key"] == key else x.now
        c["split_pending"] = {"key": key, "pr": c["pr"], "since": since}
        c["not_ready_key"] = c["not_ready_since"] = None
        x.event("split-continued-by-hand", pr=c["pr"], why=why)
        x.set_state("running", f"PR {c['pr']} merged; the earlier split session carries on by itself")
        _gate_hold(x, gate, why)
        x.alert("info", f"PR {c['pr']} merged. The earlier /split-pr session is working again, so the chain starts nothing "
                        "and waits for its next result; if that session goes idle without one, the chain starts the next "
                        "part itself. Nothing to do.")
    else:
        if c.get("not_ready_key") != "split-busy" or not is_int(c.get("not_ready_since")) \
                or c["not_ready_since"] > x.now + FUTURE_SLACK:
            c["not_ready_key"], c["not_ready_since"] = "split-busy", x.now
            x.event("split-wait", why=why)
        waited = x.elapsed(c["not_ready_since"])
        x.d.observation = "pr-merged-split"
        _gate_hold(x, gate, why)
        if waited >= NOT_READY_LIMIT:
            x.needs_user(f"PR {c['pr']} merged but the next part was not started for {waited // 60} min: {why}",
                         f"PR {c['pr']} merged but the next part of the split cannot start: {why}. Finish or stop that "
                         f"session, then run {resume_command(c)}")


def _pr_classify(x: _Ctx, doc: dict) -> None:
    """An open, non-draft PR at the head the chain knows: a cause to fix, or ready / not ready."""
    c = x.c
    merge_state = doc["merge_state"]
    if merge_state == "DIRTY":  # conflicts: no need to wait for checks
        c["ready_head"] = None
        _pr_fix(x, "dirty", doc)
    elif doc["behind"] or merge_state == "BEHIND":  # GitHub reports BEHIND only for a repo that requires a current branch
        c["ready_head"] = None
        _pr_fix(x, "behind", doc)
    elif doc["failed"] and doc["ci_finished"]:  # required or optional alike; never while checks still run
        c["ready_head"] = None
        _pr_fix(x, "ci-failed", doc)
    elif merge_state in ("UNSTABLE",) or merge_state not in READY_MERGE_STATES:
        c["ready_head"] = None
        _not_ready(x, f"merge-state:{merge_state}", f"merge state {merge_state}, draft {doc.get('draft')}")
    else:
        _pr_poll_ready(x, doc)


def is_str_head(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _pr_poll_ready(x: _Ctx, doc: dict) -> None:
    c = x.c
    if doc["ready"]:
        c["not_ready_key"] = c["not_ready_since"] = None
        c["ready_ci_steps"] = doc.get("ci_steps")
        if c.get("ready_head") != doc["head"]:
            c["ready_head"], c["ready_url"] = doc["head"], doc["url"]
            told = c.get("ready_told_head") == doc["head"] and is_int(c.get("ready_told_at")) \
                and 0 <= x.now - c["ready_told_at"] < READY_RENOTIFY
            if told:  # a ready / not ready / ready flap on one head is one notice per window, not one per flap
                c["ready_quiet"] = doc["head"]
                x.event("pr-ready-again", head=doc["head"][:12])
            else:
                c["ready_told_head"], c["ready_told_at"], c["ready_quiet"] = doc["head"], x.now, None
                x.alert("ready", ready_text(c), link=doc["url"], episode=f"ready@{doc['head']}", shots=has_shots(c.get("pr_ui")))
                x.event("pr-ready", head=doc["head"][:12])
    else:
        c["ready_head"] = None
        if doc.get("behind_check") == "unknown":  # could not tell whether the base requires a current branch: never ready
            _not_ready(x, "behind-unknown", "could not confirm the branch is up to date with its base: "
                       + _public(doc.get("behind_check_error"), 120))
        elif doc["ci_finished"]:
            _not_ready(x, "not-ready", "checks finished but the PR is not ready")
        else:
            counts = doc["checks"].values() if isinstance(doc.get("checks"), dict) else ()
            if not any(isinstance(n, int) and n > 0 for n in counts):
                _not_ready(x, "no-checks", "no checks were reported", None)
            else:
                _not_ready(x, "checks-running", "checks have not finished", None)


def _pr_fix(x: _Ctx, event: str, doc: dict) -> None:
    """DIRTY, BEHIND or failed checks on the head the chain knows: the launch table's rows decide (Step 13)."""
    _pr_event(x, event, {"event": event, "head": doc["head"], "merge_state": doc["merge_state"]})


def _waiting_merge(x: _Ctx) -> None:
    _adopt_newer_push(x)
    pr = x.obs.get("pr")
    event = pr.get("event") if isinstance(pr, dict) else "none"
    if event == "poll":
        _pr_poll(x, pr)
    else:
        _pr_event(x, event, pr)


def _pr_event(x: _Ctx, event: object, pr: object) -> None:
    if event in (None, "none"):
        return
    head = pr.get("head") if isinstance(pr, dict) else None
    held = isinstance(x.c.get("held_repair"), dict)
    if held and event in ("merged", "merged-split"):
        _held_merged(x, head)
    elif event == "merged":
        _merged_done(x, "pr-merged-checks", "PR merged", "PR merged", head=head)
    elif event == "closed":
        x.c.pop("held_repair", None)
        x.needs_user("PR closed unmerged", "a PR was closed without merging")
    elif event == "needs-user":
        x.needs_user(str(pr.get("reason") or "PR needs you"), "a PR needs you")
    elif event == "merged-split":
        key = pr.get("merge_key")
        if not isinstance(key, str) or not key:
            x.needs_user("merged PR has no merge key")
        else:
            _split_continue(x, f"merge:{key}", pr.get("head"))
    elif event in ("ci-failed", "dirty", "behind"):
        observation = {"ci-failed": "pr-ci-failed", "dirty": "pr-dirty", "behind": "pr-behind"}[event]
        row = table_row("waiting-merge", observation)
        if row is None or not row_enabled(row):
            x.d.observation = observation
            x.needs_user("fixing a PR is not enabled yet", "a PR needs you: not automated yet")
            return
        _fix_decision(x, event, observation, pr)
    else:
        x.needs_user(f"unknown PR observation {event!r}")


def _fix_decision(x: _Ctx, event: str, observation: str, pr: dict) -> None:
    """Launch the fixer for one cause, or say why not. Everything that must hold is checked here, in this order, so a
    launch is never decided for another head, twice for one commit, past the round limit or beside a user's own push.
    The round (or the behind count) and the commit mark are saved with the intent, so a restart or a crash between the
    save and the launch can neither lose nor repeat them (`abort_intent` gives them back exactly)."""
    c = x.c
    head, merge_state = pr.get("head"), pr.get("merge_state")
    if not is_str_head(head) or head != c.get("pr_head"):  # fail closed: a fixer is only ever sent for the known head
        x.needs_user("the PR head is not the one this chain recorded, so no fixer is sent",
                     f"PR {c['pr']} changed under the chain; nothing was fixed")
        return
    day = datetime.datetime.fromtimestamp(x.now, datetime.timezone.utc).strftime("%Y-%m-%d")
    mark = f"{event}:{head}"
    resumed = c.get("resumed_at") if is_int(c.get("resumed_at")) else 0
    tried = _marks(c).get(mark)
    if is_int(tried) and tried >= resumed:
        x.needs_user(f"the fixer already tried {event} at {head[:7]} and the PR is the same",
                     f"PR {c['pr']} still has the same problem ({_cause_words(event)}) at commit {head[:7]} after a fix "
                     f"round. Look at it yourself; run {resume_command(c)} to let the chain try again")
        return
    if event == "behind":
        if c["behind"].get(day, 0) >= LIMITS["behind_per_day"]:  # kept in the chain file: a restart does not reset it
            c["ready_head"] = None
            _not_ready(x, "behind-limit", f"merge state {merge_state}: the branch fell behind {LIMITS['behind_per_day']} "
                                          "times today, so no more catch-ups are started")
            return
        on_launch: dict = {"behind": day, "mark": mark}
    elif c["round"] >= LIMITS["fixer_rounds"]:
        x.needs_user(f"three fixer rounds used; {resume_command(c)} grants three more",
                     f"PR {c['pr']} still needs a fix ({_cause_words(event)}) after {LIMITS['fixer_rounds']} fixer rounds. "
                     f"The chain stops trying. Look at the PR; run {resume_command(c)} to grant three more rounds")
        return
    else:
        on_launch = {"round": 1, "mark": mark}
    if x.obs.get("fix_busy") is True:  # the user's own push or work is in flight on this branch
        why = x.obs.get("fix_busy_why")
        _not_ready(x, "fix-busy", f"{_public(why, 120) if isinstance(why, str) and why else 'another session is working on this branch'}"
                                  ", so no fixer is started")
        return
    c["not_ready_key"] = c["not_ready_since"] = None
    x.request(observation, "launch", "pr-review-fixer", None, on_launch=on_launch)


def _cause_words(event: str) -> str:
    return {"ci-failed": "a failed check", "dirty": "merge conflicts", "behind": "behind the base branch"}.get(event, event)


def _capacity_notice(x: _Ctx, stage: str) -> None:
    """A launch that has waited CAPACITY_ALERT_AFTER for room: one information notice per episode (the time the chain
    entered `waiting-capacity`), then again every CAPACITY_REPEAT. Waiting for room is never a failure: no action."""
    c = x.c
    other = x.obs.get("other_active")
    if x.obs.get("capacity") is True and is_int(other) and 0 <= other < x.limit("max_active"):
        return  # there is room now: the launch below goes ahead
    told = c.get("capacity_told")
    since = c["state_since"]
    last = told.get("at") if isinstance(told, dict) and told.get("since") == since and is_int(told.get("at")) else None
    waited = x.elapsed(since)
    if (waited >= CAPACITY_ALERT_AFTER) if last is None else (x.elapsed(last) >= CAPACITY_REPEAT):
        c["capacity_told"] = {"since": since, "at": x.now}
        x.alert("info", f"the {stage} step is waiting for room (memory or other sessions) for {waited // 3600} h. "
                        "Nothing to do: it starts by itself when there is room")


def _ended_ask_again(intent: dict, obs: dict, session: dict) -> bool:
    """A queued ask-again resume the USER asked for (`chain-resume`: marked `by_user` in the saved resume; the older
    session-lost resume is not, so a user who stopped that session on purpose still ends in needs-user) whose session is
    seen ended right now (the tick's own listing, `obs["resume_ended"]`) and reads as finished or stopped: a session
    revived meanwhile never matches, so it is never resumed twice."""
    resume = intent.get("resume")
    return isinstance(resume, dict) and resume.get("ask_again") is True and resume.get("by_user") is True \
        and obs.get("resume_ended") is True \
        and session.get("kind") in ("finished", "stopped-user", "stopped-unclear")


def _queued_recheck(x: _Ctx, intent: dict, stage: str) -> None:
    """A re-check that found no room: it is re-validated every tick with the `waiting-retry` table (never by the lost-kinds
    test of an ordinary queued resume) and the same wait bound, measured from when the re-check was due."""
    c = x.c
    retry = c.get("retry") if isinstance(c.get("retry"), dict) and c["retry"].get("stage") == stage else None
    base = retry["next_at"] if retry else (intent["queued_at"] if is_int(intent.get("queued_at")) else x.now)
    _count_held(x, retry)
    action, reason = retry_decision(x.obs.get("session_facts"))
    if action == "blocked":
        _blocked_unrecheckable(x, stage, reason)
    elif action == "stay":
        if not _retry_expired(x, stage, base, retry, reason):
            x.hold(reason, "capacity-available")
    else:
        x.request("capacity-available", intent["kind"], stage, intent.get("record_id"), trigger=intent.get("trigger"),
                  resume=intent.get("resume"), on_launch=intent.get("on_launch"), reuse=True, queued=True)


def _queued_repair(x: _Ctx, intent: dict) -> None:
    """A repair that found no room: re-validated every tick (never by the lost-session rule of an ordinary queued resume).
    The session being repaired must still be free to be resumed or replaced, and a `push-again` must still be pending;
    otherwise the queued launch is dropped and the chain is the user's."""
    c = x.c
    if intent["repair"].get("repair") == "push-again" and not isinstance(c.get("pending_repair"), dict):
        x.needs_user("the queued repair is no longer pending")
        return
    repair = dict(intent["repair"])
    repair.pop("stop", None)  # the sessions to stop are read again now: a capacity wait is never timed, the idle check holds
    if repair.get("repair") == "finish-own-work":
        ready = _old_session_ready(x)
    else:
        ready, stops, _asking = _fresh_repair_wait(x)
        if stops:
            repair["stop"] = stops
    if not ready:
        x.hold("the session being repaired is not idle", "capacity-available")
        return
    x.request("capacity-available", intent["kind"], intent["stage"], intent.get("record_id"), resume=intent.get("resume"),
              on_launch=intent.get("on_launch"), reuse=True, queued=True, repair=repair)


def _waiting_capacity(x: _Ctx) -> None:
    c = x.c
    intent = c.get("intent")
    if not isinstance(intent, dict) or intent.get("phase") != "queued" or not isinstance(intent.get("stage"), str) \
            or intent.get("kind") not in ("launch", "resume"):
        x.needs_user("queued launch is missing or unreadable")
        return
    stage, trigger, rid = intent["stage"], intent.get("trigger"), intent.get("record_id")
    on_launch = intent.get("on_launch")
    if stage not in KNOWN_STAGES or (trigger is not None and trigger not in KNOWN_STAGES) \
            or not (rid is None or isinstance(rid, str)) \
            or (intent.get("resume") is not None and not isinstance(intent["resume"], dict)) \
            or (on_launch is not None and (not isinstance(on_launch, dict)
                                           or not all(isinstance(v, (int, str)) for v in on_launch.values()))):
        x.needs_user("queued launch has unexpected contents")
        return
    _capacity_notice(x, stage)
    if isinstance(on_launch, dict) and "repair" in on_launch and isinstance(intent.get("repair"), dict):
        _queued_repair(x, intent)
        return
    if intent["kind"] == "resume" and isinstance(intent.get("resume"), dict) and intent["resume"].get("recheck"):
        _queued_recheck(x, intent, stage)
        return
    if stage == "pr-review-fixer" or (stage == "split-pr" and trigger is None and isinstance(rid, str)
                                      and rid.startswith("merge:")):
        # the PR may have merged, closed, gone draft or moved on while this waited (or, for the next part of a split, the
        # user may have carried on by hand): once there is room, look at the PR again and let the poll decide afresh
        # (it queues again if a launch is still needed); round and mark were never charged
        other = x.obs.get("other_active")
        if x.obs.get("capacity") is not True or not is_int(other) or other < 0 or other >= x.limit("max_active"):
            x.hold("no capacity yet", "capacity-available")
            return
        c["intent"], c["pr_polled_at"], c["ready_head"] = None, None, None
        x.set_state("waiting-merge", f"room for a {'fixer' if stage == 'pr-review-fixer' else 'split part'}: checking the PR again first")
        if stage == "split-pr":
            put_split_hold(x.c, CAPACITY_RELEASE_WHY, x.now)
        return
    if intent["kind"] == "resume":  # the session must still be lost, or the user or a tick already revived it
        session = x.obs.get("session")
        if not isinstance(session, dict) or not (session.get("kind") in LOST_KINDS or _ended_ask_again(intent, x.obs, session)):
            x.needs_user("queued resume: the session is no longer observed as lost")
            return
    if trigger:  # the record that authorized the launch must still be the current one
        kind, rec, _why = _verdict(x, trigger, any_session=True, since=0)
        if kind != "current" or rec is None or rec["record_id"] != rid:
            x.needs_user("the record behind the queued launch is no longer current")
            return
        if stage == "git-push" and trigger == "run-plan" and (not _pushable(rec) or _push_exists(x, rec)):
            c["intent"] = None  # the user pushed while this waited for capacity: no second push
            _wait_for_user_push(x, rec, "a /git-push for this branch already exists",
                                "A /git-push for this branch already exists, so the chain pushes nothing")
            return
    elif stage == "plan-reviewer" and x.obs.get("plan_ok") is not True:
        x.needs_user("the plan is no longer open and parseable")
        return
    x.request("capacity-available", intent["kind"], stage, rid, trigger=trigger, resume=intent.get("resume"),
              on_launch=intent.get("on_launch"), reuse=bool(intent.get("reuse")), queued=True)


def retry_decision(facts: object) -> tuple[str, str]:
    """What a due re-check does, from one session's facts (`session_facts` of the CLI): (`stay`|`recheck`|`blocked`, why).
    `stay` waits without a charge or an alert; `recheck` resumes the same conversation; `blocked` is the one alert. Any
    reading that is not listed here fails closed to `blocked`; only an unreadable fact stays."""
    if not isinstance(facts, dict) or facts.get("listed") is not True:
        return "stay", "the sessions could not be listed"
    kind, why = facts.get("kind"), facts.get("why")
    background = facts.get("background") if isinstance(facts.get("background"), dict) else {}
    conversation = facts.get("conversation") if isinstance(facts.get("conversation"), dict) else {}
    if kind is None:
        return "stay", "the session is not read yet"
    if kind == "busy":
        return "stay", "the session is working"
    if kind == "unknown" and not why:  # idle: neither working nor waiting on a question
        if background.get("found") is True and is_int(background.get("live")) and background["live"] > 0:
            return "stay", "the session is idle with live background work"
        if facts.get("entry_kind") == "interactive":
            return "blocked", "open in your terminal"
        if background.get("found") is not True:
            return "stay", "its background work could not be read"
        if facts.get("entry_kind") == "background" and background.get("live") == 0:
            return "recheck", "idle, no live background work"
        return "blocked", "its kind is not a background session"
    if kind == "vanished":  # no listed entry: the adapter refuses to resume an unlisted session, as `session_mode` reads it
        return "blocked", "the session is no longer listed, so it cannot be resumed"
    if kind in (*LOST_KINDS, "finished"):
        if conversation.get("found") is True:
            return "recheck", f"the session {kind}; its conversation is there"
        return "blocked", f"the session {kind} and its conversation could not be reopened"
    if kind == "waiting":
        return "blocked", "it waits on a question"
    if kind in ("stopped-user", "stopped-unclear", "unknown"):
        return "blocked", f"the session was {kind}" if kind != "unknown" else f"its state is unclear: {_public(why, 80)}"
    return "blocked", "its state is not one a re-check starts from"


def _hold_reason(x: _Ctx) -> str | None:
    """The launch holds that pause the wait bound (nothing could have been launched): mode, kill switch, config, usage."""
    if x.obs.get("mode") != "live":
        return "mode is observe"
    if x.obs.get("off") is not False:
        return "kill switch is on or unreadable"
    if x.config.get("valid") is not True:
        return "config is corrupt"
    if usage_held(x.obs, x.c.get("link"), x.now):
        return "a usage limit is in force"
    return None


def _retry_expired(x: _Ctx, stage: str, base: int, holder: dict | None, why: str) -> bool:
    """The wait bound of a re-check that cannot start: BACKGROUND_HUNG of ticks that could have acted, counted from `base`
    (held ticks are added to `holder["held_s"]`). True (and the chain is `blocked` with the one alert, the retry key kept)
    when it ran out."""
    held = holder.get("held_s", 0) if isinstance(holder, dict) else 0
    if x.clock_back or x.now - base - held < BACKGROUND_HUNG:
        return False
    cause = holder.get("cause") if isinstance(holder, dict) else RECHECK_REPORTED
    x.event("retry-wait-expired", cause=cause, count=holder.get("count") if isinstance(holder, dict) else None, kind=why)
    _drop_queued(x)
    x.set_state("blocked", f"{stage} reported blocked",
                f"{stage} is still blocked: its session did not become ready for a re-check within "
                f"{BACKGROUND_HUNG // 60} minutes")
    return True


def _count_held(x: _Ctx, holder: dict | None) -> None:
    """A tick the launch gate held (kill switch, observe mode, config, usage): it neither advances nor expires the wait bound."""
    if _hold_reason(x) is None or not isinstance(holder, dict):
        return
    last = x.obs.get("last_tick_at")
    step = min(max(x.now - last, 0), 300) if is_int(last) else 60
    holder["held_s"] = holder.get("held_s", 0) + step


def _drop_queued(x: _Ctx) -> None:
    intent = x.c.get("intent")
    if isinstance(intent, dict) and intent.get("phase") == "queued":
        x.c["intent"] = None


def _blocked_unrecheckable(x: _Ctx, stage: str, why: str) -> None:
    _drop_queued(x)
    x.event("retry-blocked", why=why)
    text = (f"{stage} is still blocked: its session is {why}; check it and act in the session" if why == "open in your terminal"
            else f"{stage} is still blocked and its session cannot be re-checked by itself ({why})")
    x.set_state("blocked", f"{stage} blocked: its session cannot be re-checked ({_public(why, 100)})", text)


def _waiting_retry(x: _Ctx) -> None:
    """A retryable block waits for `retry.next_at`, then the same conversation is asked to check again (twice at most).
    A newer record of the stage is taken as usual first; the record behind the wait is never read again (`_verdict`)."""
    c = x.c
    retry = c["retry"]
    stage = retry["stage"]
    kind, rec, why = _verdict(x, stage)
    if kind in ("current", "notcont"):
        c["state"] = x.d.row_state = "running"  # the record-ready rows of the table apply from `running`
        if kind == "current":
            _advance(x, stage, rec)
        else:
            _not_continuing(x, stage, rec, "running")
        return
    if kind == "bad" and not why.startswith("no readable"):
        _bad(x, why)
        return
    if x.now < retry["next_at"]:
        return
    _count_held(x, retry)
    action, reason = retry_decision(x.obs.get("session_facts"))
    if action == "stay":
        _retry_expired(x, stage, retry["next_at"], retry, reason)
    elif action == "blocked":
        _blocked_unrecheckable(x, stage, reason)
    else:
        x.request("retry-due", "resume", stage, retry["record_id"], resume={"session_id": retry["session_id"],
                                                                        "recheck": retry["cause"]},
                  on_launch={"retry": 1}, reuse=True)


def _last_reply(session: object) -> object:
    """The time of the session transcript's last real reply, or None when there is none."""
    tr = session.get("transcript") if isinstance(session, dict) else None
    return tr.get("last_reply_at") if isinstance(tr, dict) else None


def _clear_week(c: dict) -> None:
    """Forget the week keys of a run of limits that is over."""
    for key in USAGE_WEEK_KEYS:
        c.pop(key, None)


def _usage_due(c: dict) -> int:
    """When a known-reset hold may be released: the reset plus the hold, the chain's release slot and its quick-hit floor."""
    release, floor = c.get("usage_release_at"), c.get("usage_not_before")
    return max(c["usage_reset_at"] + USAGE_HOLD, release if is_int(release) else 0, floor if is_int(floor) else 0)


def _running_again(session: object, hit: object) -> bool:
    """Did the limited session go on by itself (Claude Code continued it after the reset)? A real reply, or a busy session
    that is not merely idle-labelled `working`, with progress after the limit entry. Anything else is not proof."""
    if not isinstance(session, dict) or not is_int(hit):
        return False
    tr = session.get("transcript")
    reply = tr.get("last_reply_at") if isinstance(tr, dict) else None
    if is_int(reply) and reply > hit:
        return True
    progress = session.get("progress_at")
    return session.get("kind") == "busy" and session.get("quiet_idle") is not True and is_int(progress) and progress > hit


def _usage_limited(x: _Ctx) -> None:
    """A chain that waits for its limit's reset. Once its release slot is due (the hold's end plus its place in the
    episode) the same decision resumes the session once: stopped first when it is still listed, never resumed twice."""
    c = x.c
    reset = c.get("usage_reset_at")
    stage = c["link"]
    session = x.obs.get("session")
    if not is_int(c.get("usage_since")):
        c["usage_since"] = usage_since_of(c, x.now)  # a chain held before the week keys existed
    probing = not is_int(reset)  # no reset time known: the episode's prober tries again at the early (30 min) or late (60 min) pace
    if probing:
        if x.clock_back:
            return
        if not _running_again(session, c.get("usage_hit_at")) and x.obs.get("usage_probe_turn") is not True:
            return  # held: only the chosen prober, and only when its time has come, goes on
    else:
        due = _usage_due(c)
        if x.now < due or x.clock_back:
            return
    if _running_again(session, c.get("usage_hit_at")):
        previous = c.get("held_state")
        for key in USAGE_RELEASE_KEYS:
            c.pop(key, None)
        if _reply_after(_last_reply(session), c.get("usage_hit_at")):
            _clear_week(c)  # a real reply (busy progress alone is not one): this run of limits is over
        if probing:
            c["usage_probe"] = {"at": x.now, "stage": stage, "result": "ok"}  # a real reply: the limit is over (the episode reads it)
        x.event("usage-session-running-again", stage=stage)
        x.set_state(previous if previous in ("starting", "running") else "running", "the session went on by itself")
        return
    sid = stage_session(c, stage)
    if sid is None:
        _usage_stop(x, "a usage-limited chain has no saved session to resume", "a usage-limited session cannot be resumed")
        return
    ask_again = isinstance(session, dict) and session.get("waiting_seen") is not False
    if probing:
        x.request("usage-probe", "resume", stage, None, resume={"session_id": sid, "ask_again": ask_again, "usage": True},
                  on_launch={"probe": 1})
        return
    x.request("usage-reset-passed", "resume", stage, None,
              resume={"session_id": sid, "ask_again": ask_again, "usage": True})


def _probe_check(x: _Ctx) -> None:
    """A chain whose session was resumed as the episode's probe: a real reply after the try ends it (`result` ok, which the
    episode reads: the limit is over), a newer limit entry is read by `_limit_seen` (the try failed, the limit is
    handled there), and a try that nothing answered by the next probe time is silent: its session is stopped and the chain
    goes back to `usage-limited`, still without a reset time."""
    c = x.c
    probe = c.get("usage_probe")
    if not isinstance(probe, dict) or not is_int(probe.get("at")) or "result" in probe:
        return
    if c["link"] != probe.get("stage"):
        probe["result"] = "ok"  # the chain went on to another stage: the session answered
        return
    session = x.obs.get("session")
    tr = session.get("transcript") if isinstance(session, dict) else None
    last = tr.get("last") if isinstance(tr, dict) else None
    limit = last.get("limit") if isinstance(last, dict) else None
    if isinstance(limit, dict) and is_int(limit.get("hit_at")) and limit["hit_at"] >= probe["at"] - 1:
        return  # the limit came back: `_limit_seen` takes it from here
    reply = tr.get("last_reply_at") if isinstance(tr, dict) else None
    if is_int(reply) and reply > probe["at"]:
        probe["result"] = "ok"
        x.event("usage-probe-answered", stage=probe["stage"])
        return
    if x.clock_back or x.elapsed(probe["at"]) < USAGE_PROBE_EARLY:  # the silence bound follows the early pace
        return
    sid = stage_session(c, probe["stage"])
    if sid is not None and not c["shadow"]:
        x.d.actions.append({"type": "stop-probe", "chain": c["chain_id"], "session_id": sid})
    c.pop("usage_probe")
    c.update(usage_reset_at=None, usage_release_at=None, usage_rate_type=probe.get("rate_type"),
             usage_hit_at=probe.get("hit_at"), held_state=probe.get("held_state") or "running")
    c["usage_deferred_at"] = x.now  # a silent prober passes the turn on to another held chain
    x.event("usage-probe-silent", stage=probe["stage"], waited=x.now - probe["at"])
    x.set_state("usage-limited", "the probe was not answered; the chain waits for the next try")


def usage_exhausted(chain: dict, now: int, episode: str) -> Decision:
    """The chain's week ended (`usage_week_end`, known and unknown resets alike; the tick decides, the pure machine never
    does): it goes to the user with the stage and session remembered, so `chain-resume` continues that conversation. The
    one notice is the exhaustion's (`episode` names it), so the decision carries no per-chain alert. A pending `exit_wait`
    goes too, or `_dispatch` would resume the handed-over chain: only `chain-resume` restarts it."""
    x = _Ctx(chain, {}, now, {})
    c = x.c
    sid = stage_session(c, c["link"])
    stage = c["link"]
    for key in (*USAGE_RELEASE_KEYS, "usage_probe", "usage_probe_stuck", "exit_wait"):
        c.pop(key, None)
    if sid is not None:
        c["usage_cause"] = {"stage": stage, "session_id": sid, "at": now, "exhausted": episode}
    x.needs_user(USAGE_EXHAUSTED_REASON)
    x.d.actions = [a for a in x.d.actions if a.get("type") != "alert"]
    x.event("usage-exhausted", stage=stage)
    return _done(x)


def _exit_wait(x: _Ctx) -> bool:
    """A resume this chain called off because the session it had stopped was still exiting (`exit_wait`) is asked for
    again, and it is the only resume requested for that session: nothing else in the tick runs. The marker applies to its
    own stage and session only; a session that is busy again (someone revived it) or a marker of another stage drops it.
    After EXIT_WAIT_ATTEMPTS called-off tries the chain is `needs-user`. True when the tick was handled here."""
    c = x.c
    found = c.get("exit_wait")
    if found is None or c.get("intent") is not None or c["state"] == "waiting-capacity":
        return False  # (a usage-limited chain's resume that waits for an exit is this one's too)
    stage = found["stage"]
    own = stage_session(c, stage) == found["session_id"] and (c.get("link") == stage or c.get("waiting_link") == stage)
    facts = x.obs.get("session_facts")
    revived = isinstance(facts, dict) and facts.get("listed") is True and facts.get("kind") == "busy"
    if not own or revived:
        c.pop("exit_wait")
        x.event("exit-wait-dropped", stage=stage, why="the session is busy again" if own else "not this stage's session")
        return False
    if found["attempts"] >= EXIT_WAIT_ATTEMPTS:
        c.pop("exit_wait")
        x.event("exit-wait-gave-up", stage=stage, attempts=found["attempts"])
        x.needs_user(EXIT_WAIT_REASON)
        return True
    x.event("exit-wait-retry", stage=stage, attempts=found["attempts"])
    x.request("exit-wait", "resume", stage, found["record_id"], resume=copy.deepcopy(found["resume"]),
              on_launch=copy.deepcopy(found["on_launch"]), reuse=True, repair=copy.deepcopy(found.get("repair")))
    return True


def exit_wait_called_off(chain: dict, why: str, now: int) -> dict:
    """A resume called off after its session was stopped but not resumed (`StoppedNotResumed`): the launch is put back as
    any called-off launch (counters returned, the record usable again), and the chain keeps a "stopped by the chain for a
    resume" marker with the number of tries, the saved resume and the called-off intent's `record_id` and `on_launch`, so a
    later tick asks for the same resume again (charged when it commits)."""
    intent = chain.get("intent")
    resume = intent.get("resume") if isinstance(intent, dict) else None
    c = abort_intent(chain, why, now)
    if not isinstance(intent, dict) or intent.get("kind") != "resume" or not isinstance(resume, dict) \
            or not isinstance(resume.get("session_id"), str) or not isinstance(intent.get("stage"), str):
        return c
    previous = chain.get("exit_wait")
    same = isinstance(previous, dict) and previous.get("stage") == intent["stage"] \
        and previous.get("session_id") == resume["session_id"]
    c["exit_wait"] = {"stage": intent["stage"], "session_id": resume["session_id"],
                      "attempts": min(previous["attempts"] + 1, EXIT_WAIT_ATTEMPTS) if same else 1,
                      "resume": copy.deepcopy(resume), "record_id": intent.get("record_id"),
                      "on_launch": copy.deepcopy(intent.get("on_launch") or {})}
    if isinstance(intent.get("repair"), dict):
        c["exit_wait"]["repair"] = copy.deepcopy(intent["repair"])  # the repair that is charged when the resume commits
    return c


def resume_copied(chain: dict, now: int) -> dict:
    """`claude --resume` started a copy twice; every copy was stopped and the original was never resumed. Nothing is
    running untracked: the launch is given back like any refused one, and the chain waits for the user with a constant
    reason (the stopped ids go in the event the caller writes)."""
    c = fail_launch(chain, RESUME_COPIED_REASON, now)
    c["reason"] = RESUME_COPIED_REASON
    return c


def _dispatch(x: _Ctx) -> None:
    state = x.c["state"]
    if state in TERMINAL or state == "parked":
        return
    if "exit_wait" in x.c and _exit_wait(x):
        return
    if "pending_repair" in x.c and _pending_repair(x):
        return
    if state in ("needs-user", "blocked"):
        if _user_return(x):
            return  # the user answered in the stage's own session: the next tick watches it as a running chain
        if not _odd_stop_over(x) and not _split_stop_records(x):
            _stopped(x)
    elif state == "starting":
        _starting(x)
    elif state in WATCHING:
        _watching(x)
    elif state == "waiting-ui-push":
        _waiting_ui_push(x)
    elif state == "waiting-merge":
        _waiting_merge(x)
    elif state == "main-watch":
        _main_watch(x)
    elif state == "waiting-capacity":
        _waiting_capacity(x)
    elif state == "waiting-retry":
        _waiting_retry(x)
    elif state == "usage-limited":
        _usage_limited(x)
    else:
        x.needs_user(f"unknown state {state!r}")


def _stale_intent(x: _Ctx) -> bool:
    """A `launching` intent that was never confirmed: a crash between deciding and launching (or confirming) leaves a
    chain that waits forever and may hold a live session nobody tracks. Hand it to the user."""
    c = x.c
    intent = c.get("intent")
    if not isinstance(intent, dict) or intent.get("phase") != "launching" or c["state"] in (*TERMINAL, "needs-user",
                                                                                           "blocked", "parked"):
        return False
    decided = intent.get("decided_at")
    if not is_int(decided):
        x.needs_user("a launch was decided but its record is unreadable; check for a running chain session")
        return True
    if x.elapsed(decided) >= INTENT_GRACE:
        x.needs_user(f"a launch was decided but never confirmed; check for a session named {intent.get('name')}",
                     "a launch was never confirmed: check for an untracked session")
        return True
    return False


def _corrupt(chain: object, now: int, problems: list[str]) -> Decision:
    alert = {"type": "alert", "kind": "needs-you", "plan": "?", "stage": "?", "text": "a chain's saved state is unreadable"}
    event = {"ts": now, "event": "corrupt", "problems": problems}
    if isinstance(chain, dict) and chain.get("state") in TERMINAL:
        return Decision(chain=None, events=[event])  # a finished chain's bad file is not worth an alert every tick
    if isinstance(chain, dict) and isinstance(chain.get("chain_id"), str):
        fixed = copy.deepcopy(chain)
        fixed["state"], fixed["reason"] = "needs-user", ("unreadable chain state: " + "; ".join(problems))[:MAX_TEXT]
        fixed["intent"] = None if not isinstance(fixed.get("intent"), dict) else fixed["intent"]
        return Decision(chain=fixed, actions=[alert], events=[{**event, "chain": fixed["chain_id"]}])
    return Decision(chain=None, actions=[alert], events=[event])


def step(chain: object, obs: object, now: int, config: object) -> Decision:
    """Decide one pass over one chain. Never raises; anything unexpected is `needs-user` with no launch."""
    problems = chain_problems(chain)
    if problems or not isinstance(chain, dict) or not is_int(now):
        return _corrupt(chain, now if is_int(now) else 0, problems or ["bad clock"])
    x = _Ctx(chain, obs, now, config)
    try:
        if not _stale_intent(x):
            _dispatch(x)
    except Exception as exc:  # noqa: BLE001 - a crash in the machine must never read as "allowed"
        x = _Ctx(chain, {}, now, {})
        x.d.events.append({"ts": now, "chain": chain["chain_id"], "event": "internal-error",
                           "error": f"{type(exc).__name__}: {exc}"[:200]})
        x.needs_user("internal error in the state machine", "the chain machine failed on a chain")
    if x.c != chain and not x.clock_back:
        x.c["updated_at"] = now
    x.d.chain = x.c
    return x.d


# ----------------------------------------------------------------------------- closing finished sessions

STAGE_OVER = ("waiting-merge", "main-watch", "finished")  # nothing watches a session here: the last stage's session is over too


def _next_stage_queued(chain: dict) -> bool:
    """Is the current link's stage done and only the launch of a DIFFERENT next stage waiting for room?"""
    intent = chain.get("intent")
    if not (chain["state"] == "waiting-capacity" and isinstance(intent, dict) and intent.get("phase") == "queued"
            and intent.get("kind") == "launch" and intent.get("stage") in KNOWN_STAGES):
        return False
    if intent.get("from_observation") == "pr-merged-split":
        # the next split part (same stage, no trigger): the finished part's session closes unless the chain still waits on it
        return intent.get("stage") == chain["link"] and split_pending_of(chain) is None \
            and not isinstance(intent.get("from_split_pending"), dict)
    return intent.get("trigger") == chain["link"] and intent["stage"] != chain["link"]


def _after_merge_stopped(chain: dict) -> bool:
    """Is the chain stopped (needs-user or blocked) at the after-merge stage? That session already wrote its record, and
    the user's answer launches a new session, so it is over like a stage whose chain waits for a merge."""
    return chain["state"] in ("needs-user", "blocked") and chain["link"] == AFTER_MERGE


def closable_sessions(chain: dict, now: int, plan_over: bool = False) -> list[str]:
    """Full ids of this chain's own sessions whose stage ended at least CLOSE_AFTER ago: a later session of the chain
    took over, the chain only waits for a merge or is finished, or the next stage only waits for room (the finished
    session would hold the very room it needs). In every other state the session of the current link stays (it is being
    watched, or the user has to settle something in it). A cancelled chain, and a `needs-user`/`blocked` one whose plan
    landed or whose PR merged elsewhere (`plan_over`, read by the caller), has nothing left to watch: all its sessions
    are over (the close path still leaves one that is working, waiting for an answer or typed in)."""
    entries = [s for s in chain["sessions"] if isinstance(s.get("session_id"), str) and is_int(s.get("at"))]
    last_at = {s["session_id"]: index for index, s in enumerate(entries)}
    current = next((s["session_id"] for s in reversed(entries) if s.get("stage") == chain["link"]), None)
    out = []
    nothing_left = chain["state"] == "cancelled" or (plan_over and chain["state"] in ("needs-user", "blocked"))
    for sid, index in last_at.items():
        if is_int(entries[index].get("closed_at")):
            continue
        ended = [s["at"] for s in entries[index + 1:]]
        if chain["state"] in STAGE_OVER or nothing_left or _next_stage_queued(chain) or _after_merge_stopped(chain):
            ended.append(chain["state_since"])
        elif sid == current:
            continue
        if ended and now - min(ended) >= CLOSE_AFTER:
            out.append(sid)
    return out


def mark_closed(chain: dict, session_id: str, now: int, how: str = "stopped") -> dict:
    """The session is stopped or gone: it is not looked at again (a later resume adds a new, unmarked entry). `how` is
    `stopped` (the watcher stopped it) or `gone` (absent for GONE_TICKS_TO_CLOSE ticks); it is kept as `closed_by`.
    The session's newest entry also gets the stage-end stop mark (`stopped_inside` pending, `stop_attempts` 0) that
    `stage_chain_cleanup.run_stage_stops` acts on from a later tick; a shadow chain marks nothing."""
    c = copy.deepcopy(chain)
    closed = None
    for entry in c["sessions"]:
        if entry.get("session_id") == session_id and not is_int(entry.get("closed_at")):
            entry["closed_at"] = now
            entry["closed_by"] = how
            entry.pop("gone_ticks", None)
            closed = entry
    if closed is not None and not c["shadow"]:
        closed["stopped_inside"] = {"result": "pending"}
        closed["stop_attempts"] = 0
    return c


def note_gone(chain: dict, session_id: str) -> tuple[dict, int]:
    """The session was absent this tick: count one more consecutive tick on its newest entry. Returns the new chain and
    the count."""
    c = copy.deepcopy(chain)
    ticks = 0
    for entry in c["sessions"]:
        if entry.get("session_id") == session_id and not is_int(entry.get("closed_at")):
            ticks = (entry["gone_ticks"] if is_int(entry.get("gone_ticks")) else 0) + 1
            entry["gone_ticks"] = ticks
    return c, ticks


def clear_gone(chain: dict, session_id: str) -> dict:
    """The session is listed again: the count of consecutive absent ticks starts over."""
    c = copy.deepcopy(chain)
    for entry in c["sessions"]:
        if entry.get("session_id") == session_id:
            entry.pop("gone_ticks", None)
    return c


# ----------------------------------------------------------------------------- launch confirmation

def confirm_launch(chain: dict, short_id: str | None, now: int, session_id: str | None = None) -> dict:
    """The adapter launched (or resumed) and the session is listed: record it and clear the intent. `session_id` is
    the full id resolved from the session list (a launch). Returns a new chain."""
    c = copy.deepcopy(chain)
    intent = c.get("intent")
    if not isinstance(intent, dict) or intent.get("phase") not in ("launching", "launched"):
        return c
    if not (intent.get("on_launch") or {}).get("probe") and not (intent.get("resume") or {}).get("usage"):
        c["launches"].append(now)  # a probe or a usage resume is no launch: it never uses up the launch limits
    c.pop("exit_wait", None)  # a committed launch or resume ends the wait for a stopped session's exit
    c.pop("pending_repair", None)  # the repair launch is confirmed: it is carried by the session now
    if intent["kind"] == "launch":
        entry = {"stage": intent["stage"], "short_id": short_id, "session_id": session_id, "name": intent.get("name"),
                 "kind": "launch", "at": now}
    else:
        entry = {"stage": intent["stage"], "short_id": None, "session_id": (intent.get("resume") or {}).get("session_id"),
                 "name": intent.get("name"), "kind": "resume", "at": now}
        if (intent.get("resume") or {}).get("usage") is True:
            entry["usage"] = True  # a usage resume: only this kind can make the next limit a quick hit
    c["sessions"].append(entry)
    for key in intent.get("pop_keys") or []:  # a user's `chain-resume` of a stopped stage: its retry keys end with the launch
        if key in ("retry", "recheck_stage"):
            c.pop(key, None)
    if isinstance(intent.get("drop_repairs"), str) and isinstance(c.get("repairs"), dict):
        c["repairs"].pop(intent["drop_repairs"], None)  # a confirmed `chain-resume`: the stage's repair count starts again
        if not c["repairs"]:
            del c["repairs"]
    if intent.get("drop_held_repair") is True:
        c.pop("held_repair", None)
    if c.get("not_ready_key") == REPAIR_HELD_KEY:
        c["not_ready_key"] = c["not_ready_since"] = None  # the repair (or any launch) started: nothing is held
    c["intent"] = None
    c["updated_at"] = max(now, c["updated_at"])
    return c


def stop_split(chain: dict, why: str, now: int) -> dict:
    """A split launch called off for a reason only the user can settle (another session already opened the next part):
    the intent is put back like any called-off launch, then the chain waits for the user, who gets `why` as it is."""
    c = abort_intent(chain, why, now)
    c["state"], c["state_since"] = "needs-user", now
    c["reason"] = why[:MAX_TEXT]
    c["resume_to"] = "waiting-merge"
    c["stop_kind"] = {"kind": SPLIT_PUSHED, "since": now}  # after `abort_intent`, which may restore an older state_since
    c["updated_at"] = max(now, c["updated_at"])
    return c


def fail_launch(chain: dict, error: str, now: int) -> dict:
    """The adapter refused or failed: nothing was started. The chain waits for the user."""
    c = copy.deepcopy(chain)
    intent = c.get("intent")
    if isinstance(intent, dict) and intent.get("newly_used") and isinstance(intent.get("record_id"), str):
        c["used"].pop(intent["record_id"], None)  # the launch never happened: the record stays usable
    if isinstance(intent, dict) and intent.get("stage") == "pr-review-fixer":
        _give_back(c, intent)  # nothing started: the round and the commit mark are not spent
        if is_int(c.get("pr")):
            c["resume_to"] = "waiting-merge"
    elif isinstance(intent, dict) and ("retry" in (intent.get("on_launch") or {}) or "repair" in (intent.get("on_launch") or {})):
        _give_back(c, intent)  # a refused re-check or repair never burns one; the `retry`, `recheck_stage` and `pending_repair` keys stay
    recheck = (intent.get("resume") or {}).get("recheck") if isinstance(intent, dict) else None
    if isinstance(intent, dict) and isinstance(intent.get("from_usage"), dict) \
            and isinstance((intent.get("resume") or {}).get("session_id"), str):
        # a refused usage release (the stop failed): `chain-resume` takes the release path again, never a fresh launch
        c["usage_cause"] = {"stage": intent["stage"], "session_id": intent["resume"]["session_id"], "at": now}
    c["intent"] = None
    c.pop("exit_wait", None)  # a refused launch is a stop for the user: no automatic second try
    c["failures"].append({"at": now, "error": str(error)[:200], "kind": "launch"})
    if isinstance(intent, dict) and _main_fixer_launch_over(c, intent, f"launch failed: {error}"):
        c["state"], c["state_since"], c["reason"] = "main-watch", now, f"launch failed: {str(error)[:200]}"
        c["intent"], c["link"] = None, intent.get("from_link") if isinstance(intent.get("from_link"), str) else c["link"]
        c.pop("resume_to", None)  # never a way back to a PR watch
        c["updated_at"] = max(now, c["updated_at"])
        return c  # the main-branch watch ends as "fixer ended without a PR"; the user is not stopped
    c["state"], c["state_since"] = "needs-user", now
    c["reason"] = f"launch failed: {str(error)[:200]}"
    if isinstance(intent, dict) and not limit_stop_problems(intent.get("from_limit_stop")):
        # the failed launch was a resume of a limit stop: the stage wanted is still the one wanted, for this new stop
        c["limit_stop"] = {**copy.deepcopy(intent["from_limit_stop"]), "since": now}
    if recheck in (*RETRY_CAUSES, RECHECK_REPORTED) and isinstance(intent.get("resume", {}).get("session_id"), str):
        # the conversation may already be stopped: `chain-resume` reopens it (and only while this stop is the current one)
        c["launch_recheck"] = {"stage": intent["stage"], "session_id": intent["resume"]["session_id"],
                               "recheck": recheck, "since": now}
    else:
        c.pop("launch_recheck", None)
    _clear_repair_timer(c)
    c["updated_at"] = max(now, c["updated_at"])
    return c


def _clear_repair_timer(c: dict) -> None:
    """A launch that failed or has an unknown outcome ends the repair hour: a later fresh read starts it again, so it
    never raises "could not be started for an hour" for an hour that ran before the failed try."""
    if c.get("not_ready_key") == REPAIR_HELD_KEY:
        c["not_ready_key"] = c["not_ready_since"] = None


def abort_intent(chain: dict, why: str, now: int) -> dict:
    """A launch called off BEFORE `claude` ran (kill switch or mode change at the last read, sessions unlistable):
    put the chain back as it was, so the stage launches fresh once the cause is gone. Not a failure and not counted."""
    c = copy.deepcopy(chain)
    intent = c.get("intent")
    if not isinstance(intent, dict) or intent.get("phase") != "launching":
        return c
    rid = intent.get("record_id")
    if intent.get("newly_used") and isinstance(rid, str):
        c["used"].pop(rid, None)
    _give_back(c, intent)
    waiting = intent.get("from_split_pending")
    if isinstance(waiting, dict) and split_pending_of({"split_pending": waiting}) is not None:
        c["split_pending"] = copy.deepcopy(waiting)  # the wait for the earlier split session goes on with its own clock
    if not split_hold_problems(intent.get("from_split_hold")):
        c["split_hold"] = copy.deepcopy(intent["from_split_hold"])
    previous = intent.get("from_state")
    if previous in STATES:
        c["state"] = previous
        c["state_since"] = intent["from_state_since"] if is_int(intent.get("from_state_since")) else now
    if isinstance(intent.get("from_link"), str):
        c["link"] = intent["from_link"]
        c["link_since"] = intent["from_link_since"] if is_int(intent.get("from_link_since")) else now
    queued = intent.get("queued_intent")
    c["intent"] = queued if isinstance(queued, dict) and previous == "waiting-capacity" else None
    stopped = intent.get("from_reason")
    c["reason"] = stopped if isinstance(stopped, str) else f"launch aborted: {why}"[:MAX_TEXT]
    if isinstance(intent.get("from_waiting_link"), str):
        c["waiting_link"] = intent["from_waiting_link"]  # the stop's own question is found again on a retry
    if not limit_stop_problems(intent.get("from_limit_stop")):
        c["limit_stop"] = copy.deepcopy(intent["from_limit_stop"])  # the launch the limit refused is still the one wanted
    c["last_hold"] = None
    if isinstance(intent.get("from_usage"), dict):  # a release called off: the chain is still limited and the release still owed
        c.update(copy.deepcopy(intent["from_usage"]))
    if isinstance(intent.get("from_resume_to"), str):
        c["resume_to"] = intent["from_resume_to"]
    c["updated_at"] = max(now, c["updated_at"])
    return c


def release_is_owed(chain: dict, now: int) -> bool:
    """A usage-limited chain whose release slot has come and that is not refused by the idle guard: it is owed the next
    free place, so no other chain's launch takes it first (a fresh `starting` chain never jumps a released one)."""
    reset = chain.get("usage_reset_at")
    return chain.get("state") == "usage-limited" and is_int(reset) and chain.get("usage_refused") is None \
        and now >= _usage_due(chain)


def usage_next_try(chain: dict, next_probe: object, now: int) -> int | None:
    """The one definition of a held chain's next try. A known reset: the later of the reset plus the hold, the release
    slot and the quick-hit floor. None known: the later of the episode's next probe and the quick-hit floor (None when
    there is no probe time, i.e. no hold view). Never earlier than `now`: the texts write "the next tick" for a time
    that has passed."""
    floor = chain.get("usage_not_before")
    floor = floor if is_int(floor) else 0
    if is_int(chain.get("usage_reset_at")):
        found = _usage_due(chain)
    elif is_int(next_probe):
        found = max(next_probe, floor)
    else:
        return None
    return max(found, now)


def resume_pending(chain: dict, now: int) -> bool:
    """Is this held chain's usage resume still owed or being retried inside its week: it is refused, it waits out a
    quick-hit floor, or its known reset plus the hold has passed (every owed release, also one still waiting for its slot)?
    `release_is_owed` is narrower and stays the launch gate's test."""
    if chain.get("state") != "usage-limited" or now >= usage_week_end(chain, now):
        return False
    floor, reset = chain.get("usage_not_before"), chain.get("usage_reset_at")
    return chain.get("usage_refused") is not None or (is_int(floor) and floor > now) \
        or (is_int(reset) and now >= reset + USAGE_HOLD)


def usage_resumable(chain: object) -> bool:
    """Does `chain-resume` take the usage release path for this chain: a held (usage-limited) chain, or a chain the usage
    machinery stopped for the user (it saved the stage and session in `usage_cause`)?"""
    if not isinstance(chain, dict):
        return False
    cause = chain.get("usage_cause")
    return chain.get("state") == "usage-limited" or (
        chain.get("state") in ("needs-user", "blocked") and isinstance(cause, dict) and isinstance(cause.get("stage"), str)
        and isinstance(cause.get("session_id"), str))


def user_usage_release(chain: dict, now: int, release_at: int) -> Decision:
    """`chain-resume` on a held chain or a usage stop: the hold is over for this chain, and its release (stop a still
    listed session, resume the same conversation) is due at `release_at` (the caller spreads the episode's chains 90 s
    apart). The release starts a fresh week (`usage_since`). The tick does
    the stop and the resume; nothing is launched here, so never a fresh session."""
    x = _Ctx(chain, {}, now, {})
    c = x.c
    cause = c.pop("usage_cause", None)
    c.pop("usage_holds", None)
    c.update(usage_since=now, usage_quick_hits=0)  # the user's release starts a fresh week
    c.pop("usage_not_before", None)
    if c["state"] != "usage-limited":
        c["link"] = cause["stage"]
        c["usage_hit_at"] = cause.get("at") if is_int(cause.get("at")) else now
        c["held_state"] = "running"
        x.set_state("usage-limited", "resumed by the user: the limited session is resumed")
    reset = c.get("usage_reset_at")  # the user ended the hold: the reset no longer decides when the release is due
    c["usage_reset_at"] = min(reset, now - USAGE_HOLD) if is_int(reset) else now - USAGE_HOLD
    c["usage_release_at"] = release_at
    c.pop("usage_refused", None)
    x.event("usage-user-release", release_at=release_at)
    x.d.message = f"the limited session of {c['plan']} is resumed after {max(release_at - now, 0)} s"
    return _done(x)


def usage_release_refused(chain: dict, why: str, now: int) -> dict:
    """The idle guard refused a usage release (the session is open in a terminal, waiting, working or has background
    work): the release stays owed and is asked for again, with no cutoff: only the chain's week end (the tick) hands it
    to the user. `since` is the first refusal; a later one keeps it and only refreshes the text. `at` is the time of the last
    refused try (refreshed on every refusal): the probe order reads it."""
    c = abort_intent(chain, why, now)
    if c["state"] == "usage-limited":
        refused = c.get("usage_refused")
        since = refused["since"] if isinstance(refused, dict) and is_int(refused.get("since")) else now
        c["usage_refused"] = {"since": since, "why": _public(why, 120), "at": now}
    return c


def stop_step(chain: dict, check: object, now: int) -> Decision:
    """A plan-creator launch called off BEFORE `claude` ran because the step check, read again right before the call,
    said no (the user planned the step by hand, the master moved on). The intent is put back like any called-off launch,
    then the chain waits for the user with the notice that names the cause. The Decision carries the alert."""
    x = _Ctx(abort_intent(chain, "the step is no longer startable", now), {}, now, {})
    x.step_stopped(check)
    x.c["updated_at"] = max(now, x.c["updated_at"])
    x.d.chain = x.c
    return x.d


def _give_back(c: dict, intent: dict) -> None:
    """Return the counters a launch decision charged (round, resume, behind, commit mark) when nothing was started."""
    stage = intent.get("stage")
    for counter, amount in (intent.get("on_launch") or {}).items():
        if counter == "round" and is_int(amount):
            c["round"] = max(0, c["round"] - amount)
        elif counter == "resume" and is_int(amount) and isinstance(stage, str):
            c["resumes"][stage] = max(0, c["resumes"].get(stage, 0) - amount)
            if c["resumes"][stage] == 0:
                del c["resumes"][stage]
        elif counter == "clear_usage":
            c["usage_released"] = True
        elif counter == "main_run" and isinstance(c.get("main_run"), dict):
            c["main_run"].update(fixer_launched=False, run=None, owed=amount)  # the fixer never started: still owed
        elif counter == "probe":
            c.pop("usage_probe", None)  # the try never happened: it is not counted and the chain is limited as before
        elif counter == "retry" and is_int(amount) and isinstance(c.get("retry"), dict):
            c["retry"]["count"] = max(0, c["retry"]["count"] - amount)  # the key stays; only the charge goes back
        elif counter == "mark" and isinstance(amount, str):
            _marks(c).pop(amount, None)
        elif counter == "repair":
            given = intent.get("from_repair")  # the entry as it was before the charge; None: there was none
            if isinstance(given, dict) and isinstance(given.get("stage"), str):
                if isinstance(given.get("entry"), dict):
                    c.setdefault("repairs", {})[given["stage"]] = copy.deepcopy(given["entry"])
                elif isinstance(c.get("repairs"), dict):
                    c["repairs"].pop(given["stage"], None)
                    if not c["repairs"]:
                        del c["repairs"]
        elif counter == "behind" and isinstance(amount, str) and c["behind"].get(amount, 0) > 0:
            c["behind"][amount] -= 1
            if c["behind"][amount] <= 0:
                del c["behind"][amount]  # back to exactly what it was before the launch was decided


def park_after_error(chain: dict, error: str, now: int) -> dict | None:
    """The tick failed on this chain for a reason outside the machine (a store, adapter or code error). Returns the
    chain parked as `needs-user` with everything else kept (the intent above all, so nothing launches twice), or
    None when it is terminal or already with the user: nothing to change."""
    if chain.get("state") in TERMINAL or chain.get("state") == "needs-user":
        return None
    c = copy.deepcopy(chain)
    if not isinstance(c.get("failures"), list):
        c["failures"] = []
    c["failures"].append({"at": now, "error": str(error)[:200], "kind": "internal"})
    c["state"], c["state_since"] = "needs-user", now
    c["reason"] = f"internal error while checking this chain: {str(error)[:150]}"
    c["updated_at"] = max(now, c["updated_at"])
    return c


def unknown_launch(chain: dict, error: str, now: int, short_id: str | None = None) -> dict:
    """The adapter failed in a way that may have started a session (timeout, unreadable answer). The intent stays,
    so nothing launches again until the user has looked; the record stays marked as used. A short id that `claude`
    did print is saved, so a later tick can adopt the session once it is listed."""
    c = copy.deepcopy(chain)
    intent = c.get("intent")
    if isinstance(intent, dict) and isinstance(short_id, str) and intent.get("kind") == "launch":
        intent["phase"], intent["short_id"] = "launched", short_id
    c.pop("exit_wait", None)
    c["failures"].append({"at": now, "error": str(error)[:200], "kind": "launch"})
    if isinstance(intent, dict) and _main_fixer_launch_over(c, intent, f"launch outcome unknown: {error}"):
        c["state"], c["state_since"] = "main-watch", now  # the watch ends at the next pass; the intent keeps the session found
        c["reason"] = f"main-branch fixer launch outcome unknown: {str(error)[:200]}"
        c["updated_at"] = max(now, c["updated_at"])
        return c
    c["state"], c["state_since"] = "needs-user", now
    c["reason"] = f"launch outcome unknown, check for a running session: {str(error)[:200]}"
    _clear_repair_timer(c)
    c["updated_at"] = max(now, c["updated_at"])
    return c


# ----------------------------------------------------------------------------- user commands

def user_resume(chain: object, obs: object, now: int, config: object) -> Decision:
    """`chain-resume` on a needs-user or blocked chain. Launches the stage once more only when the record that
    authorized it is still current; otherwise it says what to run. A chain that cannot be resumed is returned
    unchanged with `held` and `message` set. Only the PR-watching re-entry writes `resumed_at`."""
    problems = chain_problems(chain)
    if problems or not isinstance(chain, dict) or not is_int(now):
        return Decision(chain=None, held="unreadable chain state", message="chain state is unreadable")
    state = chain["state"]
    if state in TERMINAL:
        return _refused(chain, "chain is over", "this chain is over; start a new one with chain-start")
    if state == "parked":
        return _resume_parked(chain, obs, now, config)
    if state not in ("needs-user", "blocked", "waiting-retry"):
        return _refused(chain, f"nothing to resume in state {state}", f"chain is {state}; nothing to resume")
    x = _Ctx(chain, obs, now, config)
    c = x.c
    c.pop("exit_wait", None)  # the user's own resume replaces the chain's waiting one (a refusal returns the chain unchanged)
    grant_allowance(c, obs, now)
    x.d.observation = "user-resume"
    if isinstance(c.get("pending_repair"), dict) and c.get("intent") is None:
        return _resume_pending_repair(x, chain, state)  # an admitted `push-again` that never launched: launch it now
    fixer_stop = c.get("link") == "pr-review-fixer" and is_int(c.get("pr")) and not c["was_shadow"]
    if c.get("resume_to") == "waiting-merge" or fixer_stop:
        # a fixer round that stopped for any reason (also a failed or unknown launch) goes back to watching the PR; an
        # unconfirmed fixer launch is dropped: the checkout guard still refuses a second fixer beside a live one
        c["intent"] = None if fixer_stop else c.get("intent")
        c["resumes"].pop("pr-review-fixer", None)
        c["resumed_at"] = now
        c["round"], c["signature"], c["not_ready_since"], c["resume_to"] = 0, None, None, None
        head_stop = c.get("not_ready_key") == "head-changed"  # a head the chain did not record is never accepted by resume
        for key in ("not_ready_key", "pr_head", "ready_head", "ready_url", "pr_polled_at", "pr_unavail_since",
                    "pr_unavail_alert_at", "stuck_notified", "ready_told_head", "ready_told_at", "ready_quiet", "ready_ci_steps"):
            if not (head_stop and key == "pr_head"):
                c[key] = None  # a fresh hour and a poll on the next tick
        x.set_state("waiting-merge", "resumed by the user")
        x.d.message = "back to watching the PR; nothing launched"
        return _done(x)
    after_merge = _after_merge_state(c) is not None  # the stage is known by its marker: a split's link is still split-pr
    stage = AFTER_MERGE if after_merge else (c["waiting_link"] or c["link"])
    waiting = waiting_session(chain)  # before `waiting_link` is cleared: the stage's own question, its session
    x.from_waiting_link = c["waiting_link"] if isinstance(c["waiting_link"], str) else None
    c["waiting_link"], c["resume_to"] = None, None
    if after_merge:
        done = _resume_after_merge_count(x, chain)
        if done is not None:
            return done
    stopped = None if after_merge else _fresh_limit_stop(x)
    if stopped is None:
        c["link"] = stage
    else:  # a launch limit stopped the chain: the stage its ready record asked for is the one this resume is about
        stage = stopped["stage"]
    if c["was_shadow"]:
        kind, rec, _why = _verdict(x, stage, any_session=True, since=c["link_since"])
        if kind == "current" and rec is not None:  # a newer current record for the waited-on link is the result
            c["state"] = "running"
            _advance(x, stage, rec, "user-resume")
            x.d.row_state = state
            return _done(x)
    # the user may have finished this very stage by hand since the stop: a valid, current, unused record of the stage,
    # written after the stop by any session, is the result and the chain moves on from it as from its own session's
    kind, rec, _why = _verdict(x, stage, any_session=True, since=c["state_since"] + 1)  # strictly after the stop
    if kind in ("current", "notcont") and rec is not None and rec["record_id"] not in c["used"]:
        for why, bad in (("mode is observe", x.obs.get("mode") != "live"),
                         ("kill switch is on or unreadable", x.obs.get("off") is not False),
                         ("config is corrupt", config.get("valid") is not True)):
            if bad:  # moving on from a record is a step of the chain: held exactly like a launch is
                return _refused(chain, why, f"held: {why}")
        c["state"] = "running"
        x.event("resume-took-record", stage=stage, record=rec["record_id"], result=rec["result"])
        if kind == "current":
            _advance(x, stage, rec, "user-resume")
            if isinstance(c.get("after_merge"), dict) and (x.d.launches or c["state"] == "waiting-capacity") \
                    and (x.d.launches and x.d.launches[-1].get("stage") == AFTER_MERGE
                         or (c.get("intent") or {}).get("stage") == AFTER_MERGE):
                c["after_merge"]["answered_at"] = x.now  # a launch from an accepted chain-resume follows the user's answer
        else:  # the user finished the stage and the result says stop: say so again, never run the stage a second time
            stopped_at = c["state_since"]
            _not_continuing(x, stage, rec, "user-resume")
            c["used"][rec["record_id"]] = x.now
            if c["state"] in ("needs-user", "blocked"):
                # the stop is the same stop: a second resume must find this record after it and refuse again,
                # never read it as "no result" and run the stage
                c["state_since"] = stopped_at
        x.d.row_state = state
        if x.d.held:  # kill switch, observe mode, usage hold...: nothing moved, the chain stays as it was
            return _refused(chain, x.d.held, f"held: {x.d.held}")
        return _done(x)
    if kind == "notcont" and rec is not None:  # (a used one: this resume already read it) the stage finished, stopping
        return _refused(chain, "the stage already ended with a stop",
                        f"{stage} was finished after the chain stopped and its result needs a decision; decide, then "
                        f"run {stage_command(chain, stage)} yourself")
    if kind == "bad" and not _why.startswith("no readable") and _why != f"{AFTER_MERGE} record is stale":
        # (a stale after-merge record is the one a new session replaces: it re-checks every box)
        # a record of this stage newer than the stop that cannot be trusted (malformed, stale, odd): it may be the
        # user's finished stage, so running the stage again could repeat it or push twice
        return _refused(chain, "a newer record of this stage cannot be read",
                        f"a record of {stage} written after the chain stopped cannot be used ({_public(_why, 100)}); "
                        f"check it, then run {stage_command(chain, stage)} yourself")
    if stopped is not None:
        return _resume_limit_stop(x, chain, state, stopped)
    if state == "waiting-retry":
        retry = chain["retry"]
        again = (retry["stage"], retry["session_id"], retry["cause"])
    else:
        again = recheck_session(chain)
    if again is not None:  # the stage's own conversation is asked to check again; never a fresh session beside it
        done = _resume_recheck(x, chain, state, again)
        if done is not None:
            return done
    elif fresh_push_cause(chain) is not None:
        x.event("resume-fresh-push", cause=fresh_push_cause(chain))  # a push that named its cause: a fresh git-push, below
    elif decision_stage(chain) is not None and _open_session(session_mode(x.obs.get("session_facts")),
                                                             x.obs.get("session_facts")):
        return _refused(chain, "the stage asked for a decision", _answer_in_chat(chain, decision_stage(chain)))
    named = named_stop_line(chain)
    if named is not None:  # the stage's session is open and can still go on: a fresh session beside it is never started
        return _refused(chain, "the stage's own session can still continue", named)
    conversation = x.obs.get("conversation")
    if waiting is not None and x.obs.get("session_gone") is True \
            and isinstance(conversation, dict) and conversation.get("found") is True:
        # the stage's session was retired while it waited on its question: reopen that conversation and ask again. No
        # authorizing record is needed (nothing new starts), the launch gates apply as for any launch
        x.d.row_state = state
        x.request("user-resume", "resume", stage, None,
                  resume={"session_id": waiting[1], "ask_again": True, "by_user": True})
        if x.d.held and not x.d.launches and c["state"] == state:
            return _refused(chain, x.d.held, f"held: {x.d.held}")
        return _done(x)
    found = _prereq(x, stage) if stage not in (FIRST_STAGE, "plan-reviewer") else ("", {})
    if isinstance(found, str) or (stage == "plan-reviewer" and x.obs.get("plan_ok") is not True) \
            or (stage == FIRST_STAGE and c["from_stage"] != FIRST_STAGE):
        return _refused(chain, "the record that authorizes this stage is no longer current",
                        f"cannot relaunch {stage}; run {stage_command(chain, stage)} yourself")
    prereq, rec = found
    if stage == "git-push" and prereq == "run-plan" and rec is not None \
            and (not _pushable(rec) or _push_exists(x, rec)):  # never unapproved UI work or a second push
        return _refused(chain, "the chain does not push this branch",
                        f"the push is yours: run {stage_command(chain, stage)} yourself")
    if stage == "git-push" and prereq == "run-plan" and rec is not None:
        _remember_approval(c, rec)
    x.d.row_state = state
    if after_merge:
        c["after_merge"]["answered_at"] = x.now  # the one session this launch starts follows the user's answer
    x.request("user-resume", "launch", stage, rec.get("record_id") if rec else None, trigger=prereq or None, reuse=True)
    if x.d.held and not x.d.launches and c["state"] == state:
        return _refused(chain, x.d.held, f"held: {x.d.held}")
    if after_merge and c["state"] in ("needs-user", "blocked"):
        c["after_merge"].pop("answered_at", None)  # nothing was started: the answer is not spent
    return _done(x)


def _resume_pending_repair(x: _Ctx, chain: dict, state: str) -> Decision:
    """`chain-resume` on a chain whose `push-again` was admitted (`pending_repair`) but never launched (a stop came
    between): the user saying go on launches that repair, charged as usual, from the saved folder and branch. The old
    sessions must be idle (the repair is held otherwise, and the resume says so)."""
    c, pending = x.c, x.c["pending_repair"]
    ready, stops, _asking = _fresh_repair_wait(x)
    if not ready:
        return _refused(chain, "the session being repaired is not idle", "held: the session being repaired is not idle")
    x.d.row_state = state
    _request_repair(x, "push-again", "split-pr", pending["record_id"], None, _pending_info(pending), stops)
    if x.d.held and not x.d.launches and c["state"] == state:
        return _refused(chain, x.d.held, f"held: {x.d.held}")
    return _done(x)


def _fresh_limit_stop(x: _Ctx) -> dict | None:
    """The chain's `limit_stop` when it is the stop this `chain-resume` is about and the record that asked for the launch
    still holds: well formed, `since` equal to the stop's `state_since`, a trigger and record id named, no stage question
    pending, and that very record still the current, unused one for the trigger (judged for any session: a session outside
    the chain may have written it). None otherwise: the stopped stage is resumed as it always was (fail closed)."""
    c = x.c
    found = c.get("limit_stop")
    if limit_stop_problems(found) or found["since"] != c["state_since"] or x.from_waiting_link is not None \
            or found["trigger"] is None or not isinstance(found["record_id"], str):
        return None
    kind, rec, _why = _verdict(x, found["trigger"], any_session=True, since=0)
    if kind != "current" or rec is None or rec["record_id"] != found["record_id"] or rec["record_id"] in c["used"]:
        return None
    return found


def _resume_limit_stop(x: _Ctx, chain: dict, state: str, stopped: dict) -> Decision:
    """`chain-resume` after a launch limit: the stage the still-current record asked for is launched, with the guards the
    chain's own launch of it would have had. A held resume leaves the chain (and its `limit_stop`) as it was."""
    c = x.c
    stage, trigger = stopped["stage"], stopped["trigger"]
    rec = _verdict(x, trigger, any_session=True, since=0)[1]
    if stage == "plan-reviewer" and x.obs.get("plan_ok") is not True:
        return _refused(chain, "the plan is no longer open and parseable",
                        f"cannot launch {stage}: the plan is not open and parseable; run {stage_command(chain, stage)} yourself")
    if rec is None:
        return _refused(chain, "the record that authorizes this stage is no longer current",
                        f"cannot relaunch {stage}; run {stage_command(chain, stage)} yourself")
    if stage == "git-push" and trigger == "run-plan":
        if not _pushable(rec) or _push_exists(x, rec):  # never unapproved UI work or a second push
            return _refused(chain, "the chain does not push this branch",
                            f"the push is yours: run {stage_command(chain, stage)} yourself")
        _remember_approval(c, rec)
    x.d.row_state = state
    x.event("resume-after-limit", stage=stage, record=rec["record_id"], limit=stopped["kind"])
    x.request("user-resume", "launch", stage, rec["record_id"], trigger=trigger, on_launch=stopped["on_launch"] or None,
              reuse=True)
    if x.d.held and not x.d.launches and c["state"] == state:
        return _refused(chain, x.d.held, f"held: {x.d.held}")
    return _done(x)


def _answer_in_chat(chain: dict, stage: str | None) -> str:
    sid = stage_session(chain, stage) if stage else None
    return f"{stage} needs a decision; answer it in its chat" + (f" (session {_public(sid[:8], 8)})" if sid else "")


def _recheck_refusal(mode: str, stage: str, short: str, named_hung: bool) -> str:
    """The sentence of a `chain-resume` that is refused because the session cannot be continued right now."""
    if mode == "working":
        return f"the {stage} session {short} is still working; nothing resumed. Let it finish, or stop it first"
    if mode == "terminal":
        return f"the {stage} session {short} is open in your terminal; continue it there"
    if mode == "waiting":
        return f"the {stage} session {short} is waiting for your answer in its chat; answer it there"
    if mode == "live-work":
        if named_hung:
            return f"its background job is still running; check it in session {short}"
        return f"the {stage} session {short} still has background work running; nothing was stopped or resumed"
    return f"the {stage} session {short} could not be read just now; nothing was stopped or resumed. Try again"


def _resume_recheck(x: _Ctx, chain: dict, state: str, again: tuple[str, str, str]) -> Decision | None:
    """`chain-resume` on a stop whose stage's own conversation can be asked to check again (`recheck_session`, or a
    `waiting-retry` chain): an open idle session is stopped and resumed (never a second session beside it), an ended one
    is reopened with the same prompt. A session that is busy, open in a terminal, waiting on a question, still running its
    background job or unreadable is never touched: the chain-resume is refused. None = the conversation is gone and not
    found: the caller goes on as it did before (a `waiting-retry` chain is refused here instead)."""
    stage, sid, recheck = again
    facts = x.obs.get("session_facts")
    mode = session_mode(facts)
    short = _public(sid[:8], 8)
    if mode == "gone":
        if state == "waiting-retry":
            return _refused(chain, "its conversation could not be reopened",
                            f"the {stage} conversation {short} could not be reopened; check it yourself")
        return None
    if mode not in ("continue", "reopen"):
        named = named_stop_line(chain) if mode == "unread" else None  # the stop's own instruction, as Step 2 worded it
        return _refused(chain, f"the session cannot be continued ({mode})",
                        named or _recheck_refusal(mode, stage, short, chain.get("reason") == HUNG_SESSION))
    c = x.c
    on_launch = None
    rid = None
    if state == "waiting-retry":
        rid, on_launch = c["retry"]["record_id"], {"retry": 1}  # the same resume the tick makes: the count is charged
    else:
        kind, rec, _why = _verdict(x, stage, any_session=True, since=0)
        if kind == "notcont" and rec is not None and rec["session_id"] == sid:
            rid = rec["record_id"]  # marked used with the request, so it stays history while the session answers
    x.event("chain-resume-recheck", stage=stage, session=short, mode=mode, recheck=recheck, state=state,
            background_live=(facts.get("background") or {}).get("live") if isinstance(facts, dict) else None)
    x.d.row_state = state
    x.request("user-resume", "resume", stage, rid, resume={"session_id": sid, "recheck": recheck}, on_launch=on_launch,
              reuse=True)
    if x.d.held and not x.d.launches and c["state"] == state:
        return _refused(chain, x.d.held, f"held: {x.d.held}")
    return _done(x)


def _resume_after_merge_count(x: _Ctx, chain: dict) -> Decision | None:
    """`chain-resume` on an after-merge chain, before anything else: the plan's items now. None = go on to the launch."""
    info = x.obs.get("after_merge")
    count = info.get("count") if isinstance(info, dict) else None
    if not is_int(count) or count < 0:
        error = _public(info.get("error") if isinstance(info, dict) else None, 120) or "the plan could not be read"
        return _refused(chain, "the plan's after-merge items cannot be read", f"cannot read the plan's after-merge items: {error}")
    if count == 0 and x.c.get("intent") is not None:  # never end a chain whose earlier launch may still start
        return _refused(chain, "an earlier launch is still unconfirmed", "held: an earlier launch is still unconfirmed")
    if count == 0:  # the user did them (or they were ticked by hand): nothing is left to check
        x.event("after-merge-clear", pr=x.c["after_merge"]["pr"])
        x.set_state("finished", "after-merge: nothing left to check", "after-merge checks are done: nothing is left to check")
        x.d.message = "no after-merge items are left; the chain is finished, nothing launched"
        return _done(x)
    return None


def _resume_parked(chain: dict, obs: object, now: int, config: object) -> Decision:
    """`chain-resume` on a parked chain: the same conversation is resumed with the ask-again prompt (prompt only). It
    is not a crash retry and is not counted as one. `obs["conversation"]` says whether the conversation still exists
    ({"found": True|False|None}); when it is gone or unknown nothing is resumed and the stage's own command is named."""
    sid = chain.get("parked_session")
    stage = chain["link"]
    if not isinstance(sid, str) or not sid:
        return _refused(chain, "parked", "this parked chain has no saved session; run "
                        f"{stage_command(chain, stage)} yourself")
    conversation = obs.get("conversation") if isinstance(obs, dict) else None
    found = conversation.get("found") if isinstance(conversation, dict) else None
    if found is not True:
        why = "the conversation is gone" if found is False else "the conversation could not be checked"
        return _refused(chain, why, f"{why}; the chain stays parked. Run {stage_command(chain, stage)} yourself")
    if chain.get("park_raced") is True and not (isinstance(obs, dict) and obs.get("confirmed") is True):
        why = ("the park raced with activity: you may have answered, and the resume prompt would say the question was "
               "not answered. Open the conversation first. If you have looked and want the question asked again anyway, "
               f"run {resume_command(chain, confirm=True)} (confirming skips this check)")
        return _refused(chain, "park raced", why)
    x = _Ctx(chain, obs, now, config)
    grant_allowance(x.c, obs, now)
    x.d.observation = "user-resume"
    x.d.row_state = "parked"
    x.request("user-resume", "resume", stage, None, resume={"session_id": sid, "ask_again": True, "by_user": True})
    if x.d.held and not x.d.launches and x.c["state"] == "parked":
        return _refused(chain, x.d.held, f"held: {x.d.held}")
    return _done(x)


def breaker_failures(chains: list[dict], now: int, after: int = 0) -> list[int]:
    """Times of the failed launches (of any chain) in the last BREAKER_WINDOW seconds and newer than `after`. A failure
    stamped in the future (the clock went back) still counts. Internal errors are not launch failures."""
    out = []
    for chain in chains:
        failures = chain.get("failures")
        for failure in failures if isinstance(failures, list) else []:
            if isinstance(failure, dict) and failure.get("kind") == "launch" and is_int(failure.get("at")) \
                    and failure["at"] > after and now - failure["at"] < BREAKER_WINDOW:
                out.append(failure["at"])
    return sorted(out)


def _refused(chain: dict, held: str, message: str) -> Decision:
    return Decision(chain=copy.deepcopy(chain), held=held, message=message, observation="user-resume",
                    row_state=chain["state"])


def _done(x: _Ctx) -> Decision:
    x.c["updated_at"] = max(x.now, x.c["updated_at"])
    x.d.chain = x.c
    return x.d


def resume_command(chain: dict, confirm: bool = False) -> str:
    """The exact command that lets this chain go on. Plain by default: every check stays on. `confirm=True` only for a
    refusal that `--confirm` can really override (a held split gate, another pushed part, a parked race)."""
    return f"make chain-resume PLAN={chain['repo']}/{chain['plan']}" + (" CONFIRM=1" if confirm else "")


GONE_LINE_STAGES = ("plan-reviewer", "run-plan")  # the stages whose text says "settle it in its chat" (and gets this line)


def gone_line(chain: dict, public: bool = False) -> str:
    """What to do once the chat of a stopped stage was closed by Claude Code: the one wording the surfaces of the
    `GONE_LINE_STAGES` stages share (`chain-ls`, `chain-show`, the window, the overview, the reminder); a plan-creator
    chain keeps its own text everywhere, the reminder included. `chain-resume` falls back to a fresh launch when the
    conversation is not found, so it never promises an unconditional reopen. `public` drops the apostrophe, which the
    Discord text filter would turn into a space."""
    stage = "the stage chat" if public else "the stage's chat"
    return f"{stage} was closed: run {resume_command(chain)} (reopens it with its question when it can)"


def gone_notice(chain: dict) -> str:
    """The reminder text of a stopped stage whose chat was closed: `<stage> needs you` / `<stage> is blocked`, then
    `gone_line`. Built from the chain, never edited from the stored text."""
    waiting = waiting_session(chain)
    stage = waiting[0] if waiting else str(chain.get("link"))
    line = gone_line(chain, public=True)
    return f"{stage} {'needs you' if chain.get('state') == 'needs-user' else 'is blocked'}. {line[0].upper()}{line[1:]}"


def duration_words(seconds: int) -> str:
    """`172800` -> `48 hours`, `5400` -> `90 minutes` (the parking wait, as configured)."""
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours} hour" + ("" if hours == 1 else "s")
    return f"{seconds // 60} minutes"


def stage_command(chain: dict, stage: str) -> str:
    if stage == "pr-review-fixer" and chain.get("pr_repo_dir") and chain.get("pr_branch"):
        return f"/pr-review-fixer --ci {chain['pr_repo_dir']}:{chain['pr_branch']} --plan {chain['repo']}/{chain['plan']}"
    return "/git-push <repo>:<branch>" if stage == "git-push" else f"/{stage} {chain['repo']}/{chain['plan']}"


def convert_shadow_chain(chain: object, now: int) -> dict | None:
    """`live --confirm`: a shadow chain becomes needs-user with the reason; None when it is not a shadow chain or is
    already over. Never launches."""
    if chain_problems(chain) or chain["shadow"] is not True or chain["state"] in TERMINAL:  # type: ignore[index]
        return None
    c = copy.deepcopy(chain)
    assert isinstance(c, dict)
    c["waiting_link"] = c["link"]
    c["shadow"], c["was_shadow"] = False, True
    c["state"], c["state_since"] = "needs-user", now
    c["reason"] = f"shadow chain; run {resume_command(c)} to continue it live"
    c["updated_at"] = max(now, c["updated_at"])
    return c


def dumps(chain: dict) -> str:
    return json.dumps(chain, indent=2, sort_keys=True) + "\n"
