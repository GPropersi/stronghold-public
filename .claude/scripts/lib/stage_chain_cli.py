#!/usr/bin/env python3
"""Command line of stage-chain.sh: start, list, pause, resume and cancel a stage chain (stdlib only).

    stage_chain_cli.py start <repo>/<plan> [--from STAGE] [--check | --practice]
    stage_chain_cli.py plan <repo>/<plan> --request <file> [--check]
    stage_chain_cli.py ls [--json | --masters [--json]] | show REF | cancel REF | resume REF
                                           (REF: chain id, <repo>/<plan>, or for a master run its m-... id or <repo>/<master>)
    stage_chain_cli.py leave REF [--reason TEXT] | after-merge <repo>/<plan>   (the after-merge stage's two user commands)
    stage_chain_cli.py off [--stop] | on | mode | live [--confirm] | observe
    stage_chain_cli.py queue list [--json] | add <repo>/<plan> [--from S] [--request F] [--after P,...] [--hold R] [--at N]
                       | remove ID | move ID N | hold ID REASON | release ID | repair     (the start queue)
    stage_chain_cli.py policy <repo>/<plan> [--session ID]
    stage_chain_cli.py tick
    stage_chain_cli.py test-alert

`tick` (one pass over every active chain, run by the watcher each minute) and `resume` are the only commands that
start or resume sessions, and `off --stop` the only one that stops them, always through the session adapter. A launch
saves its intent to disk before the adapter runs and re-reads the kill switch and the mode right before the `claude`
call. See stage-chain.sh --help for exit codes.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import plan_deps  # noqa: E402
import plan_parse  # noqa: E402
import push_gate  # noqa: E402
import stage_chain  # noqa: E402
import stage_chain_alerts as alerts  # noqa: E402
import stage_chain_background  # noqa: E402
import stage_chain_cleanup as cleanup  # noqa: E402
import stage_chain_deploy as deploy  # noqa: E402
import stage_chain_landing as landing  # noqa: E402
import stage_chain_master as masters  # noqa: E402
import stage_chain_memory  # noqa: E402
import stage_chain_orphans as orphans  # noqa: E402
import stage_chain_pr  # noqa: E402
import stage_chain_queue as squeue  # noqa: E402
import stage_chain_queue_doc as qdoc  # noqa: E402
import stage_chain_queue_edit as qedit  # noqa: E402
import stage_chain_sessions  # noqa: E402
import stage_chain_steps  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_chain_usage as stage_usage  # noqa: E402
import stage_chain_void as void  # noqa: E402
import stage_chain_windows as cw  # noqa: E402
import stage_chain_world as world  # noqa: E402
import stage_result  # noqa: E402
import stronghold_landed  # noqa: E402
from stage_chain_text import (  # noqa: E402,F401  (moved; same names)
    age,
    master_next_action,
    master_where,
    next_action,
    step_total,
    unconfirmed_launch,
)
from stage_chain_usage_hold import (  # noqa: E402,F401  (moved; same names)
    HOLD_FOREVER,
    MODEL_RATE_TYPES,
    PLAN_REVIEWER,
    usage_hold_stages,
    usage_hold_until,
    usage_models,
)
from stage_chain_void import cmd_void_split, read_launch_lines  # noqa: E402

OK, DENIED, USAGE = 0, 1, 2
NO_PLAN, ACTIVE_CHAIN, OFF_PRESENT, NO_ALERTS, OBSERVE_MODE, STARTED, CHAIN_CALLER, NO_RECORD = 3, 10, 11, 12, 13, 14, 15, 16
LOCK_BUSY, BAD_STATE, NO_CHAIN, REFUSED, NOTHING, NEEDS_CONFIRM, ALERT_FAILED = 17, 18, 19, 20, 21, 22, 23
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CHAIN_ID = re.compile(r"^c-\d+-[0-9a-f]{8}$")
NOT_STARTED_VALUES = ("", "-", "n/a", "none", "null")
NOT_A_BRANCH = ("n/a", "tbd", "none", "-", "--", "main", "master")
# A fixer session is granted its policy only while its own round is the chain's current one.
FIXER_POLICY_STATES = ("running", "waiting-user", "usage-limited")
SAFE_ARG = stage_result.SAFE_ARG
TICK_BUDGET = 90  # seconds for the whole tick, alerts included; each adapter call has its own cap (60 s launch, 20 s others)
TICK_TIMEOUT = 24  # exit of a tick ended by its own watchdog
LAUNCH_ROOM_SHARE = 7 / 9  # a launch or resume starts only with this share of the budget left (70 s of 90)
ALERT_RESERVE_SHARE = 1 / 3  # no new chain pass starts in the last third of the budget: the alert round needs it
GAP_REPORT_AFTER = 600  # a heartbeat older than this at the next tick is a gap worth reporting
CRON_LOG_MAX = 2 * 1024 * 1024
DEADMAN_STALE = 600  # a heartbeat older than this with a chain to watch is a stopped watcher
LISTING_ALERT_AFTER = 5  # ticks in a row without a session listing before the user is told
DEADMAN_RECHECK = 75  # a stale heartbeat is looked at again after this many seconds (the unit allows 120) before alerting
DEADMAN_UPTIME = 600 # the deadman does nothing until the host has been up this long
DEADMAN_REPEAT = 6 * 3600  # a stopped watcher that stays stopped is alerted again after this long
APPLY_MIN_LEFT = 3.0  # the second pass steps its chains unless the tick has less than this left
APPLY_LOCK_WAIT = 5.0 # the second pass of a tick waits this long for the state lock, then leaves its answers for next time
PR_CURSOR = "pr-cursor"  # which chain's PR was read first last time (a slow one is not always first)
TICK_LOCK_WAIT = 1.0 # a tick that finds the lock held exits: the earlier one ran into this minute
CI_STEPS_MAX, CI_STEP_NAME_MAX = 5, 100  # how many `[ci: ...]` steps of a plan are looked up on its PR
RESOLVE_TRIES, RESOLVE_PAUSE = 3, 1.0  # looks for a launched session in the list before leaving it to the next tick
CRASH_EXIT = 99
# The named steps of a launch, in order. STAGE_CHAIN_CRASH_AFTER=<step> (test seam) exits the process right after one.
# `master-cancelled`: the cancel of a master run wrote the run and not yet its chain (`cancel_master`).
CRASH_STEPS = ("intent-saved", "off-read", "launched", "id-saved", "listed", "confirmed", "master-cancelled", "queue-started")
PARK_CRASH_STEPS = ("park-checked", "park-stopped")  # the same seam, inside a park: before the stop and right after it
REFUSAL_NOTE_MAX = 2048  # a note is a few fields: anything larger is not one
SPLIT_KEYS = ("split", "split_handoff", "split_branch", "split_pending")  # what a voided split no longer is
CHOICE_STAGES = ("plan-creator", "plan-reviewer", "run-plan", "git-push")


def crash_point(step: str) -> None:
    if stage_result.seam_env("STAGE_CHAIN_CRASH_AFTER") == step:
        os._exit(CRASH_EXIT)


class Refusal(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Unanswered(Refusal):
    """The step check could not be answered (it failed or gave no answer): not a no about the entry, so the start queue
    holds for a tick instead of marking it."""


def say(text: str = "") -> None:
    print(text)


def fail(code: int, message: str) -> int:
    print(f"stage-chain: {message}", file=sys.stderr)
    return code


# ----------------------------------------------------------------------------- observation helpers

def check_record(plan_arg: str, stage: str) -> dict:
    """`stage-result.sh check <plan> --stage S --json`, in process. Anything odd reads as `malformed`."""
    args = argparse.Namespace(plan=plan_arg, stage=stage, session=None, after=None, json=True)
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            stage_result.cmd_check(args)
        data = json.loads(buffer.getvalue())
    except Exception as exc:  # noqa: BLE001 - never let a crash read as a verdict
        return {"status": "malformed", "exit": 5, "reasons": [f"check failed: {type(exc).__name__}"], "record": None}
    return data if isinstance(data, dict) else {"status": "malformed", "exit": 5, "reasons": ["bad check output"],
                                                "record": None}


def open_plan(plan_arg: str, completed_ok: bool = False) -> tuple[Path, object] | str:
    """(plan path, parsed plan) for an open plan that parses, or why not. `completed_ok` also takes a completed one."""
    try:
        bucket, name = stage_result.split_plan_arg(plan_arg)
        path = stage_result.find_plan(bucket, name)
    except (stage_result.Usage, stage_result.Ambiguous) as exc:
        return str(exc)
    if path is None:
        return f"plan not found: {plan_arg}"
    if path.parent.parent.name != "open" and not completed_ok:
        return f"{plan_arg} is not an open plan"
    try:
        doc = plan_parse.parse_plan(path)
    except Exception as exc:  # noqa: BLE001
        return f"plan does not parse: {type(exc).__name__}"
    if not doc.steps:
        return f"{plan_arg} has no steps"
    return path, doc


def read_capacity(chain: dict | None = None, listing: list[dict] | None = None) -> bool | None:
    """Can one more chained session start? `wt-capacity.sh <repo-dir> --json` with `suites_ceiling` above 0 where the
    repo has one, at least 3 GB MemAvailable, and fewer than 15 live Claude sessions. None (unmeasured) reads as "not
    enough" in the state machine, so a launch is queued, never started on a guess.

    Under the test seams the answer is `STAGE_CHAIN_CAPACITY` (`ok` or `full`), and unmeasured when it is not set."""
    if stage_result.test_mode():
        return {"ok": True, "full": False}.get(stage_result.seam_env("STAGE_CHAIN_CAPACITY") or "")
    repo_dir = None
    if chain is not None and chain["repo"] != "stronghold":
        found = stage_result.find_repo_dir(chain["repo"])
        if found is None:
            return None
        repo_dir = found[1]
    return world.measure_capacity(listing, repo_dir)


def safe_capacity(chain: dict, listing: list[dict] | None) -> bool | None:
    """`read_capacity` that cannot abort a tick: an exception reads as unmeasured (so a launch is queued, never started
    on a guess) and is logged on change, then at most hourly."""
    try:
        return read_capacity(chain, listing)
    except Exception as exc:  # noqa: BLE001 - the answer is "unknown", which every caller treats as "not enough"
        text = f"capacity could not be read: {type(exc).__name__}: {alerts.URL_RE.sub('link', stage_result.mask(' '.join(str(exc).split())))[:120]}"
        stamp = store.now()
        if store.should_log(f"capacity:{chain['repo']}", text, stamp):
            print(f"stage-chain: {text}", file=sys.stderr)
            store.append_events_quietly([{"ts": stamp, "event": "capacity-error", "repo": chain["repo"], "error": text}])
        return None


def safe_list(adapter: stage_chain_sessions.Sessions) -> list[dict] | None:
    """The session list, or None when it cannot be read (the adapter logged why). Never a guess."""
    try:
        data = adapter.list()
    except Exception:  # noqa: BLE001 - an unreadable list is "unknown", which every caller treats as "wait"
        return None
    return data if isinstance(data, list) else None


_UNSET = object()


def build_observations(chain: dict, chains: list[dict], stamp: int, listing: list[dict] | None = None,
                       capacity: object = _UNSET, step_gate: stage_chain_steps.StepGate | None = None,
                       resuming: bool = False) -> dict:
    """What a caller can see now. The tick adds the session observation; a CLI command leaves it unknown.

    `step_ok` (the step check of a master step's chain) is added only for a plan-creator launch decision (see
    `stage_chain_steps.wanted`); every other chain's observations lack the key and build no resolver."""
    obs = _observations(chain, chains, stamp, listing, capacity)
    if stage_chain_steps.wanted(chain, resuming):
        obs["step_ok"] = stage_chain_steps.check_chain(step_gate, chain)
    return obs


def _observations(chain: dict, chains: list[dict], stamp: int, listing: list[dict] | None, capacity: object) -> dict:
    plan_arg = f"{chain['repo']}/{chain['plan']}"
    stages = {chain["link"], chain.get("waiting_link"), stage_chain.PREREQ.get(chain["link"]), "git-push", "split-pr",
              "plan-reviewer"}
    stopped = chain.get("limit_stop")
    if isinstance(stopped, dict):  # a launch-limit stop: the stage it wanted and the record that asked for it are judged too
        stages.update(stopped[key] for key in ("stage", "trigger") if isinstance(stopped.get(key), str))
    if chain.get("from_stage") == stage_chain.FIRST_STAGE:
        stages.add(stage_chain.FIRST_STAGE)  # the plan may not exist yet: its record reads `missing`
    if isinstance(chain.get("after_merge"), dict):
        stages.add(stage_chain.AFTER_MERGE)  # a split chain still linked to split-pr reads the stage's record too
    launches, others = store.global_counts(chains, chain["chain_id"], stamp)
    obs = {
        "off": store.read_off(), "mode": store.read_mode(), "last_tick_at": store.read_heartbeat(),
        "records": {stage: check_record(plan_arg, stage) for stage in sorted(s for s in stages if s)},
        "plan_ok": not isinstance(open_plan(plan_arg), str),
        "capacity": safe_capacity(chain, listing) if capacity is _UNSET else capacity, "other_active": others,
        "launches_24h": launches, "session": None, "pr": None, "usage_hold_until": usage_hold_until(),
        "usage_hold_stages": usage_hold_stages(), "usage_slots_taken": usage_slots_taken(chains, chain["chain_id"], stamp),
        "usage_releases_waiting": sum(1 for c in chains if c["chain_id"] != chain["chain_id"] and stage_chain.release_is_owed(c, stamp)),
        "usage_probe_turn": stage_usage.probe_turn(chains, chain, stamp),
    }
    note = read_refusal_note(chain) if chain["link"] == "run-plan" and chain["state"] not in stage_chain.TERMINAL else None
    if note is not None:
        obs["refusal"] = note
    if chain["repo"] != "stronghold" and chain["state"] not in stage_chain.TERMINAL:
        obs["after_merge"] = after_merge_observation(chain)  # every path that builds an observation gets it
    elif chain["state"] not in stage_chain.TERMINAL:
        obs["stronghold_after_merge"] = stronghold_after_merge(chain)  # only counted: the stage itself never starts
    return obs



def read_refusal_note(chain: dict) -> dict | None:
    """The refusal note of the chain's current `run-plan` session (`stage_result.write_refusal_note`), or None. Bounded
    size, schema, stage, session id and the one fixed `cause` are all checked; anything else is ignored and logged, never
    acted on. A missing note is the normal case and is not logged."""
    sid = stage_chain.stage_session(chain, "run-plan")
    if sid is None:
        return None
    path = stage_result.refusal_note_path(chain["repo"], chain["plan"], sid)
    if path is None:
        return None
    try:
        if path.stat().st_size > REFUSAL_NOTE_MAX:
            stage_result.log(f"refusal note of {chain['chain_id']} ignored: too large")
            return None
        note = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        stage_result.log(f"refusal note of {chain['chain_id']} ignored: cannot be read ({type(exc).__name__})")
        return None
    ok = isinstance(note, dict) and note.get("schema") == 1 and note.get("stage") == "run-plan" \
        and note.get("session_id") == sid and note.get("cause") == stage_result.REFUSAL_CAUSE \
        and stage_chain.is_int(note.get("at")) and set(note) == {"schema", "at", "stage", "session_id", "cause"}
    if not ok:
        stage_result.log(f"refusal note of {chain['chain_id']} ignored: not a valid note")
        return None
    return note


def stronghold_after_merge(chain: dict) -> dict:
    """{"count", "error"}: unticked after-merge boxes of a stronghold plan, for the finished notice. Only
    `(manual, post-merge)` boxes are after-merge entries (a plain `(post-merge)` box is ticked by the reconciler and
    never counted). An unreadable plan is `count None`, never zero."""
    found = open_plan(f"{chain['repo']}/{chain['plan']}", completed_ok=True)
    if isinstance(found, str):
        return {"count": None, "error": found}
    try:
        count = sum(1 for _id, box in plan_parse.after_merge_entries(found[1])
                    if box.state in ("post-merge", "manual-post-merge"))
    except Exception as exc:  # noqa: BLE001 - an unreadable plan is "unknown", never "no items"
        return {"count": None, "error": f"after-merge boxes unreadable: {type(exc).__name__}"}
    return {"count": count, "error": None}


def after_merge_observation(chain: dict) -> dict:
    """{"count", "error", "pr"}: how many unticked `(manual, post-merge)` boxes the plan (open or completed) still has,
    and for a split the LAST manifest part's PR number. A read or parse failure is `count None` with the error; a split
    whose manifest has no readable last PR has `pr None` (the machine holds like an unreadable count)."""
    found = open_plan(f"{chain['repo']}/{chain['plan']}", completed_ok=True)
    if isinstance(found, str):
        return {"count": None, "error": found, "pr": None}
    try:
        count = len(plan_parse.after_merge_boxes(found[1]))
    except Exception as exc:  # noqa: BLE001 - an unreadable plan is "unknown", never "no items"
        return {"count": None, "error": f"after-merge boxes unreadable: {type(exc).__name__}", "pr": None}
    pr = last_part_pr(chain) if stage_chain.is_split(chain) else None
    error = "the split manifest has no readable last part PR" if stage_chain.is_split(chain) and pr is None else None
    obs = {"count": count, "error": error, "pr": pr}
    if stage_chain.is_split(chain):
        obs["rows"] = merged_part_rows(manifest_rows(chain))  # the `split-complete` record queues these for cleanup
    return obs


def merged_part_rows(rows: list[dict] | None) -> list[dict] | None:
    """`{"branch", "pr"}` of every split-manifest row whose status is `merged`, with a real branch cell and a readable PR
    number; None when the manifest cannot be read (never an empty list for that)."""
    if rows is None:
        return None
    found = []
    for row in rows:
        branch, number = row.get("branch"), stage_result.pr_number(row.get("pr#"))
        if row.get("status") == "merged" and isinstance(branch, str) and branch and branch.lower() not in NOT_A_BRANCH \
                and stage_chain.is_int(number) and number > 0:
            found.append({"branch": branch, "pr": number})
    return found


def last_part_pr(chain: dict) -> int | None:
    """The PR number of the split manifest's last part, None when the manifest or that row's number cannot be read."""
    rows = manifest_rows(chain)
    return last_row_pr(rows) if rows else None


def last_row_pr(rows: list[dict]) -> int | None:
    """The PR number of the last manifest row (a hardening part has no part number, so row order decides), or None."""
    number = stage_result.pr_number(rows[-1].get("pr#"))
    return number if stage_chain.is_int(number) and number > 0 else None


def usage_slots_taken(chains: list[dict], chain_id: str | None = None, stamp: int | None = None) -> int:
    """The place the next chain to join takes: every other chain of the open episode, released or not (a released chain's
    slot is never reused). When the old hold is over (the joiner starts a new episode, `register_usage`) only the chains
    still waiting count."""
    rec, _damaged = store.read_episode()
    if rec is None:
        return 0
    waiting = {c["chain_id"] for c in chains if c.get("state") == "usage-limited" and c["chain_id"] != chain_id}
    if stamp is not None and not rec["unknown_reset"] and stamp >= rec["hold_until"]:
        return sum(1 for cid in rec["chains"] if cid in waiting)
    return sum(1 for cid in rec["chains"] if cid != chain_id)


def register_usage(chain: dict, chains: list[dict], stamp: int, announce: bool = True) -> None:
    """A chain just moved to `usage-limited`: it joins the open episode (the hold only grows, a wider scope widens it) or
    starts a new one that takes over the chains still waiting. A damaged record is left for `chain-resume` to replace.
    A chain with no reset time makes (or joins) an episode with no reset time: one chain probes every 30 minutes for the
    first 6 hours of the week, then every hour. `first_stop_at` is the earliest `usage_since` of the chains the record
    holds (a rebuilt record never takes the time of the rebuild; a joiner can only lower it). The one
    message of an episode is sent on the first registration; a further one when the hold widens to every stage or its end
    moves more than an hour later (at most once). A later end saves every held chain's release slot again."""
    rec, damaged = store.read_episode()
    if damaged:
        return
    reset = chain.get("usage_reset_at")
    known = stage_chain.is_int(reset)
    hold = reset + stage_chain.USAGE_HOLD if known else None
    models = usage_models(chain.get("usage_rate_type"))
    before = None if rec is None else (rec["hold_until"], rec["unknown_reset"], rec["models"])
    waiting = [c["chain_id"] for c in chains if c.get("state") == "usage-limited" and c["chain_id"] != chain["chain_id"]]
    if rec is not None and not rec["unknown_reset"] and stamp >= rec["hold_until"]:
        kept = [cid for cid in rec["chains"] if cid in waiting]  # the old hold is over: a new episode takes over the waiting
        rec = None
        carry = kept
    else:
        carry = []
    if rec is None:
        before = None
        rec = {"schema": 1, "started_at": stamp, "reset_at": reset if known else None, "hold_until": hold if known else stamp,
               "rate_type": chain.get("usage_rate_type"), "models": models, "unknown_reset": not known,
               "chains": [*carry], **store.EPISODE_OPTIONAL}
        rec["messaged"] = rec["further_sent"] = not announce
        # the week is the chains' own, never the time of this rebuild: the earliest first stop of the chains it holds
        rec["first_stop_at"] = min([stage_chain.usage_since_of(c, stamp) for c in chains if c["chain_id"] in carry]
                                   + [stage_chain.usage_since_of(chain, stamp)])
    elif known:
        switched = rec["unknown_reset"]  # a probe (or a joiner) read the reset: the episode follows the known path
        rec.update(unknown_reset=False, hold_until=hold if switched else max(rec["hold_until"], hold),
                   reset_at=reset if switched else max(rec["reset_at"] or 0, reset))
    rec["first_stop_at"] = min(stage_usage.first_stop(rec), stage_chain.usage_since_of(chain, stamp))  # a joiner can only lower it
    if before is not None:
        rec["models"] = None if rec["models"] is None or models is None else sorted(set(rec["models"]) | set(models))
    if chain["chain_id"] not in rec["chains"]:
        rec["chains"].append(chain["chain_id"])
    moved = before is not None and (before[1] and not rec["unknown_reset"] or rec["hold_until"] > before[0]
                                    or (not known and not rec["unknown_reset"]))  # (an unknown joiner takes the known end)
    widened = before is not None and before[2] is not None and rec["models"] is None
    later = before is not None and not before[1] and not rec["unknown_reset"] and rec["hold_until"] - before[0] > stage_usage.MOVED_LATER
    try:
        if not rec["messaged"]:
            stage_usage.first_message(rec, chains, stamp)  # enqueued first, marked after: a crash repeats it, never loses it
        elif (widened or later) and not rec["further_sent"]:
            stage_usage.further_message(rec, chains, widened, stamp)
    except Exception as exc:  # noqa: BLE001 - the record is saved unmessaged; the next settle resends the first message
        log_usage_episode_error(f"usage message failed: {type(exc).__name__}", stamp)
    finally:
        store.write_episode(rec)
    raises = not rec["unknown_reset"] and ((known and reset < rec["hold_until"] - stage_chain.USAGE_HOLD)  # an earlier joiner
                                           or (before is None and bool(carry)))  # a new record with waiting chains
    if moved or widened or raises:
        stage_usage.resave_slots(rec, chains, stamp)
    store.append_events_quietly([{"ts": stamp, "chain": chain["chain_id"], "event": "usage-episode", "chains": len(rec["chains"]),
                                  "hold_until": rec["hold_until"], "models": rec["models"], "unknown_reset": rec["unknown_reset"]}])


def log_usage_episode_error(text: str, stamp: int) -> None:
    """One throttled `usage-episode-error` event; never raises."""
    if quiet_ok("usage-episode", text, stamp):
        store.append_events_quietly([{"ts": stamp, "event": "usage-episode-error", "error": text}])


def resend_unsent_message(rec: dict, chains: list[dict], stamp: int) -> None:
    """An episode whose first message never reached the outbox (`messaged` False) sends it now, at most once: the record
    is saved marked only after the message is enqueued. A failure is logged and tried again on the next settle."""
    if rec["messaged"]:
        return
    try:
        stage_usage.first_message(rec, chains, stamp)
    except Exception as exc:  # noqa: BLE001
        log_usage_episode_error(f"usage message failed: {type(exc).__name__}", stamp)
        return
    store.write_episode(rec)


def settle_usage_episode(chains: list[dict], stamp: int) -> None:
    """Start of a tick (under the state lock). A damaged record is told to the user once. A record whose hold is over and
    whose chains are all released is removed. Chains still waiting whose saved slots are long past (the watcher or the kill
    switch was down) get fresh slots 90 s apart from now, in their old order. Never raises."""
    try:
        rec, damaged = store.read_episode()
        if damaged:
            alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": "usage-hold",
                            "text": "the usage-limit hold record is unreadable, so every launch is held; "
                                    "make chain-resume on a held chain replaces it",
                            "episode": "usage-episode-damaged", "slot": "usage-episode"}, None, stamp)
            return
        held = set() if rec is None else set(rec["chains"])
        lost = sorted((c for c in chains if c.get("state") == "usage-limited" and c["chain_id"] not in held
                       and (stage_chain.is_int(c.get("usage_reset_at")) or c.get("usage_reset_at") is None)),
                      key=lambda c: (c.get("usage_hit_at") or 0, c["chain_id"]))
        # limited chains the record does not hold (no record: a write that failed or a cleared one; a record whose
        # register_usage failed for this chain): registered now, so each is probed and handed over at its week end
        for chain in lost:
            register_usage(chain, chains, stamp, announce=False)  # the user was told when the limit was first read
        if rec is None:
            return
        if lost:
            rec, damaged = store.read_episode()
            if rec is None or damaged:
                return
        resend_unsent_message(rec, chains, stamp)
        unknown = rec["unknown_reset"]
        if unknown:
            stage_usage.settle_probes(rec, chains, stamp)
        rec = stage_usage.settle_week_end(chains, stamp)  # a chain whose own week ended goes to the user, known reset or not
        if rec is None or unknown:
            return
        if stamp < rec["hold_until"]:
            return
        waiting = sorted((c for c in chains if c.get("state") == "usage-limited" and c["chain_id"] in rec["chains"]),
                         key=lambda c: (c.get("usage_release_at") or 0, c["chain_id"]))
        if not waiting:
            store.clear_episode()
            return
        if store.launch_hold() is not None:
            return
        stale = sorted((c for c in waiting if stage_chain.is_int(c.get("usage_release_at"))
                        and stamp - c["usage_release_at"] > stage_chain.USAGE_SPREAD),
                       key=lambda c: (c["usage_release_at"], c["chain_id"]))  # the waiters' original relative order
        for index, chain in enumerate(stale):
            chain["usage_release_at"] = stamp + index * stage_chain.USAGE_SPREAD
            store.save_chain(chain)
        if stale:
            store.append_events_quietly([{"ts": stamp, "event": "usage-slots-renewed", "chains": len(stale)}])
    except Exception as exc:  # noqa: BLE001 - a failing look must not stop the tick
        log_usage_episode_error(f"usage episode check failed: {type(exc).__name__}", stamp)


# ----------------------------------------------------------------------------- chain lookup

def caller_is_chain(adapter: stage_chain_sessions.Sessions | None = None) -> bool:
    """True when this process runs inside a chained session. Recognised by session id only: the exact saved id, a
    saved 8-character launch id (a prefix of the full id), or an intent's short id. There is no environment marker:
    a supervisor passes its own environment to every later session, the user's included, so a marker would label
    the user's sessions as the chain's (probe B, 2026-12-27).

    One window remains: a launch decided but with no id saved yet (the launcher holds the state lock until the
    printed id is saved, so this only outlives a crashed launcher). Inside it an unknown background session, or one
    that cannot be checked, counts as a chain; a terminal session never does. Unreadable state counts as yes."""
    session = os.environ.get(SESSION_ENV, "").strip()
    if not session:
        return False
    try:
        if store.chain_owns_session(session):
            return True
        if not store.launch_in_flight(stage_result.now(), stage_chain.INTENT_GRACE):
            return False
    except store.StoreError:
        return True
    listing = safe_list(adapter if adapter is not None else stage_chain_sessions.RealSessions())
    if listing is None:
        return True
    entry = next((s for s in listing if s.get("sessionId") == session), None)
    return entry is None or entry.get("kind") != "interactive"


def require_user(adapter: stage_chain_sessions.Sessions | None = None) -> None:
    if caller_is_chain(adapter):
        raise Refusal(CHAIN_CALLER, "a chained session cannot change chain authority (or the caller could not be checked)")


def pick_chain(ref: str, chains: list[dict]) -> dict:
    if CHAIN_ID.match(ref):
        for chain in chains:
            if chain["chain_id"] == ref:
                return chain
        raise Refusal(NO_CHAIN, f"no chain {ref}")
    try:
        bucket, name = stage_result.split_plan_arg(ref)
    except stage_result.Usage as exc:
        raise Refusal(USAGE, str(exc)) from exc
    matching = [c for c in chains if (c["repo"], c["plan"]) == (bucket, name)]
    if not matching:
        raise Refusal(NO_CHAIN, f"no chain for {ref}")
    active = [c for c in matching if store.is_active(c)]
    return max(active or matching, key=lambda c: (c["created_at"], c["chain_id"]))


def load_all(lenient: bool = False) -> list[dict]:
    """Every chain, or a refusal when any chain file is unreadable. `lenient` (list, show, cancel: actions that cannot
    launch anything) uses the good chains and reports the bad files on stderr."""
    try:
        chains, bad = store.load_chains()
    except store.StoreError as exc:
        raise Refusal(BAD_STATE, str(exc)) from exc
    if bad and lenient:
        print("stage-chain: unreadable chain file(s): " + ", ".join(f"{n} ({why})" for n, why in bad[:5]),
              file=sys.stderr)
    elif bad:
        raise Refusal(BAD_STATE, "unreadable chain file(s): " + ", ".join(f"{n} ({why})" for n, why in bad[:5]))
    return chains


# ----------------------------------------------------------------------------- start

def describe_authorizations(auth: dict) -> list[str]:
    return [
        "Starting this chain authorizes, for this plan only:",
        "  - pushing a non-UI branch (starting the chain is the explicit push request; push-gate must still pass)",
        "  - accepting a split over the size ceiling, whatever the number of parts, including the HP part",
        "  - pushing CI fixes to a PR the chain follows, and resolving its merge conflicts",
        "Not included: " + ", ".join(auth["never"]) + ".",
        "Existing hooks, permission rules and push-gate apply unchanged; no permission-bypass flag is ever passed.",
    ]


def plan_started(doc: object) -> bool:
    for step in doc.steps:  # type: ignore[attr-defined]
        if (step.started or "").strip().lower() not in NOT_STARTED_VALUES:
            return True
        if any(box.state == "done" for box in step.boxes):
            return True
    return False


def needed_record(plan_arg: str, from_stage: str) -> str | None:
    """None when the record that `from_stage` needs is current, else why not."""
    wanted = {"run-plan": [("plan-reviewer", "ready")], "git-push": [("run-plan", "ready")],
              "split-pr": [("git-push", "split-handoff"), ("split-pr", "waiting-merge")]}.get(from_stage)
    if wanted is None:
        return None
    for stage, result in wanted:
        verdict = check_record(plan_arg, stage)
        record = verdict.get("record")
        if verdict.get("status") == "current" and verdict.get("exit") == 0 and isinstance(record, dict) \
                and record.get("result") == result:
            return None
    names = " or ".join(f"a current {result} {stage} record" for stage, result in wanted)
    return f"{from_stage} needs {names}"


def start_checks(plan_arg: str, from_stage: str, chains: list[dict], *, masters_pass: bool = False,
                 parent: dict | None = None, step_gate: stage_chain_steps.StepGate | None = None,
                 request: str | None = None, queue_pass: bool = False) -> None:
    """Raise Refusal with the plan's exit code for the first failing precondition (not the observe-mode one).

    `queue_pass` (the tick starting a start-queue entry) skips only `require_user`: the user's go-ahead was the `add`.
    Every other precondition is evaluated as for a typed start.

    `masters_pass` is the one caller that is not the user: the masters pass creating a step's chain. It skips only
    `require_user` and, for a plan-creator chain (whose plan does not exist yet), `open_plan`, which the step check
    (`stage_chain_steps`, on the chain's `parent`) replaces. Every other precondition is evaluated as for a typed start.

    `request` (the `plan` command: a plan-creator chain made from a request file, not from a master run) skips only the
    "master run only" refusal and `open_plan`, which the step check on the request replaces. It is the user's own
    start, so `require_user` and every other precondition still run."""
    first = from_stage == stage_chain.FIRST_STAGE
    if first and not masters_pass and request is None:
        raise Refusal(USAGE, "a chain starts at plan-creator only from a master run (make chain-start PLAN=<repo>/<master>)")
    doc = None
    if first:
        bucket, name = stage_result.split_plan_arg(plan_arg)
        asked: dict = {"repo": bucket, "plan": name, "parent": parent}
        if request is not None:
            asked["request"] = request
        answer = stage_chain_steps.check_chain(step_gate, asked)
        if not stage_chain.step_startable(answer):
            kind = Unanswered if stage_chain.step_cause(answer) == "unchecked" else Refusal
            raise kind(NO_PLAN, stage_chain.step_notice(asked, answer)[0])
    else:
        # a finished build moves its plan to completed/, so the stages after it start from there (with a current record)
        found = open_plan(plan_arg, completed_ok=from_stage in ("git-push", "split-pr", stage_chain.AFTER_MERGE))
        if isinstance(found, str):
            raise Refusal(NO_PLAN, found)
        _path, doc = found
    if not (masters_pass or queue_pass):
        require_user()
    if store.read_off() is not False:
        raise Refusal(OFF_PRESENT, "the kill switch OFF exists or cannot be checked (make chain-on clears it)")
    bucket, name = stage_result.split_plan_arg(plan_arg)
    for chain in chains:
        if (chain["repo"], chain["plan"]) == (bucket, name) and store.is_active(chain):
            raise Refusal(ACTIVE_CHAIN, f"chain {chain['chain_id']} is active for {plan_arg} ({chain['state']})")
    if not store.alerts_proven(store.now()):
        raise Refusal(NO_ALERTS, "no test alert was delivered in the last 30 days (make chain-ping)")
    if doc is not None and from_stage in ("plan-reviewer", "run-plan") and plan_started(doc):
        raise Refusal(STARTED, f"{plan_arg} already has a started step; start at git-push or later")
    problem = needed_record(plan_arg, from_stage)
    if problem:
        raise Refusal(NO_RECORD, problem)


def create_chain(plan_arg: str, from_stage: str, chains: list[dict], *, request: str | None = None,
                 practice: bool = False, allow_shadow: bool = True, queue_entry: str | None = None,
                 queue_pass: bool = False, step_gate: stage_chain_steps.StepGate | None = None) -> dict:
    """Run `start_checks`, then write and return a new chain. The one body of `start`, `plan` and the start queue's tick,
    under the state lock the caller holds. `request` (a plan-creator chain made from a request file) also refuses a
    request another active chain still plans from. `allow_shadow` False refuses observe mode (no chain is made that
    would never launch); `practice` asks for a shadow chain and is refused in live mode. `queue_entry` stamps the
    queue entry that asked for it, so a crash before the queue is updated never starts the entry twice."""
    start_checks(plan_arg, from_stage, chains, request=request, queue_pass=queue_pass, step_gate=step_gate)
    if request is not None:
        sharing = [c for c in chains if c.get("request") == request and c.get("state") in stage_chain.ACTIVE]
        if sharing:
            raise Refusal(ACTIVE_CHAIN, f"chain {sharing[0].get('chain_id')} still plans from {request}: write this "
                                        "request to a different topic or wait for that chain to finish")
    shadow = store.read_mode() != "live"  # read once, under the lock: going live can never make this a practice chain
    if shadow and not allow_shadow:
        raise Refusal(OBSERVE_MODE, "mode is observe: a planning session would not be launched; nothing started")
    if practice and not shadow:
        raise Refusal(USAGE, "mode is live: --practice starts shadow chains only; nothing started")
    bucket, name = stage_result.split_plan_arg(plan_arg)
    stamp = store.now()
    chain = stage_chain.new_chain(store.new_chain_id(stamp), bucket, name, from_stage, shadow, stamp, request=request)
    if queue_entry is not None:
        chain["queue_entry"] = queue_entry
    store.save_chain(chain)
    event = {"ts": stamp, "chain": chain["chain_id"], "event": "start", "plan": plan_arg, "from": from_stage, "shadow": shadow}
    if request is not None:
        event["request"] = True
    if queue_entry is not None:
        event["queue_entry"] = queue_entry
    store.append_events([event])
    return chain


DEFAULT_FROM = PLAN_REVIEWER
MASTER_REFUSED = {
    "orchestrator": "an orchestrator master is run by its own orchestrator, not by master chaining",
    "legacy": "a legacy master has no steps a master run can follow",
}


def cmd_start(args: argparse.Namespace) -> int:
    explicit_from = getattr(args, "from_stage", None)
    from_stage = explicit_from or DEFAULT_FROM
    if from_stage == stage_chain.FIRST_STAGE:
        return fail(USAGE, "--from plan-creator is not accepted: a master's steps start there by themselves; "
                           "start the master with make chain-start PLAN=<repo>/<master>")
    if from_stage not in stage_chain.START_STAGES:
        return fail(USAGE, f"--from must be one of {', '.join(stage_chain.START_STAGES)}")
    try:
        stage_result.split_plan_arg(args.plan)
    except stage_result.Usage as exc:
        return fail(USAGE, str(exc))
    found = open_plan(args.plan)
    if not isinstance(found, str) and plan_parse.reconcile_skip_reason(found[1], found[0]) != "not-master":
        return start_master(args, found, explicit_from)
    try:
        if args.check:
            start_checks(args.plan, from_stage, load_all())
            if store.read_mode() != "live":
                raise Refusal(OBSERVE_MODE, "mode is observe: a start would proceed but nothing would launch")
            say(f"would start {args.plan} from {from_stage}")
            return OK
        with store.locked():
            chain = create_chain(args.plan, from_stage, load_all(), practice=bool(args.practice))
            shadow = chain["shadow"]
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    say(f"chain {chain['chain_id']} started for {args.plan} from {from_stage}")
    if shadow:
        say("mode is observe: this is a shadow chain. Nothing will launch; run the stages by hand and the chain "
            "logs what it would have launched.")
    for line in describe_authorizations(chain["authorizations"]):
        say(line)
    return OK


# ----------------------------------------------------------------------------- plan X from a request file

def plan_request_checks(plan_arg: str, request_arg: str) -> tuple[str, str, str]:
    """(bucket, plan name, request path) for a `plan` start, or a Refusal for what the arguments themselves get wrong:
    a plan name ending `-master`, a request that is not an absolute plain path of the form
    `<plans>/<bucket>/open/<topic>/research/request.md`. The request file itself is read by the step check."""
    try:
        bucket, name = stage_result.split_plan_arg(plan_arg)
    except stage_result.Usage as exc:
        raise Refusal(USAGE, str(exc)) from exc
    if name.endswith("-master"):
        raise Refusal(USAGE, f"{plan_arg} ends in -master: a master plan is started with /master-plan-creator")
    if "\n" in plan_arg:
        raise Refusal(USAGE, "the plan name must be one plain line")
    problems = stage_chain.request_problems({"repo": bucket, "request": request_arg})
    if problems:
        raise Refusal(USAGE, f"--request: {problems[0]} (expected <plans>/{bucket}/open/<topic>/research/request.md)")
    return bucket, name, request_arg


def plan_started_lines(chain: dict) -> list[str]:
    """What `plan` prints after a start: the chain, and where to watch it (the window's name when windows are on)."""
    lines = [f"chain {chain['chain_id']} started for {chain['repo']}/{chain['plan']}: a planning session starts within "
             "about a minute, from the request file; it asks its own questions"]
    try:
        windows_on = store.load_config().get("windows") == 1
    except store.StoreError:
        windows_on = False
    if windows_on:
        key = f"{chain['repo']}/{chain['plan']}"
        name = cw.build_names([{"key": key, "name": chain["plan"], "attention": False}], {})[key]
        lines.append(f"its window is named {name} (make plan-window PLAN={key} opens it)")
    else:
        lines.append(f"watch it with: make chain-show PLAN={chain['repo']}/{chain['plan']}")
    return lines


def cmd_plan(args: argparse.Namespace) -> int:
    """`plan <repo>/<name> --request <file> [--check]`: a chain that starts at plan-creator from a request file (not a
    master run). It keeps every precondition of `start` (user only, kill switch, no active chain, alerts proven, live
    mode) and gives the session no extra permission: the branch question is still asked in the new session."""
    try:
        bucket, name, request = plan_request_checks(args.plan, args.request)
        plan_arg = f"{bucket}/{name}"
        if args.check:
            start_checks(plan_arg, stage_chain.FIRST_STAGE, load_all(), request=request)
            if store.read_mode() != "live":
                raise Refusal(OBSERVE_MODE, "mode is observe: a planning session would not be launched")
            say(f"would start planning {plan_arg} from {request}")
            return OK
        with store.locked():
            chain = create_chain(plan_arg, stage_chain.FIRST_STAGE, load_all(), request=request, allow_shadow=False)
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    for line in plan_started_lines(chain):
        say(line)
    return OK


# ----------------------------------------------------------------------------- start of a master run

def read_runs() -> tuple[list[dict], str]:
    """(every master run, a text naming the files that cannot be read, or ""). An unreadable directory is a refusal."""
    try:
        runs, bad = masters.load_runs()
    except store.StoreError as exc:
        raise Refusal(BAD_STATE, str(exc)) from exc
    return runs, ("unreadable master run file(s): " + ", ".join(f"{n} ({why})" for n, why in bad[:5])) if bad else ""


def load_runs_lenient() -> list[dict]:
    """Every master run; the files that cannot be read are named on stderr."""
    runs, unreadable = read_runs()
    if unreadable:
        print("stage-chain: " + unreadable, file=sys.stderr)
    return runs


def load_runs_strict() -> list[dict]:
    """Every master run, or a refusal when any file cannot be read (a start must see every run)."""
    runs, unreadable = read_runs()
    if unreadable:
        raise Refusal(BAD_STATE, unreadable)
    return runs


def master_start_checks(plan_arg: str, chains: list[dict], runs: list[dict], queue_pass: bool = False) -> None:
    """Raise Refusal with the exit code of the first failing precondition of a master run: the user only, the kill
    switch, no unfinished run and no active chain for the master, alerts proven (the order of `start_checks`).
    `queue_pass` (the tick starting a start-queue entry) skips only the user check."""
    if not queue_pass:
        require_user()
    if store.read_off() is not False:
        raise Refusal(OFF_PRESENT, "the kill switch OFF exists or cannot be checked (make chain-on clears it)")
    bucket, name = stage_result.split_plan_arg(plan_arg)
    for run in runs:
        if (run["repo"], run["plan"]) == (bucket, name) and masters.is_unfinished(run):
            raise Refusal(ACTIVE_CHAIN, f"master run {run['master_id']} is active for {plan_arg} ({run['state']})")
    for chain in chains:
        if (chain["repo"], chain["plan"]) == (bucket, name) and store.is_active(chain):
            raise Refusal(ACTIVE_CHAIN, f"chain {chain['chain_id']} is active for {plan_arg} ({chain['state']})")
    if not store.alerts_proven(store.now()):
        raise Refusal(NO_ALERTS, "no test alert was delivered in the last 30 days (make chain-ping)")


def master_step_started(doc: object) -> bool:
    """True when any step of the master is past `todo` (an unknown or empty status counts as not started)."""
    return plan_started(doc) or any(plan_deps.status_rank(step.status, False) > 0
                                    for step in doc.steps)  # type: ignore[attr-defined]


def create_master_run(plan_arg: str, chains: list[dict], runs: list[dict], *, practice: bool = False,
                      queue_entry: str | None = None, queue_pass: bool = False) -> dict:
    """Read the master, run `master_start_checks`, then write and return a new master run. The one body of `start` on a
    master and of the start queue's tick, under the state lock the caller holds. An orchestrator or legacy master, or a
    plan that is not a master, is a USAGE refusal; a plan that is not open is NO_PLAN. `queue_entry` stamps the queue
    entry that asked for it."""
    found = open_plan(plan_arg)
    if isinstance(found, str):
        raise Refusal(NO_PLAN, found)
    path, doc = found
    reason = plan_parse.reconcile_skip_reason(doc, path)
    if reason in MASTER_REFUSED:
        raise Refusal(USAGE, f"{plan_arg} is not started as a master run: {MASTER_REFUSED[reason]}")
    if reason is not None:
        raise Refusal(USAGE, f"{plan_arg} is not a master plan, so it is not started as a master run")
    master_start_checks(plan_arg, chains, runs, queue_pass=queue_pass)
    bucket, name = stage_result.split_plan_arg(plan_arg)
    stamp = store.now()
    reviewed = needed_record(plan_arg, "run-plan") is None or master_step_started(doc)
    run = masters.new_run(masters.new_master_id(stamp), bucket, name, path.parent.name, stamp, practice=practice,
                          reviewed=reviewed)
    if queue_entry is not None:
        run["queue_entry"] = queue_entry
    masters.save_run(run)
    event = {"ts": stamp, "event": "master-start", "master_id": run["master_id"], "plan": plan_arg,
             "state": run["state"], "practice": run["practice"], "mode": store.read_mode()}
    if queue_entry is not None:
        event["queue_entry"] = queue_entry
    store.append_events([event])
    return run


def start_master(args: argparse.Namespace, found: tuple[Path, object], explicit_from: str | None) -> int:
    """`start` on a master plan: write a master run (the masters pass creates every chain). Nothing launches here."""
    path, doc = found
    reason = plan_parse.reconcile_skip_reason(doc, path)
    if reason in MASTER_REFUSED:
        return fail(USAGE, f"{args.plan} is not started as a master run: {MASTER_REFUSED[reason]}")
    if explicit_from is not None:
        return fail(USAGE, "--from is not accepted for a master plan: its steps start where they belong; "
                           f"run make chain-start PLAN={args.plan} without FROM")
    try:
        if args.check:
            master_start_checks(args.plan, load_all(), load_runs_strict())
            if store.read_mode() != "live":
                raise Refusal(OBSERVE_MODE, "mode is observe: a start would proceed but nothing would launch")
            say(f"would start a master run for {args.plan}")
            return OK
        with store.locked():
            run = create_master_run(args.plan, load_all(), load_runs_strict(), practice=bool(args.practice))
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    say(f"master run {run['master_id']} started for {args.plan} ({run['state']})")
    if run["practice"]:
        say("practice run: the masters pass only logs what it would do; no chain is created and no plan file changes.")
    elif store.read_mode() != "live":
        say("mode is observe: this master run only logs what it would do. Nothing is created until make chain-live.")
    else:
        say("The masters pass takes it from here, one step at a time. You only merge and answer; "
            f"stop it with make chain-cancel PLAN={args.plan}.")
    return OK


# ----------------------------------------------------------------------------- list, show, cancel

def intent_advice(chain: dict) -> str:
    """What to do about an unconfirmed launch: `chain-resume` is refused (it could start a second session for the
    stage), so the way on is to cancel this chain and start again."""
    intent = chain["intent"]
    session = intent.get("short_id") or f"the one named {intent.get('name')}"
    return (f"chain {chain['chain_id']} has a launch that was decided but never confirmed: a session may be running "
            "that the chain cannot name, so make chain-resume is refused. To go on: (1) run `claude agents` and, if "
            f"{session} is running, stop it with `claude stop <id>`; (2) cancel this chain: "
            f"make chain-cancel PLAN={chain['chain_id']}; (3) start again: make chain-start PLAN={chain['repo']}/{chain['plan']}")


def last_session_name(chain: dict) -> str:
    return next((s.get("name") for s in reversed(chain["sessions"]) if s.get("name")), "-") or "-"


def find_run(ref: str, runs: list[dict]) -> dict | None:
    """The master run a ref names: its id (`m-...`), or `<repo>/<master>` (the unfinished run, else the newest). None
    when the ref names no run, so the chain lookup goes on as before; a master id that matches no run is a refusal."""
    if CHAIN_ID.match(ref):
        return None
    if stage_chain.MASTER_ID.match(ref):
        found = next((run for run in runs if run["master_id"] == ref), None)
        if found is None:
            raise Refusal(NO_CHAIN, f"no master run {ref}")
        return found
    try:
        bucket, name = stage_result.split_plan_arg(ref)
    except stage_result.Usage:
        return None
    matching = [run for run in runs if (run["repo"], run["plan"]) == (bucket, name)]
    live = [run for run in matching if masters.is_unfinished(run)]
    return max(live or matching, key=lambda r: (r["created_at"], r["master_id"])) if matching else None


def refuse_review_only(chain: dict) -> None:
    """A review-only chain belongs to its master run: no command acts on it directly."""
    if chain.get("review_only") is not True:
        return
    parent = chain.get("parent")
    owner = parent.get("master_id") if isinstance(parent, dict) else None
    named = f"master run {owner}" if owner else "its master run"
    raise Refusal(USAGE, f"chain {chain['chain_id']} is the review of a master plan and is not handled directly: "
                         f"use {named} (make chain-show/chain-cancel/chain-resume PLAN={owner or '<repo>/<master>'})")


def run_live_chain(run: dict, chains: list[dict]) -> dict | None:
    """The newest chain that belongs to this master run and is not over (the one whose split hold the run's row shows)."""
    own = [c for c in chains if isinstance(c.get("parent"), dict) and c["parent"].get("master_id") == run["master_id"]
           and c.get("state") not in stage_chain.TERMINAL]
    return max(own, key=lambda c: (c["created_at"], c["chain_id"])) if own else None


def master_row(run: dict, stamp: int, chains: list[dict] | None = None) -> tuple[str, ...]:
    where = master_where(run)
    waiting = where + (f": {run['reason']}" if run["reason"] else "")
    return (run["master_id"], f"{run['repo']}/{run['plan']}", run["state"], age(stamp - run["state_since"]), waiting[:60], "-",
            master_next_action(run, run_live_chain(run, chains or [])))


def stop_listing(chains: list[dict], adapter: stage_chain_sessions.Sessions | None) -> list[dict] | None:
    """The ONE session listing `chain-ls`/`chain-show` read for every stopped chain whose line depends on its session
    (`gone_facts`, `resume_facts_of`). No such chain: no listing at all. An unreadable listing is None."""
    if not any(stage_chain.waiting_session(chain) is not None or (
            chain.get("state") in ("needs-user", "blocked") and stage_chain.resume_subject(chain) is not None)
            for chain in chains):
        return None
    return safe_list(adapter or stage_chain_sessions.RealSessions())


def gone_facts(chains: list[dict], adapter: stage_chain_sessions.Sessions | None,
               listing: object = _UNSET) -> dict[str, bool | None]:
    """`chain_id -> waiting_session_gone` for the chains stopped on their stage's own question, from ONE session listing
    (`stop_listing`; read here when the caller passes none). No such chain: no listing at all. An unreadable listing gives
    None for each (today's text)."""
    waiting = [chain for chain in chains if stage_chain.waiting_session(chain) is not None]
    if not waiting:
        return {}
    if listing is _UNSET:
        listing = safe_list(adapter or stage_chain_sessions.RealSessions())
    return {chain["chain_id"]: stage_chain_sessions.waiting_session_gone(chain, listing) for chain in waiting}


def resume_facts(chain: dict, subject: str, listing: list[dict] | None, adapter: stage_chain_sessions.Sessions,
                 stamp: int) -> dict:
    """`session_facts` of the session `chain-resume` would act on, read-only (the chain's saved watch is used and the new one
    discarded). An ended session also gets its conversation read: `reopen` needs to know it is still there."""
    facts = session_facts(chain, listing, adapter, stamp, subject)
    if facts.get("session_gone") is True and facts["conversation"].get("found") is not True:
        facts["conversation"] = conversation_observation(subject, adapter)
    return facts


def resume_facts_of(chains: list[dict], adapter: stage_chain_sessions.Sessions | None,
                    listing: object = _UNSET) -> dict[str, dict]:
    """`chain_id -> session facts` for the chains whose `next:` line depends on their session (one listing for all, the
    caller's `stop_listing`). No such chain: no listing. An unreadable listing gives facts that read `unread`."""
    wanted = [(chain, stage_chain.resume_subject(chain)) for chain in chains
              if chain.get("state") in ("needs-user", "blocked")]
    wanted = [(chain, subject) for chain, subject in wanted if subject is not None]
    if not wanted:
        return {}
    real = adapter or stage_chain_sessions.RealSessions()
    if listing is _UNSET:
        listing = safe_list(real)
    stamp = store.now()
    return {chain["chain_id"]: resume_facts(chain, subject, listing, real, stamp) for chain, subject in wanted}


def config_refused_line(config: dict) -> str | None:
    """The plain line for a refused config.json, or None when it is valid."""
    if config.get("valid") is True:
        return None
    return f"config.json refused: {config.get('problem') or 'unreadable'}. Nothing launches until it is fixed."


def cmd_ls(args: argparse.Namespace, adapter: stage_chain_sessions.Sessions | None = None) -> int:
    only_runs = getattr(args, "masters", False)
    try:
        chains = load_all(lenient=True)
        runs = load_runs_lenient() if only_runs or not args.json else []  # `ls --json` never reads the masters
    except Refusal as exc:
        return fail(exc.code, str(exc))
    stamp = store.now()
    if only_runs and args.json:
        say(json.dumps(runs, sort_keys=True))
        return OK
    if args.json:
        say(json.dumps(chains, sort_keys=True))
        return OK
    refused = config_refused_line(store.load_config())
    if refused:
        say(refused)
    if not only_runs and store.read_episode()[1]:
        say("the usage-limit hold record is unreadable: every launch is held; make chain-resume on a held chain replaces it")
    if only_runs:
        chains = []
    if not chains and not runs:
        say("no master runs" if only_runs else "no chains")
        return OK
    rows = [("ID", "PLAN", "STATE", "AGE", "WAITING", "SESSION", "NEXT")]
    listed = [(run["created_at"], run["master_id"], master_row(run, stamp, chains)) for run in runs]
    listing = stop_listing(chains, adapter)
    gone = gone_facts(chains, adapter, listing)
    session_of = resume_facts_of(chains, adapter, listing)
    hold = stage_usage.hold_view(chains, stamp)
    for chain in chains:
        listed.append((chain["created_at"], chain["chain_id"],
                       (chain["chain_id"], f"{chain['repo']}/{chain['plan']}", chain["state"],
                        age(stamp - chain["state_since"]), (chain["reason"] or "-")[:60], last_session_name(chain),
                        next_action(chain, gone.get(chain["chain_id"]), session_of.get(chain["chain_id"]), hold))))
    rows += [row for _created, _id, row in sorted(listed, key=lambda item: item[:2])]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        say("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return OK


def show_master(run: dict, chains: list[dict]) -> int:
    """The run, every step of its master with its state and chain, and the run's last 10 events."""
    say(masters.dumps(run).rstrip())
    by_id = {chain["chain_id"]: chain for chain in chains}
    current = by_id.get(run["chain_id"] or "")
    say(f"current chain: {current['chain_id']} ({current['state']})" if current else "current chain: none")
    found = open_plan(f"{run['repo']}/{run['plan']}")
    say("steps:" if not isinstance(found, str) else f"steps: unavailable ({found})")
    for item in [] if isinstance(found, str) else found[1].steps:
        ids = run["chains"].get(str(item.n), [])
        names = ", ".join(f"{cid} ({by_id[cid]['state'] if cid in by_id else 'missing'})" for cid in ids) or "no chain"
        say(f"  {item.n}. {item.title} [{item.status or 'todo'}] {names}")
    lines: list[str] = []
    unreadable = False
    try:
        for line in (store.state_dir() / "events.jsonl").read_text().splitlines():
            if f'"master_id": "{run["master_id"]}"' in line:
                lines.append(line)
    except FileNotFoundError:
        pass
    except OSError:
        unreadable = True
    say("recent events:" if lines else "events log unreadable" if unreadable else "no events logged")
    for line in lines[-10:]:
        say("  " + line)
    return OK


def cleanup_lines(chain: dict) -> list[str]:
    """One line for each worktree-removal entry of the chain that is not done (pending, kept or gave-up), with its reason."""
    lines = []
    for entry in chain.get("cleanup") or []:
        if entry.get("state") == "done":
            continue
        why = f": {entry['reason']}" if entry.get("reason") else ""
        lines.append(f"worktree cleanup {entry['state']}: {entry['repo_dir']} {entry['branch']} (PR {entry['pr']}, "
                     f"{entry['attempts']} failed attempt(s)){why}")
    return lines


def cmd_show(args: argparse.Namespace, adapter: stage_chain_sessions.Sessions | None = None) -> int:
    try:
        chains = load_all(lenient=True)
        run = find_run(args.ref, load_runs_lenient())
        if run is not None:
            return show_master(run, chains)
        chain = pick_chain(args.ref, chains)
        refuse_review_only(chain)
    except Refusal as exc:
        return fail(exc.code, str(exc))
    say(stage_chain.dumps(chain).rstrip())
    listing = stop_listing([chain], adapter)
    say("next: " + next_action(chain, gone_facts([chain], adapter, listing).get(chain["chain_id"]),
                               resume_facts_of([chain], adapter, listing).get(chain["chain_id"]),
                               stage_usage.hold_view(chains, store.now())))
    if unconfirmed_launch(chain):
        say("NOTE: " + intent_advice(chain))
    for line in cleanup_lines(chain):
        say(line)
    if chain["repo"] != "stronghold" and (isinstance(chain.get("after_merge"), dict)
                                          or chain.get("link") == stage_chain.AFTER_MERGE):
        show_after_merge_question(chain)
    lines: list[str] = []
    with contextlib.suppress(OSError):
        for line in (store.state_dir() / "events.jsonl").read_text().splitlines():
            if f'"chain": "{chain["chain_id"]}"' in line:
                lines.append(line)
    say("recent events:" if lines else "no events logged")
    for line in lines[-10:]:
        say("  " + line)
    return OK


def show_after_merge_question(chain: dict) -> None:
    """The newest after-merge record's `question` (the steps the user is asked to do, in full: the notice only counts
    them). Read through the record check; a stale record is shown as well, since its text is what the user last saw."""
    verdict = check_record(f"{chain['repo']}/{chain['plan']}", stage_chain.AFTER_MERGE)
    record = verdict.get("record")
    question = record.get("evidence", {}).get("question") if isinstance(record, dict) \
        and isinstance(record.get("evidence"), dict) else None
    if isinstance(question, str) and question:
        say("after-merge question:")
        for line in question.splitlines():
            say("  " + line)


def mark_cancelled(chain: dict, stamp: int) -> str:
    """The chain as the user's cancel leaves it (changed in place); returns its state before."""
    was = chain["state"]
    chain.update(state="cancelled", state_since=stamp, updated_at=max(stamp, chain["updated_at"]),
                 reason="cancelled by the user", held_state=None)
    for key in stage_chain.RETRY_KEYS:  # no retry outlives its chain
        chain.pop(key, None)
    return was


def chains_to_cancel(run: dict, chains: list[dict]) -> list[dict]:
    """The active chains of a run's current step (or of its master review) that its cancel also cancels: found by the
    run's own id and by `parent`, so a chain saved before a crash recorded it is found too. A chain that waits for the
    user's merge is left alone."""
    wanted = {run["chain_id"]} if run["chain_id"] else set()
    wanted.update(chain["chain_id"] for chain in masters.chains_for_run(chains, run["master_id"], run["step"]))
    if run["step"] is None or run["state"] == "reviewing":
        wanted.update(chain["chain_id"] for chain in masters.chains_for_run(chains, run["master_id"], None))
    return [chain for chain in chains if chain["chain_id"] in wanted and store.is_active(chain)
            and chain["state"] != "waiting-merge"]


def cancel_master(run: dict, chains: list[dict]) -> tuple[dict, list[dict]]:
    """Cancel a master run, then its current chain, under the caller's lock. The run is written first: a crash between
    the two (`master-cancelled`) leaves a live chain the user can cancel and a cancelled run, never a notice that the
    user cancelled the step."""
    if run["state"] in masters.TERMINAL:
        raise Refusal(NOTHING, f"master run {run['master_id']} is already {run['state']}")
    stamp = store.now()
    was = run["state"]
    run.update(state="cancelled", state_since=stamp, updated_at=max(stamp, run["updated_at"]), reason="cancelled by the user",
               notice_owed=False)
    masters.save_run(run)
    store.append_events([{"ts": stamp, "event": "master-cancel", "master_id": run["master_id"], "from": was}])
    crash_point("master-cancelled")
    stopped = []
    for chain in chains_to_cancel(run, chains):
        previous = mark_cancelled(chain, stamp)
        store.save_chain(chain)
        store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "cancel", "from": previous,
                              "master_id": run["master_id"]}])
        stopped.append(chain)
    return run, stopped


def report_cancelled_chain(chain: dict) -> None:
    """What the user is told after a chain was cancelled: the sessions it started are not stopped."""
    live = [s.get("short_id") or s.get("session_id") for s in chain["sessions"] if s.get("short_id") or s.get("session_id")]
    intent = chain.get("intent")
    if isinstance(intent, dict) and intent.get("phase") in ("launching", "launched"):
        live.append(intent.get("short_id") or f"unconfirmed launch of {intent.get('name')}")
        say("a launch was decided but never confirmed: a session may be running. Cancelling never launches, adopts or "
            "stops it, and a session that turns up later stays untouched. To go on: check `claude agents`, stop any "
            f"session of that launch, then start again: make chain-start PLAN={chain['repo']}/{chain['plan']}")
    if live:
        say("sessions this chain started are not stopped; stop any still running with: claude stop <id>  ("
            + ", ".join(str(item) for item in live) + ")")


def cmd_cancel(args: argparse.Namespace) -> int:
    try:
        with store.locked():
            chains = load_all(lenient=True)
            run = find_run(args.ref, load_runs_lenient())
            if run is not None:
                require_user()
                run, stopped = cancel_master(run, chains)
            else:
                chain = pick_chain(args.ref, chains)
                refuse_review_only(chain)
                if chain["state"] in stage_chain.TERMINAL:
                    return fail(NOTHING, f"chain {chain['chain_id']} is already {chain['state']}")
                stamp = store.now()
                was = mark_cancelled(chain, stamp)
                store.save_chain(chain)
                store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "cancel", "from": was}])
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    if run is not None:
        say(f"master run {run['master_id']} cancelled: no further step starts"
            + (f"; chain {', '.join(c['chain_id'] for c in stopped)} cancelled too" if stopped else "")
            + ("; no chain was running (a PR that waits for your merge is left alone)" if not stopped else ""))
        for chain in stopped:
            report_cancelled_chain(chain)
        return OK
    say(f"chain {chain['chain_id']} cancelled")
    report_cancelled_chain(chain)
    return OK


# ----------------------------------------------------------------------------- after-merge: leave, and start by hand

LEAVE_STATES = ("needs-user", "blocked", "parked")  # where an after-merge chain waits for the user
LEAVE_REASON_MAX = 200  # plan-mark's own bound on one --reason
MARK_TIMEOUT, SYNC_TIMEOUT, KILL_GRACE = 30, 30, 2  # seconds: the plan edit, the plans sync, collecting a killed call


def stamped() -> str:
    """The wall-clock stamp that starts a logged external-call line."""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def run_call(what: str, argv: list[str], timeout: float, cwd: Path,
             env_for_limit: Callable[[float], dict[str, str]] | None = None) -> dict:
    """One external call in its own process group with a hard timeout (a hung child is killed with its group), logged
    with its result code and duration. Returns {"code", "error"} and never raises; a timeout has code None.
    `env_for_limit`, when given, maps the clamped timeout to the child's environment (a sync that bounds its own steps)."""
    limit = min(timeout, stage_result.cmd_timeout())
    started = time.monotonic()
    print(f"{stamped()} stage-chain: {what}: start (timeout {limit:g}s)", file=sys.stderr)
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                start_new_session=True, env=env_for_limit(limit) if env_for_limit else None)
    except OSError as exc:
        print(f"{stamped()} stage-chain: {what}: could not run ({type(exc).__name__})", file=sys.stderr)
        return {"code": 127, "error": f"could not run: {type(exc).__name__}"}
    try:
        output, _ = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=KILL_GRACE)
        print(f"{stamped()} stage-chain: {what}: timed out after {limit:g}s", file=sys.stderr)
        return {"code": None, "error": f"timed out after {limit:g}s"}
    error = stage_result.mask(" ".join((output or "").split())[-300:]) if proc.returncode else ""
    print(f"{stamped()} stage-chain: {what}: rc={proc.returncode} in {time.monotonic() - started:.1f}s"
          + (f": {error}" if error else ""), file=sys.stderr)
    return {"code": proc.returncode, "error": error}


class LeaveCalls:
    """The two outside calls of `chain-leave`: the plan edit and the plans sync. Each answers {"code", "error"}."""

    def mark_left(self, plan_arg: str, reason: str | None) -> dict:
        raise NotImplementedError

    def sync(self, message: str) -> dict:
        raise NotImplementedError


class RealLeaveCalls(LeaveCalls):
    def mark_left(self, plan_arg: str, reason: str | None) -> dict:
        argv = [str(stage_result.SCRIPTS_DIR / "plan-mark.sh"), plan_arg, "after-merge-leave"]
        if reason:
            argv += ["--reason", reason]
        return run_call("plan-mark after-merge-leave", argv, MARK_TIMEOUT, stage_result.stronghold_root())

    def sync(self, message: str) -> dict:
        script = str(stage_result.SCRIPTS_DIR / "stronghold-sync.sh")
        if stage_result.test_mode():  # never the real sync under the test seams: a stub, or nothing
            script = stage_result.seam_env("STAGE_CHAIN_SYNC") or ""
            if not script:
                return {"code": 0, "error": ""}
        return run_call("stronghold-sync", [script, message], SYNC_TIMEOUT, stage_result.stronghold_root(),
                        env_for_limit=stage_result.sync_env)


class FakeLeaveCalls(LeaveCalls):
    """Test double: scripted answers (default: success); every call is recorded."""

    def __init__(self, mark: dict | None = None, sync: dict | None = None) -> None:
        self.mark, self.synced = mark or {"code": 0, "error": ""}, sync or {"code": 0, "error": ""}
        self.calls: list[tuple] = []

    def mark_left(self, plan_arg: str, reason: str | None) -> dict:
        self.calls.append(("mark", plan_arg, reason))
        return dict(self.mark)

    def sync(self, message: str) -> dict:
        self.calls.append(("sync", message))
        return dict(self.synced)


def leave_refusal(chain: dict) -> str | None:
    """Why `chain-leave` does not apply to this chain, or None when it waits on after-merge items: stopped for the
    user (needs-user, blocked, parked) and carrying a usable `after_merge` marker with the link at the stage or, for a
    split-path hold, still at split-pr (the marker, not the link, says the stage was reached)."""
    label = f"chain {chain['chain_id']} for {chain['repo']}/{chain['plan']}"
    if chain["state"] in stage_chain.TERMINAL:
        return f"{label} is already {chain['state']}: there is nothing to leave"
    if chain["state"] not in LEAVE_STATES:
        return f"{label} is {chain['state']}, not waiting for you; chain-leave answers a needs-user, blocked or parked chain"
    marker = chain.get("after_merge")
    if not isinstance(marker, dict) or stage_chain.after_merge_problems(marker):
        return f"{label} is not waiting on after-merge items"
    if chain["link"] not in (stage_chain.AFTER_MERGE, "split-pr"):
        return f"{label} is not at the after-merge stage (it is at {chain['link']})"
    return None


def left_chain(chain: dict, stamp: int) -> str:
    """The chain as `chain-leave` leaves it (changed in place): finished. Returns its state before."""
    was = chain["state"]
    chain.update(state="finished", state_since=stamp, updated_at=max(stamp, chain["updated_at"]),
                 reason="after-merge items left by the user", held_state=None, resume_to=None, last_hold=None)
    chain["after_merge"].pop("answered_at", None)
    for key in stage_chain.RETRY_KEYS:
        chain.pop(key, None)
    return was


def left_alert(chain: dict) -> dict:
    return {"type": "alert", "kind": "info", "plan": f"{chain['repo']}/{chain['plan']}", "stage": chain["link"],
            "text": "after-merge items left by you; the chain is finished"}


def cmd_leave(args: argparse.Namespace, calls: LeaveCalls | None = None) -> int:
    """`leave REF [--reason TEXT]`: mark the plan's remaining after-merge items left (plan-mark, under the chain lock)
    and finish the chain. A refusal, or a plan-mark failure, changes neither the chain nor the plan."""
    calls = calls or RealLeaveCalls()
    reason = args.reason.strip() if isinstance(args.reason, str) else None
    if reason is not None and not (1 <= len(reason) <= LEAVE_REASON_MAX and "\n" not in reason and "\r" not in reason):
        return fail(USAGE, f"--reason must be one line of 1 to {LEAVE_REASON_MAX} characters; nothing changed")
    try:
        require_user()
        with store.locked():
            chain = pick_chain(args.ref, load_all())
            why = leave_refusal(chain)
            if why:
                raise Refusal(USAGE, f"{why}; nothing changed")
            plan_arg = f"{chain['repo']}/{chain['plan']}"
            marked = calls.mark_left(plan_arg, reason)
            if marked.get("code") != 0:
                raise Refusal(DENIED, f"plan-mark could not mark the items left ({marked.get('error') or 'failed'}); "
                                      "the chain and the plan are unchanged")
            stamp = store.now()
            was = left_chain(chain, stamp)
            store.save_chain(chain)
            store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "after-merge-left", "from": was,
                                  "reason": reason or ""}])
            enqueue_alerts([left_alert(chain)], chain, stamp)
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    synced = calls.sync(f"plans({chain['repo']}): after-merge leave {chain['plan']}")
    if synced.get("code") != 0:
        print(f"stage-chain: the plans sync did not finish ({synced.get('error') or 'failed'}); the plan edit is saved "
              "locally and goes out with the next sync", file=sys.stderr)
    say(f"chain {chain['chain_id']} finished: the remaining after-merge items of {plan_arg} are marked left")
    return OK


def manifest_present(bucket: str, name: str) -> bool:
    """True when the plan has a split manifest file, readable or not (an unreadable one must never read as "no split")."""
    try:
        plan_path = stage_result.find_plan(bucket, name)
        return bool(plan_path) and (plan_path.parent / "split" / "split-manifest.md").exists()
    except Exception:  # noqa: BLE001 - cannot tell: treat as present so the caller refuses
        return True


def merged_pr_evidence(plan_arg: str, chains: list[dict], reader: stage_chain_pr.PrReader) -> int:
    """The merged PR number the after-merge stage will name, or a Refusal. A split's manifest decides alone: every row
    merged, and the LAST row's PR. Otherwise the plan's newest finished chain with a PR, read as MERGED through
    `pr-state.sh --json` (a read that fails or times out is a refusal, never a guess)."""
    bucket, name = stage_result.split_plan_arg(plan_arg)
    rows = manifest_rows({"repo": bucket, "plan": name})
    if not rows and manifest_present(bucket, name):
        raise Refusal(USAGE, f"the split manifest of {plan_arg} exists but cannot be read: nothing created")
    if rows:
        if not stage_result.all_merged(rows):
            raise Refusal(USAGE, f"{plan_arg} is a split with parts that are not merged yet")
        number = last_row_pr(rows)
        if number is None:
            raise Refusal(USAGE, f"the split manifest of {plan_arg} has no readable last part PR")
        return number
    finished = [c for c in chains if (c["repo"], c["plan"]) == (bucket, name) and c["state"] == "finished"
                and stage_chain.is_int(c.get("pr")) and isinstance(c.get("pr_repo_dir"), str)]
    if not finished:
        raise Refusal(USAGE, f"no merged PR is on record for {plan_arg} (no finished chain with a PR, no fully merged split)")
    newest = max(finished, key=lambda c: (c["created_at"], c["chain_id"]))
    try:
        answer = reader.read(newest["pr_repo_dir"], newest["pr"], stage_chain_pr.timeout_for(None) or 60.0)
    except Exception as exc:  # noqa: BLE001 - a crash in the reader reads as "cannot tell", never as merged
        answer = stage_chain_pr.failed(f"reader failed: {type(exc).__name__}")
    answer = answer if isinstance(answer, dict) else stage_chain_pr.failed("reader gave no answer")
    if not merged_answer({"event": "poll", "exit": answer.get("exit"), "data": answer.get("data")}):
        why = answer.get("error") or "it does not read as merged"
        raise Refusal(USAGE, f"PR {newest['pr']} of {plan_arg} is not confirmed merged: {why}")
    return newest["pr"]


def after_merge_checks(plan_arg: str, chains: list[dict], reader: stage_chain_pr.PrReader) -> tuple[int, int]:
    """(merged PR, item count) for a by-hand after-merge start, or a Refusal; nothing is written here."""
    if store.read_mode() != "live":
        raise Refusal(OBSERVE_MODE, "chaining is not live (mode is observe): nothing created")
    if store.load_config().get("valid") is not True:
        raise Refusal(BAD_STATE, "config.json is unreadable or has a bad value: nothing created")
    start_checks(plan_arg, stage_chain.AFTER_MERGE, chains)
    found = open_plan(plan_arg, completed_ok=True)
    if isinstance(found, str):
        raise Refusal(NO_PLAN, found)
    try:
        count = len(plan_parse.after_merge_boxes(found[1]))
    except Exception as exc:  # noqa: BLE001 - an unreadable plan is "unknown", never "no items"
        raise Refusal(BAD_STATE, f"the after-merge items of {plan_arg} cannot be read ({type(exc).__name__})") from exc
    if count < 1:
        raise Refusal(NOTHING, f"{plan_arg} has no unticked after-merge items: nothing to check")
    return merged_pr_evidence(plan_arg, chains, reader), count


def cmd_after_merge(args: argparse.Namespace, reader: stage_chain_pr.PrReader | None = None) -> int:
    """`after-merge <repo>/<plan>`: start the after-merge checks by hand for a plan that already merged and has no live
    chain. Every refusal leaves nothing created."""
    if stage_chain.AFTER_MERGE_ROWS not in stage_chain.ENABLED_STEPS:
        return fail(USAGE, "after-merge chaining is not enabled yet")
    try:
        bucket, name = stage_result.split_plan_arg(args.plan)
    except stage_result.Usage as exc:
        return fail(USAGE, str(exc))
    if bucket == "stronghold":
        return fail(USAGE, "after-merge checks do not run for stronghold plans")
    reader = reader or stage_chain_pr.RealPrReader()
    try:
        number, count = after_merge_checks(args.plan, load_all(), reader)  # the PR read happens outside the lock
        with store.locked():
            chains = load_all()
            start_checks(args.plan, stage_chain.AFTER_MERGE, chains)  # an active chain made meanwhile refuses here
            if store.read_mode() != "live":  # chain-observe typed since the first check
                raise Refusal(OBSERVE_MODE, "chaining is not live (mode is observe): nothing created")
            stamp = store.now()
            chain = stage_chain.new_chain(store.new_chain_id(stamp), bucket, name, stage_chain.AFTER_MERGE, False, stamp)
            chain["after_merge"] = {"pr": number, "since": stamp, "boxes": count}
            store.save_chain(chain)
            store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "start", "plan": args.plan,
                                  "from": stage_chain.AFTER_MERGE, "shadow": False, "pr": number, "boxes": count}])
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    say(f"chain {chain['chain_id']} started for {args.plan}: after-merge checks of PR {number} ({count} item(s)); "
        "the watcher launches the session within a minute")
    return OK


# ----------------------------------------------------------------------------- resume

def repair_prompt(chain: dict, stage: str, action: dict, records: dict | None) -> str | None:
    """The prompt of a fresh-launch repair (`rerun-stage`, `push-again`), built only from the folder and branch the chain
    saved (`SAFE_ARG`) and never from a record's text; the authorizing record is the repaired one, not a `run-plan`
    record. None when the action is not a repair of that stage."""
    kind = action.get("repair")
    if kind not in ("rerun-stage", "push-again"):
        return None
    repo_dir, branch = action.get("repo_dir"), action.get("branch")
    if stage == "git-push":
        if isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch):
            return f"/git-push {repo_dir}:{branch}"
        raise stage_chain_sessions.LaunchRefused("no plain repo directory and branch saved for the repair launch")
    if stage == "split-pr" and kind == "rerun-stage":
        return split_prompt(chain, records, action.get("record_id"), repaired=True)
    return None


def launch_prompt(chain: dict, stage: str, records: dict | None, record_id: str | None = None,
                  action: dict | None = None) -> str:
    """The prompt of a launch: exactly the stage's slash command. Raises LaunchRefused (nothing was started) when it
    cannot be built from the very record that authorized the launch, so a placeholder is never sent."""
    plan = f"{chain['repo']}/{chain['plan']}"
    if isinstance(action, dict):
        repaired = repair_prompt(chain, stage, action, records)
        if repaired is not None:
            return repaired
    if stage == stage_chain.FIRST_STAGE:
        return plan_creator_prompt(chain)
    if stage in ("plan-reviewer", "run-plan"):
        return f"/{stage} {plan}"
    if stage == "git-push":
        verdict = (records or {}).get("run-plan")
        rec = verdict.get("record") if isinstance(verdict, dict) else None
        rec = rec if isinstance(rec, dict) else {}
        repo_dir, branch = rec.get("repo_dir"), rec.get("branch")
        if rec.get("record_id") != record_id or record_id is None:
            raise stage_chain_sessions.LaunchRefused("the run-plan record is not the one that authorized this launch")
        if isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch):
            return f"/git-push {repo_dir}:{branch}"
        raise stage_chain_sessions.LaunchRefused("no plain repo directory and branch in the run-plan record")
    if stage == "pr-review-fixer" and isinstance(action, dict) and stage_chain.is_int(action.get("main_run")):
        repo_dir = chain.get("pr_repo_dir")  # the failed run of main: no PR of the chain is named
        if isinstance(repo_dir, str) and SAFE_ARG.match(repo_dir) and action["main_run"] > 0:
            return f"/pr-review-fixer --ci --main-run {action['main_run']} {repo_dir} --plan {plan}"
        raise stage_chain_sessions.LaunchRefused("no plain repo directory or run id for the failed run on main")
    if stage == "pr-review-fixer":
        repo_dir, branch = chain.get("pr_repo_dir"), chain.get("pr_branch")
        if isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch) \
                and stage_chain.is_int(chain.get("pr")):
            return f"/pr-review-fixer --ci {repo_dir}:{branch} --plan {plan}"
        raise stage_chain_sessions.LaunchRefused("no plain repo directory and branch for the PR this chain follows")
    if stage == "split-pr":
        return split_prompt(chain, records, record_id)
    if stage == stage_chain.AFTER_MERGE:
        return after_merge_prompt(chain, plan)
    raise stage_chain_sessions.LaunchRefused(f"no launch prompt exists for {stage} yet")


def after_merge_prompt(chain: dict, plan: str) -> str:
    """`/after-merge <repo>/<plan> --pr <N>`, plus ` --answered` only when the chain saved `after_merge.answered_at`
    (set by an accepted `chain-resume`, so only the session that follows the user's answer may take the user's word),
    plus ` --master <master_repo>/<master> --step <step>` when the chain has a valid `parent` whose parts are all plain
    arguments (`SAFE_ARG`; otherwise the suffix is omitted, never half written).
    LaunchRefused when the chain has no merged PR number to name."""
    state = chain.get("after_merge")
    state = state if isinstance(state, dict) else {}
    if not stage_chain.is_int(state.get("pr")) or state["pr"] < 1:
        raise stage_chain_sessions.LaunchRefused("the chain has no merged PR number for the after-merge stage")
    suffix = " --answered" if stage_chain.is_int(state.get("answered_at")) else ""
    return f"/after-merge {plan} --pr {state['pr']}{suffix}{after_merge_master_suffix(chain.get('parent'))}"


def after_merge_master_suffix(parent: object) -> str:
    """` --master <master_repo>/<master> --step <step>` for a well formed parent of plain arguments, else empty."""
    if stage_chain.parent_problems(parent, False):
        return ""
    parts = (parent["master_repo"], parent["master"], parent["step"])
    if not all(isinstance(part, str) and SAFE_ARG.match(part) for part in parts):
        return ""
    return f" --master {parts[0]}/{parts[1]} --step {parts[2]}"


def plan_creator_prompt(chain: dict) -> str:
    """`/plan-creator step <N> of <master> (repo <dir>) <plan>.md`: what `make plan-next` prints for the step, then the
    name of the plan file to write, all on one line. Every part must be a plain argument, else nothing starts."""
    if chain.get("request") is not None:
        return request_prompt(chain)
    parent = chain.get("parent")
    if stage_chain.parent_problems(parent, False):
        raise stage_chain_sessions.LaunchRefused("the chain has no usable step to plan")
    repo_dir = bucket_repo_dir(chain["repo"])
    parts = (parent["step"], parent["master"], repo_dir, f"{chain['plan']}.md")
    if not all(isinstance(part, str) and SAFE_ARG.match(part) for part in parts):
        raise stage_chain_sessions.LaunchRefused("the step, master, repo or plan name is not a plain argument")
    return f"/plan-creator step {parts[0]} of {parts[1]} (repo {parts[2]}) {parts[3]}"


def bucket_repo_dir(bucket: str) -> str | None:
    """The repo directory a plan-creator session is told to work in: `stronghold` for the stronghold bucket, else the
    directory whose `Plans bucket` seam names the bucket; None when there is none."""
    if bucket == "stronghold":
        return "stronghold"
    found = stage_result.find_repo_dir(bucket)
    return found[0] if found else None


def request_prompt(chain: dict) -> str:
    """`/plan-creator (repo <dir>) <repo>/<plan>.md from the request in <path> in topic <topic>`. The request text never
    enters the prompt: only the path of the file, which the session reads itself. Raises LaunchRefused when the chain's
    request is not well formed or the bucket has no repo directory (nothing starts: the session would have to guess)."""
    if stage_chain.request_problems(chain) or chain.get("parent") is not None:
        raise stage_chain_sessions.LaunchRefused("the chain has no usable request to plan from")
    repo_dir = bucket_repo_dir(chain["repo"])
    if repo_dir is None:
        raise stage_chain_sessions.LaunchRefused("no repo directory for the bucket")
    request = chain["request"]
    topic = request.split("/")[-3]
    plan_file = f"{chain['repo']}/{chain['plan']}.md"
    if not all(SAFE_ARG.match(part) for part in (repo_dir, plan_file, topic)):  # the request path was checked by request_problems
        raise stage_chain_sessions.LaunchRefused("the repo, plan or topic is not a plain argument")
    return f"/plan-creator (repo {repo_dir}) {plan_file} from the request in {request} in topic {topic}"


def split_prompt(chain: dict, records: dict | None, record_id: str | None, repaired: bool = False) -> str:
    """`/split-pr --pre-pr --handoff <file>` (the file the git-push record named; with the manifest beside it the skill
    resumes at the next unmerged part), else `/split-pr <branch>`. The first launch must come from the very git-push
    record that authorized it; a launch after a merge (`merge:pr<N>`) from what the chain saved at that first launch."""
    if not repaired and not (isinstance(record_id, str) and record_id.startswith("merge:")):
        verdict = (records or {}).get("git-push")
        rec = verdict.get("record") if isinstance(verdict, dict) else None
        if not isinstance(rec, dict) or record_id is None or rec.get("record_id") != record_id:
            raise stage_chain_sessions.LaunchRefused("the git-push record is not the one that authorized this launch")
    handoff, branch = chain.get("split_handoff"), chain.get("split_branch")
    if not handoff and not branch:  # a chain started from a running split: the handoff may sit beside the manifest
        try:
            plan_file = stage_result.find_plan(chain["repo"], chain["plan"])
            beside = plan_file.parent / "split" / "split-handoff.md" if plan_file else None
            handoff = str(beside) if beside is not None and beside.is_file() else None
        except Exception:  # noqa: BLE001 - nothing found means the launch is refused below
            handoff = None
    if isinstance(handoff, str) and stage_chain.REQUEST_PATH.match(handoff) and ".." not in handoff:
        if not Path(handoff).is_relative_to(stage_result.plans_dir()):
            raise stage_chain_sessions.LaunchRefused("the handoff file is not under the plans folder")
        return f"/split-pr --pre-pr --handoff {handoff}"
    if isinstance(branch, str) and SAFE_ARG.match(branch):
        return f"/split-pr {branch}"
    raise stage_chain_sessions.LaunchRefused("no handoff file or plain branch saved for the split")


def checkout_busy(chain: dict, listing: list[dict] | None) -> bool | None:
    """Is a session that is not this chain's working in the checkout of the PR's branch (the user's own push or fix)?
    A worktree of the branch is `<repo-dir>/.claude/worktrees/<branch with / as ->`; a live session whose directory is
    that one (slug as `wt_slug_dns`) or inside it counts. Only a session whose listed directory is the worktree is seen;
    the fixer's own dirty-tree and divergence checks are the backstop for a push typed elsewhere. None when the session list could not be read (unknown, which callers treat as busy)."""
    if listing is None:
        return None
    repo_dir, branch = chain.get("pr_repo_dir"), chain.get("pr_branch")
    if not (isinstance(repo_dir, str) and isinstance(branch, str) and repo_dir and branch):
        return None
    slug = re.sub(r"[^a-z0-9-]", "-", branch.lower()).lstrip("-")[:40].rstrip("-")  # wt_slug_dns in lib/wt-lib.sh
    if not slug:
        return None
    wanted = f"/{repo_dir}/.claude/worktrees/{slug}"
    # an earlier fixer round of this chain still alive in the checkout counts too: never two fixers on one branch
    mine = {s.get("session_id") for s in chain["sessions"] if s.get("session_id") and s.get("stage") != "pr-review-fixer"}
    for entry in listing:
        cwd = entry.get("cwd")
        if not is_live(entry) or entry.get("sessionId") in mine or not isinstance(cwd, str):
            continue
        if cwd.rstrip("/").endswith(wanted) or f"{wanted}/" in f"{cwd.rstrip('/')}/":
            return True
    return False


GATE_STALE = 4 * 3600  # a `running` gate result with no hostq job that has not been touched this long is dead


GIT_TIMEOUT = 8  # seconds per git read of the in-flight check (five at most: well inside the tick budget)


def _git(cwd: Path, *args: str) -> tuple[int, str]:
    return stage_result.git(cwd, *args, timeout=GIT_TIMEOUT)


def _worktree_of(repo: Path, branch: str) -> tuple[Path | None, str | None]:
    """(worktree path of the branch, None) | (None, None) when it is checked out nowhere | (None, why) unreadable."""
    rc, out = _git(repo, "worktree", "list", "--porcelain")
    if rc != 0:
        return None, "the worktree list could not be read"
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}" and path:
            return Path(path), None
    return None, None


def branch_in_flight(chain: dict, now: float | None = None) -> str | None:
    """Evidence that does not depend on a session's directory that the user (or another session) is working on the PR's
    branch: a push gate still running for it, uncommitted tracked changes in its worktree, local commits that are not
    on the PR head (an unpushed fix or a push in its review phase). Read-only git, each call bounded by a timeout.
    None when none of them shows; otherwise a reason. A read that fails or times out is a reason too (never a launch
    on a guess). The window this cannot see: the user's session thinking in a clean, fully pushed checkout, where
    there is nothing in flight to collide with; if it then edits and pushes, git refuses the non-fast-forward push
    (the chain never force-pushes), so the worst case is a refused second push, not lost work."""
    repo_dir, branch, head = chain.get("pr_repo_dir"), chain.get("pr_branch"), chain.get("pr_head")
    if not (isinstance(repo_dir, str) and repo_dir and isinstance(branch, str) and branch
            and isinstance(head, str) and head):
        return "the PR's repository, branch or head is unknown"
    repo = stage_result.stronghold_root() / repo_dir
    rc, tip = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if rc == 1 and not tip:
        return None  # not a local branch here: no checkout, no gate, no unpushed commit
    if rc != 0 or not tip:
        return "the local branch could not be read"
    rc, common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc != 0 or not common:
        return "the repository's git directory could not be read"
    clock = time.time() if now is None else now
    for path in sorted((Path(common) / "push-gate").glob("*.json")):  # a gate result is per sha: look at all of the branch
        try:
            data = json.loads(path.read_text())
            age = clock - path.stat().st_mtime
        except (OSError, ValueError):
            continue  # unreadable files are not evidence (the gate itself ignores them too)
        if not isinstance(data, dict) or data.get("branch") != branch or data.get("status") != "running":
            continue
        if push_gate.interrupted(data) or (not isinstance(data.get("hostq_job"), str) and age > GATE_STALE):
            continue  # its job is gone (or never had one and has not moved for hours): it will never finish
        return f"a push gate is running for this branch (result {path.name[:7]})"
    worktree, why = _worktree_of(repo, branch)
    if why:
        return why
    if worktree is not None:
        rc, dirty = _git(worktree, "status", "--porcelain", "--untracked-files=no")
        if rc != 0:
            return "the branch's worktree could not be read"
        if dirty:
            return "the branch's worktree has uncommitted changes"
    rc, _ = _git(repo, "merge-base", "--is-ancestor", tip, head)
    if rc == 128:  # git cannot name an object: usually the PR head was made on GitHub or pushed from another machine
        known, _out = _git(repo, "cat-file", "-e", f"{head}^{{commit}}")
        if known != 0:
            return _tip_on_remote(repo, branch, tip)
    if rc == 1:
        return "the local branch has commits that are not on the PR"
    if rc != 0:
        return "the local branch and the PR head could not be compared"
    return None


def _tip_on_remote(repo: Path, branch: str, tip: str) -> str | None:
    """The PR head is not in this clone, so it cannot be compared. The local branch is still free of unpushed work when
    its tip is provably on the remote branch: equal to the remote-tracking ref or one of its ancestors (a push from here
    moves that ref). Anything else, or a ref that cannot be read, is a reason: uncertain always holds. The fixer then
    fetches the branch itself and fast-forwards (ci-mode.md step 5)."""
    rc, remote = _git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}")
    if rc != 0 or not remote:
        return "the PR head is not in this clone and origin/" + branch + " is unknown, so unpushed work cannot be ruled out"
    if remote == tip:
        return None
    rc, _ = _git(repo, "merge-base", "--is-ancestor", tip, remote)
    if rc == 0:
        return None
    return "the PR head is not in this clone and the local branch has commits that origin/" + branch + " does not contain"


def fixer_hold(chain: dict, listing: list[dict] | None) -> str | None:
    """Why a fixer must not start now (None: free). A session in the branch's checkout, or the evidence above."""
    busy = checkout_busy(chain, listing)
    if busy is None:
        return "the sessions in the PR's checkout could not be told apart"
    if busy:
        return "another session is working in the branch's checkout"
    return branch_in_flight(chain)


SPLIT_QUIET = 600  # an idle session with no sign of life this long has finished its turn


def dead_own_session(chain: dict, entry: dict, stamp: int) -> bool:
    """Is this listed entry a session of THIS chain that is dead (`world.dead_session`)? The first no-pid reading is the
    chain watch's `lost_since` (kept for the session the watch follows), the launch or resume is its newest entry."""
    sid = entry.get("sessionId")
    mine = [s["at"] for s in chain["sessions"] if s.get("session_id") == sid and stage_chain.is_int(s.get("at"))]
    if not isinstance(sid, str) or not mine:
        return False
    watch = chain.get("watch") if isinstance(chain.get("watch"), dict) else {}
    first = watch.get("lost_since") if watch.get("session_id") == sid else None
    return world.dead_session(entry, int(stamp), first, max(mine))


def _activity(entry: dict, sid: str, chain: dict, adapter: stage_chain_sessions.Sessions, stamp: int) -> str:
    """`gone` (finished, failed, stopped or dead), `busy` (working, or waiting for an answer), `recent` (idle but active in
    the last SPLIT_QUIET seconds), `quiet` (idle and silent) or `unknown` (activity could not be read: treated as `recent`)."""
    state, status = entry.get("state"), entry.get("status")
    if state in ("done", "failed", "stopped") or dead_own_session(chain, entry, stamp):
        return "gone"
    if state == "working" and _quiet_idle_working(entry, sid, chain, adapter, stamp):
        state = None  # a leftover `working` label on an idle, silent session with no live background work: idle
    elif state == "working" or (state is None and status in ("busy", "waiting")):
        return "busy"
    if state not in (None, "blocked"):
        return "unknown"
    try:
        seen = adapter.progress_at(sid, hostq_outputs(chain))
    except Exception:  # noqa: BLE001 - unreadable activity is never "idle"
        return "unknown"
    if not isinstance(seen, (int, float)) or isinstance(seen, bool):
        return "unknown"
    return "recent" if stamp - seen < SPLIT_QUIET else "quiet"


def _quiet_idle_working(entry: dict, sid: str, chain: dict, adapter: stage_chain_sessions.Sessions, stamp: int) -> bool:
    """Is a session labelled `working` really idle? The close path's rule (`idle_entry` with `quiet_working`: status
    `idle`, silent for the close path's quiet time against this tick's time, hostq output of the repo counting as progress) and
    its background work read with none live. Anything unread is not idle."""
    quiet = stage_chain_sessions.quiet_working(adapter, entry, now=stamp, extra=hostq_outputs(chain))
    if not stage_chain_sessions.idle_entry(entry, quiet):
        return False
    background = read_background_and_login(adapter, sid)["background"]
    return background.get("found") is True and background.get("live") == 0


def _idle_work_hold(chain: dict, adapter: stage_chain_sessions.Sessions, sid: str, stamp: int) -> dict | None:
    """For the earlier split-pr session, idle and silent: a `hold` verdict when its login expired, or when it still has
    its own background job (`working` before BACKGROUND_HUNG of silence, `hung` after). None when it has neither, or
    when its work could not be read (today's rule then decides). Never `stop`, never `continued`, never `busy`."""
    facts = read_background_and_login(adapter, sid)
    short, background = str(sid)[:8], facts["background"]
    live = background.get("live") if background.get("found") is True else 0
    if facts["login_expired"] is True:
        cause, why = "login", f"the earlier split session {short} login expired; run /login in it"
    elif isinstance(live, int) and live > 0:
        kinds = ", ".join(str(k) for k in background.get("kinds") or [])
        try:
            seen = whole_seconds(adapter.progress_at(sid, hostq_outputs(chain)))
        except Exception:  # noqa: BLE001 - unknown progress: the job's own start is the only sign of life
            seen = None
        stamps = [v for v in (seen, whole_seconds(background.get("oldest_at"))) if v is not None]
        if not stamps:
            return None
        if stamp - max(stamps) < stage_chain.BACKGROUND_HUNG:
            cause, why = "working", f"the earlier split session {short} is waiting on its background job ({kinds})"
        else:
            cause = "hung"
            why = f"the earlier split session {short} waited more than {stage_chain.BACKGROUND_HUNG // 60} minutes " \
                  f"on its background job ({kinds})"
    else:
        return None
    store.append_events_quietly([{"ts": stamp, "chain": chain.get("chain_id"), "event": "split-gate-work-hold",
                                  "session": short, "cause": cause, "live": live,
                                  "kinds": list(background.get("kinds") or [])}])
    return {"kind": "hold", "why": why, "busy": False, "needs_user": cause == "login"}


def manifest_rows(chain: dict) -> list[dict] | None:
    """Rows of the plan's split manifest, None when there is no readable one."""
    try:
        plan_path = stage_result.find_plan(chain["repo"], chain["plan"])
        return stage_result.read_manifest(plan_path) if plan_path else None
    except Exception:  # noqa: BLE001 - an unreadable manifest is "no manifest"
        return None


def split_tokens(chain: dict) -> list[str]:
    """The exact strings that tie a session to this split: the plan name, the original branch, every part branch of the
    manifest and the handoff path. Read fresh each time (the manifest changes as parts are pushed)."""
    tokens = [chain["plan"]]
    for value in (chain.get("split_branch"), chain.get("split_handoff")):
        if isinstance(value, str) and value:
            tokens.append(value)
    for row in manifest_rows(chain) or []:
        branch = row.get("branch")
        # a placeholder cell ("n/a", "tbd", "main") is not a branch: it would match ordinary prose of any session
        if isinstance(branch, str) and len(branch) >= 6 and ("/" in branch or "-" in branch) \
                and branch.lower() not in ("n/a", "tbd", "none", "-", "--"):
            tokens.append(branch)
    return list(dict.fromkeys(tokens))


def _token_pattern(tokens: list[str]) -> re.Pattern:
    """Whole-token match: `feat/x` never matches inside `feat/x-2` or `myfeat/x`; a plan name also matches as `<plan>.md`."""
    alternatives = "|".join(re.escape(token) for token in sorted(tokens, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9._-])(?:{alternatives})"
                      r"(?:(?=\.md(?![A-Za-z0-9._-]))|(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9]))")


def _relation(entry: dict, pattern: re.Pattern, adapter: stage_chain_sessions.Sessions) -> str:
    """`yes` (the session's name, or a user prompt from the start or the end of its conversation, holds a token of this
    split), `no` (readable, none does) or `unknown` (the conversation could not be read in time)."""
    if pattern.search(str(entry.get("name") or "")):
        return "yes"
    try:
        prompts = adapter.user_prompts(entry["sessionId"])
    except Exception:  # noqa: BLE001
        return "unknown"
    if prompts is None:
        return "unknown"
    if any(pattern.search(text) for text in prompts):
        return "yes"
    return "unknown" if getattr(prompts, "partial", False) else "no"  # a part of the conversation was not read


def _in_repo(chain: dict, entry: dict) -> bool:
    """Could the session be working in this chain's repo? An unknown directory counts (fail closed)."""
    cwd, found = entry.get("cwd"), stage_result.find_repo_dir(chain["repo"])
    if not isinstance(cwd, str) or found is None:
        return True
    repo, here = str(found[1]).rstrip("/"), cwd.rstrip("/")
    if chain["repo"] == "stronghold":  # the stronghold folder holds every other repo: only its own folder and worktrees
        return here == repo or here.startswith(repo + "/.claude/worktrees/")
    return here == repo or here.startswith(repo + "/")


def split_gate(chain: dict, adapter: stage_chain_sessions.Sessions, listing: list[dict] | None, stamp: int,
               caller: str | None = None) -> dict:
    """May the next part of a split start now? {"kind", "why", "busy", ["session_id"]}:
      free       nothing of the split is working: launch;
      stop       this chain's earlier /split-pr background session is idle and quiet: stop it, then launch;
      continued  that session is working again (the user carried on by hand): launch nothing, wait for its record;
      other      another live session (not this chain's) is working on the same split: wait for its record;
      hold       an idle terminal session that cannot be stopped, or an unreadable listing: wait, then ask.
    `busy` is true when the blocking session is working right now: not even `chain-resume --confirm` overrides that.
    A session is tied to the split by an exact token (plan name, original branch, any part branch, handoff path) in its
    name or in a user prompt from the start or the end of its conversation. A session whose conversation cannot be read
    blocks only while it is live, in this chain's repo folder and active in the last SPLIT_QUIET seconds: an unrelated
    session in another repo never holds the chain, and one in this repo lets go ten minutes after it goes quiet (the
    one-hour wait ends in a message, and `chain-resume --confirm` can start the part anyway).
    Fails closed: every doubt is `continued`, `other` or `hold`, never `free`."""
    if listing is None:
        return {"kind": "hold", "why": "the sessions could not be listed", "busy": False}
    owned = {s["session_id"] for s in chain["sessions"] if s.get("session_id")}
    if caller:  # the session that typed `chain-resume` is working by definition: it never blocks its own command
        owned.add(caller)
    old = next((s["session_id"] for s in reversed(chain["sessions"]) if s.get("stage") == "split-pr" and s.get("session_id")), None)
    verdict: dict = {"kind": "free", "why": "", "busy": False}
    entry = next((e for e in listing if e.get("sessionId") == old), None) if old else None
    if entry is not None:
        activity = _activity(entry, old, chain, adapter, stamp)
        short = str(old)[:8]
        if activity == "gone" and entry.get("state") in ("working", "blocked") and entry.get("kind") == "background":
            # listed alive but its process is dead: stopped through the same path as an idle one, and it never blocks
            verdict = {"kind": "stop", "session_id": old, "busy": False,
                       "why": f"the dead split session {short} is stopped first"}
        if activity == "busy":
            return {"kind": "continued", "why": f"the earlier split session {short} is working again", "busy": True}
        if activity in ("recent", "unknown"):  # idle but active a moment ago, or unreadable: wait, never launch or give up
            return {"kind": "hold", "why": f"the earlier split session {short} was active a moment ago", "busy": False}
        if activity == "quiet":
            held = _idle_work_hold(chain, adapter, old, stamp)  # read for this one session only
            if held is not None:
                return held
            if entry.get("kind") == "background":
                verdict = {"kind": "stop", "session_id": old, "busy": False,
                           "why": f"the idle split session {short} is stopped first"}
            else:
                return {"kind": "hold", "busy": False, "needs_user": True,
                        "why": f"the split session {short} is an open terminal session that cannot be "
                               "stopped by the chain; continue the split there, or close it"}
    pattern = _token_pattern(split_tokens(chain))
    for other in listing:
        sid = other.get("sessionId")
        if sid in owned or not isinstance(sid, str):
            continue
        activity = _activity(other, sid, chain, adapter, stamp)
        if activity == "gone":
            continue
        relation = _relation(other, pattern, adapter)
        if relation == "no" or (relation == "unknown" and (activity == "quiet" or not _in_repo(chain, other))):
            continue
        if activity in ("busy", "recent", "unknown"):
            what = "is working on this split" if relation == "yes" \
                else "is active in this repo and its conversation could not be read"
            return {"kind": "other", "why": f"another session ({sid[:8]}) {what}",
                    "busy": activity == "busy" and relation == "yes"}
    return verdict


def is_live(entry: dict, chain: dict | None = None, stamp: int | None = None) -> bool:
    """Possibly running. The pid is deliberately NOT required: a session reads `pid: null` for its first moments (the
    2026-12-27 smoke check saw it), and wrongly calling a starting session dead would allow a second launch. With the
    chain and the time, a session of that chain that `world.dead_session` calls dead is not live."""
    if entry.get("state") not in ("working", "blocked"):
        return False
    return not (chain is not None and stamp is not None and dead_own_session(chain, entry, stamp))


def live_duplicate(chain: dict, action: dict, listing: list[dict], stamp: int | None = None) -> str | None:
    """Why a launch would start a second session for the same stage, or None. Only a precaution: the saved intent and
    the used-record marks are the real guard, and a name can be changed by Claude, so this never IDENTIFIES a session.
    A dead session of this chain (`world.dead_session`) is not one."""
    owned = {s["session_id"] for s in chain["sessions"] if s.get("stage") == action["stage"] and s.get("session_id")}
    now = int(store.now()) if stamp is None else stamp
    for entry in listing:
        if not is_live(entry, chain, now):
            continue
        if entry.get("sessionId") in owned:
            return f"this chain's {action['stage']} session {str(entry['sessionId'])[:8]} is still running"
        if entry.get("name") == action["name"]:
            return f"a live session named {action['name']} already exists ({str(entry.get('sessionId'))[:8]})"
    return None


def resolve_session(adapter: stage_chain_sessions.Sessions, short: str, deadline: float | None) -> str | None:
    """The full sessionId of the session that printed `short`, matched on sessionId only (never the name), or None
    when it is not listed yet (the next tick adopts it) or the id is ambiguous."""
    for attempt in range(RESOLVE_TRIES):
        listing = safe_list(adapter)
        if listing is not None:
            found = [e["sessionId"] for e in listing if isinstance(e.get("sessionId"), str) and e["sessionId"].startswith(short)]
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                return None
        if attempt + 1 < RESOLVE_TRIES and (deadline is None or time.monotonic() + RESOLVE_PAUSE < deadline):
            time.sleep(RESOLVE_PAUSE)
        else:
            break
    return None


def _called_off(chain: dict, why: str, stamp: int) -> dict:
    intent = chain.get("intent")
    merge = isinstance(intent, dict) and intent.get("phase") == "launching" and intent.get("kind") == "launch" \
        and intent.get("stage") == "split-pr" and intent.get("observation") in ("pr-merged-split", "split-pending-idle")
    store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "launch-aborted", "why": why}])
    back = stage_chain.abort_intent(chain, why, stamp)
    if merge and back.get("state") in ("waiting-merge", "running"):
        stage_chain.put_split_hold(back, why, stamp)  # the merge launch was called off: the list says why the next part waits
    return back


def pushed_other_part(chain: dict) -> str | None:
    """Read the split manifest again: when a part other than the one just merged is already `pushed`, another session
    opened the next part and the chain must not start one beside it. Returns the message, None when none is pushed. An
    unreadable manifest passes (the session gate still applies and the first launch has no manifest yet)."""
    return _pushed_message(chain)


def pushed_rows(chain: dict) -> list[dict]:
    """Manifest rows (other than the merged part, and not acknowledged by the user) whose status begins with `pushed`."""
    rows = manifest_rows(chain)
    if not rows:
        return []
    merged = stage_result.row_for_pr(rows, chain.get("pr") if stage_chain.is_int(chain.get("pr")) else None)
    acked = chain.get("split_ack") if isinstance(chain.get("split_ack"), list) else []
    found = []
    for row in rows:
        words = str(row.get("status", "")).strip().lower().split()
        if row is merged or not words or words[0] != "pushed":
            continue
        if str(row.get("pr#") or "?") in acked:
            continue
        found.append(row)
    return found


def _pushed_message(chain: dict) -> str | None:
    rows = pushed_rows(chain)
    if not rows:
        return None
    row = rows[0]
    return (f"part {row.get('part', '?')} of the split is already pushed (PR {row.get('pr#') or '?'}) by another "
            "session, so the chain started nothing. Follow that PR yourself. When it is merged or closed, or you "
            f"have seen it and want the chain to go on anyway, run {stage_chain.resume_command(chain, confirm=True)} "
            "(confirming skips this check for the parts already pushed)")


def newer_split_record(chain: dict) -> str | None:
    """Why a `split-pending-idle` launch must not start after all: the earlier split session left a `split-pr` record
    written at or after the wait began (read again right before the call), which the machine reads as its answer. The
    wait's start is the one the launch decision saved in the intent. Fails closed: an unreadable record store or a
    wait without a start time is a reason."""
    intent = chain.get("intent")
    pending = intent.get("from_split_pending") if isinstance(intent, dict) else None
    since = pending.get("since") if isinstance(pending, dict) else None
    if not stage_chain.is_int(since):
        return "the wait for the earlier split session has no start time, so no part is started"
    verdict = check_record(f"{chain['repo']}/{chain['plan']}", "split-pr")
    status = verdict.get("status")
    if status == "missing":
        return None
    record = verdict.get("record")
    written = stage_chain.written_at(verdict)
    if written is None:
        return "the split-pr records could not be checked right before the launch"
    if isinstance(record, dict) and record.get("record_id") in chain.get("used", {}):
        return None  # a record this chain already acted on is history
    if stage_chain.known_merge_record(record, pending.get("pr"), chain.get("used")):
        return None  # a record about a merge the chain already knows is history too
    if written >= since or stage_chain.split_gap_record(chain, verdict, pending.get("pr"), intent.get("from_link_since")):
        return "the earlier split session left a new result just before the launch; the chain reads it first"
    return None


def _split_called_off(chain: dict, why: str, stamp: int) -> dict:
    """A merge launch called off at the last moment: the chain goes back to watching the PR and reads it again at once,
    so the machine decides afresh (it may now be `continued` by the user's session) instead of launching late."""
    chain = _called_off(chain, why, stamp)
    chain["pr_polled_at"] = None
    return chain


def late_user_push(chain: dict, records: dict | None, action: dict) -> str | None:
    """Why a chain-launched `/git-push` must not start after all: a `git-push` record for the same branch, written at or
    after the run-plan record that authorized it, exists now (read again under the state lock, right before `claude`).
    None when the launch may go ahead. What is left is the seconds between this read and the new session writing its own
    record; `/git-push` itself stops at a branch whose PR already exists (Step 11)."""
    if action.get("repair") in ("push-again", "rerun-stage"):
        # a repair is authorized by the repaired record, not a run-plan one: only a git-push record that is neither this
        # chain's own, nor used, nor under the repair's floor is the user's
        fresh = {"git-push": check_record(f"{chain['repo']}/{chain['plan']}", "git-push")}
        if fresh["git-push"].get("status") == "malformed" and not fresh["git-push"].get("record") \
                and not fresh["git-push"].get("path"):
            return "the git-push records could not be checked right before the launch"
        if stage_chain.repair_push_recorded(fresh, chain):
            return "a /git-push for this plan was recorded just before the repair launch; the push is the user's"
        return None
    verdict = (records or {}).get("run-plan")
    rec = verdict.get("record") if isinstance(verdict, dict) else None
    if not isinstance(rec, dict) or rec.get("record_id") != action.get("record_id") \
            or not stage_chain.is_int(rec.get("written_at")):
        return None  # launch_prompt refuses a push that this record did not authorize
    fresh = {"git-push": check_record(f"{chain['repo']}/{chain['plan']}", "git-push")}
    if fresh["git-push"].get("status") == "malformed" and not fresh["git-push"].get("record") \
            and not fresh["git-push"].get("path"):
        return "the git-push records could not be checked right before the launch"  # fail closed
    if stage_chain.push_recorded(fresh, rec, chain):
        return "a /git-push for this branch was recorded just before the launch; the push is the user's"
    return None


def execute(decision: stage_chain.Decision, adapter: stage_chain_sessions.Sessions, stamp: int,
            records: dict | None = None, deadline: float | None = None,
            step_gate: stage_chain_steps.StepGate | None = None) -> dict:
    """Perform the launch or resume of one decision whose intent is ALREADY on disk. Returns the chain to save.

    Order: re-read OFF and mode, list sessions (precondition), re-read OFF and mode again right before the call, call
    `claude`, save the printed 8-character id at once, resolve the full sessionId from the list, confirm. Outcomes:
      called off before `claude` ran (OFF, mode, sessions unlistable) -> chain put back, launches fresh later;
      LaunchRefused (certain nothing started) -> `needs-user`, record freed;
      any other exception (may have started) -> `needs-user`, intent kept, record stays used;
      launched but not yet listed -> intent stays `launched`; a later tick adopts it by its saved id."""
    chain = decision.chain
    assert chain is not None
    for action in decision.steps:
        chain = _execute_action(chain, action, adapter, stamp, records, deadline, step_gate)
        intent = chain.get("intent")
        if action["type"] == "void-split" and not (isinstance(intent, dict) and intent.get("phase") == "launching"):
            break  # the void was called off or refused (the chain is already put back or stopped): its launch does not run
    return chain


def _step_called_off(chain: dict, step_gate: stage_chain_steps.StepGate | None, stamp: int) -> dict | None:
    """The step check, read again right before a plan-creator `claude` call: the chain put back and handed to the user
    (with the notice for the cause) when the step is no longer startable; None when it still is."""
    answer = stage_chain_steps.check_chain(step_gate, chain)
    if stage_chain.step_startable(answer):
        return None
    stopped = stage_chain.stop_step(chain, answer, stamp)
    assert stopped.chain is not None
    enqueue_alerts([a for a in stopped.actions if a["type"] == "alert"], stopped.chain, stamp)
    store.append_events_quietly(stopped.events)
    return stopped.chain


def pace_refused_probe(stamp: int) -> None:
    """A probe the idle guard refused still uses its turn: the episode's probe clock moves (`probes` does not), so the
    next try is a full 30 or 60 minutes away and goes to another chain first. Runs under the state lock the tick holds."""
    rec, damaged = store.read_episode()
    if damaged or rec is None:
        return
    rec["last_probe_at"] = stamp
    store.write_episode(rec)


def _execute_action(chain: dict, action: dict, adapter: stage_chain_sessions.Sessions, stamp: int,
                    records: dict | None, deadline: float | None,
                    step_gate: stage_chain_steps.StepGate | None = None) -> dict:
    crash_point("intent-saved")
    why = store.launch_hold()
    if why:
        return _called_off(chain, why, stamp)
    if deadline is not None and deadline - time.monotonic() < launch_room():
        return _called_off(chain, "too little of this tick is left to start a session safely; the next tick tries again", stamp)
    try:
        listing = adapter.list()
    except stage_chain_sessions.LaunchRefused as exc:
        return stage_chain.fail_launch(chain, f"{type(exc).__name__}: {exc}", stamp)
    except Exception as exc:  # noqa: BLE001 - nothing was started yet
        return _called_off(chain, f"sessions could not be listed ({type(exc).__name__})", stamp)
    if action["type"] == "launch" and action["stage"] == "split-pr" \
            and action.get("observation") in ("pr-merged-split", "split-pending-idle", "user-resume"):
        # the sessions and the manifest are read again right before the call: the user may have carried on by hand, or
        # another session may have opened the next part, since the decision
        merge = action.get("observation") in ("pr-merged-split", "split-pending-idle")
        pushed = pushed_other_part(chain)
        if pushed:
            return stage_chain.stop_split(chain, pushed, stamp)
        if action.get("observation") == "split-pending-idle" \
                or (merge and isinstance((chain.get("intent") or {}).get("from_split_pending"), dict)):
            newer = newer_split_record(chain)
            if newer:
                return _called_off(chain, newer, stamp)
        gate = split_gate(chain, adapter, listing, stamp, action.get("caller"))
        if gate["kind"] == "stop":
            try:
                adapter.stop(gate["session_id"])
                listing = adapter.list()
            except Exception as exc:  # noqa: BLE001 - a session that may still run means no second one
                return _split_called_off(chain, f"the idle split session could not be stopped ({type(exc).__name__})", stamp)
            gate = split_gate(chain, adapter, listing, stamp, action.get("caller"))
        if gate["kind"] != "free":
            if merge:
                return _split_called_off(chain, f"{gate['why']}: the next part is not started beside it", stamp)
            if action.get("confirmed") is True and gate.get("busy") is not True:
                pass  # an explicit chain-resume --confirm over a session that is not working right now
            else:
                how = "" if gate.get("busy") is True else (
                    f"; if you are sure, run {stage_chain.resume_command(chain, confirm=True)} "
                    "(confirming starts the part although another session may be on the split)")
                return _called_off(chain, f"{gate['why']}, so no part was started{how}", stamp)
    if action["type"] == "void-split":
        # the split is not set aside for a push another session recorded after the stopped record: that push is the user's
        why = store.launch_hold()  # the switch is read again here: nothing is set aside once the chain is off
        late = late_user_push(chain, records, {**action, "repair": "push-again"}) if not why else None
        if why or late:
            return _called_off(chain, why or late, stamp)
    if action["type"] in ("launch", "void-split") and action.get("stop_sessions"):
        # a fresh-launch repair: the idle old sessions go first (each through the `_read_idle` guard), then the list is read again
        try:
            for sid in action["stop_sessions"]:
                stage_chain_sessions.stop_idle(adapter, sid, deadline)
            listing = adapter.list()
        except stage_chain_sessions.LaunchCalledOff as exc:
            return _called_off(chain, f"an old session is not ready to be stopped: {exc}", stamp)
        except stage_chain_sessions.LaunchRefused as exc:
            return stage_chain.fail_launch(chain, f"{type(exc).__name__}: {exc}", stamp)
        except Exception as exc:  # noqa: BLE001 - nothing was started; the next tick decides again
            return _called_off(chain, f"the old sessions could not be stopped ({type(exc).__name__})", stamp)
    if action["type"] == "void-split":
        return execute_void(chain, action, stamp)
    duplicate = live_duplicate(chain, action, listing, stamp) if action["type"] == "launch" else None
    if duplicate:
        return stage_chain.fail_launch(chain, duplicate, stamp)
    try:
        if action["type"] == "launch":
            prompt = launch_prompt(chain, action["stage"], records, action.get("record_id"), action)
            model = stage_chain_sessions.stage_model(action["stage"])
        else:
            prompt = stage_chain.resume_prompt(action.get("ask_again"), action.get("recheck"), action.get("repair"))
    except stage_chain_sessions.LaunchRefused as exc:
        return stage_chain.fail_launch(chain, f"{type(exc).__name__}: {exc}", stamp)
    why = store.launch_hold()  # the last read (OFF is lockless) before the call; a seconds-wide window after it remains (chain-off STOP=1)
    if why:
        return _called_off(chain, why, stamp)
    if action["type"] == "launch" and action["stage"] == stage_chain.FIRST_STAGE:
        stopped = _step_called_off(chain, step_gate, stamp)  # the user may have planned the step since the decision
        if stopped is not None:
            return stopped
    if action["type"] == "launch" and action["stage"] == "git-push":
        late = late_user_push(chain, records, action)  # the user may have typed /git-push since the decision was made
        if late:
            return _called_off(chain, late, stamp)
    if action["type"] == "launch" and action["stage"] == "pr-review-fixer":
        held = fixer_hold(chain, listing)
        if held:
            return _called_off(chain, f"{held}: no fixer is started beside it", stamp)
    crash_point("off-read")
    short = None
    try:
        if action["type"] == "launch":
            short = adapter.launch(action["name"], str(stage_result.stronghold_root()), prompt, model)
        elif action.get("usage") and not any(e.get("sessionId") == action["session_id"] for e in listing
                                             if isinstance(e, dict)):
            adapter.resume(action["session_id"], prompt)  # an ended conversation that is no longer listed: reopened as it is
        elif action.get("recheck") or action.get("repair") or action.get("usage"):
            # an idle session is stopped (its exit confirmed) and resumed; it re-reads everything itself. A usage release
            # is the same call: the listed session is stopped by this chain, never read as a user stop
            adapter.continue_session(action["session_id"], prompt, deadline)
        else:  # a resumed session keeps its own model
            adapter.resume(action["session_id"], prompt)
    except stage_chain_sessions.StoppedNotResumed as exc:  # stopped by this call, not resumed: asked for again on a later tick
        store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "launch-aborted", "why": str(exc)[:200],
                              "exit_wait": True}])
        return stage_chain.exit_wait_called_off(chain, f"the stopped session was not resumed: {exc}", stamp)
    except stage_chain_sessions.LaunchCalledOff as exc:  # a benign race: nothing was stopped, nothing failed
        if action.get("usage"):  # the idle guard said no: the release stays owed and is asked again, up to the chain's week
            why = f"the session is not ready to be resumed: {exc}"
            store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "launch-aborted", "why": why[:200],
                                  "usage_release": True}])
            if ((chain.get("intent") or {}).get("on_launch") or {}).get("probe"):
                pace_refused_probe(stamp)
            return stage_chain.usage_release_refused(chain, why, stamp)
        return _called_off(chain, f"the session is no longer ready for a re-check: {exc}", stamp)
    except stage_chain_sessions.LaunchRefused as exc:  # a definite refusal: nothing was started
        return stage_chain.fail_launch(chain, f"{type(exc).__name__}: {exc}", stamp)
    except stage_chain_sessions.ResumeCopied as exc:  # both resumes started a copy; every copy was stopped
        store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "resume-copied",
                              "copies": exc.short_ids}])
        return stage_chain.resume_copied(chain, stamp)
    except Exception as exc:  # noqa: BLE001 - it may have started: keep the intent so nothing relaunches blindly
        return stage_chain.unknown_launch(chain, f"{type(exc).__name__}: {exc}", stamp,
                                          getattr(exc, "short_id", None))
    crash_point("launched")
    if action["type"] == "resume":
        return stage_chain.confirm_launch(chain, None, stamp)
    if not isinstance(short, str) or not stage_chain_sessions.SHORT_ID.match(short):
        return stage_chain.unknown_launch(chain, f"the adapter returned an unusable id {short!r}", stamp)
    chain = json.loads(json.dumps(chain))
    chain["intent"]["phase"], chain["intent"]["short_id"] = "launched", short
    store.save_chain(chain)  # the printed id is on disk before anything else is asked of the session
    crash_point("id-saved")
    full = resolve_session(adapter, short, deadline)
    if full is None:
        chain["reason"] = f"launched {short}; waiting for it to be listed"
        return chain
    crash_point("listed")
    return stage_chain.confirm_launch(chain, short, stamp, session_id=full)



def execute_void(chain: dict, action: dict, stamp: int, reader: stage_chain_pr.PrReader | None = None) -> dict:
    """The chain's `void-split` action (the first half of a `push-again` repair): set the unbuilt split aside, then clear
    the chain's split keys. A part whose PR is open or unreadable, or a failed `gh` call, calls the launch off (the repair
    is held and retried; no alert); an unreadable manifest or a part with no PR number stops the chain for the user."""
    repo_dir, branch = action.get("repo_dir"), action.get("branch")
    if not (isinstance(repo_dir, str) and isinstance(branch, str) and SAFE_ARG.match(repo_dir) and SAFE_ARG.match(branch)):
        return stage_chain.fail_launch(chain, "the void-split action has no plain repo directory and branch", stamp)
    outcome = void.void_split(chain["repo"], chain["plan"], repo_dir, branch, reader or stage_chain_pr.RealPrReader())
    if outcome.kind == "held":
        return _called_off(chain, outcome.message, stamp)
    if outcome.kind == "refused":
        return stage_chain.fail_launch(chain, outcome.message, stamp)
    chain = copy.deepcopy(chain)
    for key in SPLIT_KEYS:
        chain.pop(key, None)
    if outcome.kind == "voided":
        store.append_events_quietly([void.split_voided_event(chain["chain_id"], f"{chain['repo']}/{chain['plan']}",
                                                             outcome, stamp)])
    return chain


def launch_and_save(decision: stage_chain.Decision, adapter: stage_chain_sessions.Sessions, stamp: int,
                    records: dict | None = None, deadline: float | None = None,
                    step_gate: stage_chain_steps.StepGate | None = None) -> dict:
    new = execute(decision, adapter, stamp, records, deadline, step_gate)
    store.save_chain(new)
    crash_point("confirmed")
    store.append_events([{"ts": stamp, "chain": new["chain_id"], "event": "launch-result", "state": new["state"],
                          "intent": (new["intent"] or {}).get("phase"), "sessions": len(new["sessions"])}])
    return new


def busy_in_own_session(chain: dict, listing: list[dict] | None) -> str | None:
    """Short id of the session of the chain's current stage when it is working right now, unless it is the caller."""
    last = next((s for s in reversed(chain["sessions"]) if s.get("stage") == chain["link"] and s.get("session_id")), None)
    if last is None or last["session_id"] == os.environ.get(SESSION_ENV, "").strip():
        return None
    entry = next((e for e in listing or [] if e.get("sessionId") == last["session_id"]), None)
    busy = entry is not None and is_live(entry) and entry.get("status") == "busy" and world.pid_alive(entry.get("pid"))
    return last["session_id"][:8] if busy else None


def sub_plan_state(path: Path, parsed: plan_parse.Step) -> tuple[str | None, bool, bool]:
    """(sub-plan file stem, started, reviewed) of a master step. A sub-plan that is completed or cannot be read counts
    as started: the master run then never starts a second chain for it."""
    link = parsed.sub_plan_link
    if not link or link.strip().lower() == "none":
        return None, False, False
    resolved = plan_parse.resolve_link(path, link)
    if resolved.path is None:
        return None, False, False
    stem, bucket = resolved.path.stem, resolved.path.parent.parent.parent.name
    arg = f"{bucket}/{stem}"
    found = open_plan(arg)
    started = True if isinstance(found, str) else plan_started(found[1])
    return stem, started, needed_record(arg, "run-plan") is None


def run_step_started(run: dict) -> bool | None:
    """Has the run's current step been started (a rank above 0, or a started sub-plan)? A run with no step is the
    master's own review: not started. None when the step cannot be read: a resume then releases no chain."""
    label = run["step"]
    if label is None:
        return False
    try:
        path = stage_result.find_plan(run["repo"], run["plan"])
        found = stage_chain_steps.RealStepGate.resolver().lookup(run["repo"], run["plan"], label)
        if path is None or found is None:
            return None
        _doc, parsed, rank = found
        return True if rank != 0 else sub_plan_state(path, parsed)[1]
    except Exception as exc:  # noqa: BLE001 - an unreadable master reads as "unknown", never as "not started"
        print(f"stage-chain: could not read step {label} of {run['repo']}/{run['plan']}: {type(exc).__name__}: "
              f"{stage_result.mask(str(exc))[:200]}", file=sys.stderr)
        return None


def resume_master(run: dict, chains: list[dict]) -> int:
    """`resume` on a master run, under the caller's lock (the user only is checked by the caller). Only a run in
    `needs-user` is resumed; the rules of what it releases are `masters.resume_run`."""
    if run["state"] != "needs-user":
        return fail(NOTHING, f"master run {run['master_id']} is {run['state']}: nothing to resume")
    stamp = store.now()
    started = run_step_started(run)
    new = masters.resume_run(run, stamp, started, {chain["chain_id"]: chain["state"] for chain in chains})
    masters.save_run(new)
    store.append_events([{"ts": stamp, "event": "master-resume", "master_id": run["master_id"], "step": run["step"],
                          "step_started": started, "released": sorted(set(new["released"]) - set(run["released"]))}])
    allowed = set(new["released"]) != set(run["released"])
    say(f"master run {run['master_id']} resumed ({new['state']}): "
        + ("one more chain may be created for the current step" if allowed else
           "no extra chain: start the step's chain yourself if it needs one, the run adopts it by name"
           if started else "the cause is checked again on the next masters pass"))
    return OK


def resume_usage(chain: dict, chains: list[dict], stamp: int, listing: list[dict] | None,
                 adapter: stage_chain_sessions.Sessions | None = None) -> int:
    """`chain-resume` on a held chain or a usage stop (called under the state lock). It ends the whole episode's hold and
    gives the episode's chains new release slots 90 s apart from now, in their old order; the tick stops a still listed
    session, confirms its exit and resumes the same conversation. Refused, with nothing changed, while chaining is off,
    in observe mode or on a corrupt config, and for a usage-stopped session that is open or working."""
    why = store.launch_hold()
    if why:
        return fail(NOTHING, f"held: {why}; the hold and the chain are unchanged")
    if store.load_config().get("valid") is not True:
        return fail(NOTHING, "held: config is corrupt; the hold and the chain are unchanged")
    if chain["state"] != "usage-limited":
        sid = chain["usage_cause"]["session_id"]
        entry = next((e for e in listing or [] if isinstance(e, dict) and e.get("sessionId") == sid), None)
        if listing is None:
            return fail(NOTHING, "the sessions could not be listed; nothing resumed")
        if entry is not None and world.pid_alive(entry.get("pid")) \
                and (entry.get("kind") != "background" or not stage_chain_sessions.idle_entry(entry)):
            return fail(NOTHING, f"the {chain['usage_cause']['stage']} session is open, waiting or working; nothing resumed. "
                                 "Let it finish, or stop it first")
        if entry is None and adapter is not None and conversation_observation(sid, adapter).get("found") is not True:
            stage = chain["usage_cause"]["stage"]  # a gone session whose conversation cannot be found: never a fresh launch
            return fail(NOTHING, f"the {stage} conversation cannot be found, so it cannot be reopened; nothing resumed. "
                                 f"Start the stage yourself: {stage_chain.stage_command(chain, stage)}")
    rec, _damaged = store.read_episode()
    mates = {c["chain_id"] for c in chains if c.get("state") == "usage-limited"} if rec is None else \
        {c["chain_id"] for c in chains if c.get("state") == "usage-limited" and c["chain_id"] in rec["chains"]}
    mates.add(chain["chain_id"])
    ordered = sorted((c for c in chains if c["chain_id"] in mates),
                     key=lambda c: (c["chain_id"] != chain["chain_id"], c.get("usage_release_at") or 0, c["chain_id"]))
    saved = []
    for index, member in enumerate(ordered):
        slot = stamp + index * stage_chain.USAGE_SPREAD
        decision = stage_chain.user_usage_release(member, stamp, slot)
        if decision.chain is None:
            return fail(NOTHING, f"chain {member['chain_id']} could not be released; chains released before it stay released and the episode record is kept")
        store.save_chain(decision.chain)
        store.append_events(decision.events)
        saved.append(decision.chain)
    store.clear_episode()  # the hold is over; a limit still in force starts a new one when it is read again
    say(f"the usage hold is ended: {len(saved)} chain(s) are resumed from now, {stage_chain.USAGE_SPREAD} s apart")
    return OK


def resume_held(chain: dict, chains: list[dict]) -> int | None:
    """`chain-resume` on a chain the usage hold only holds (it never hit the limit), when no chain of the hold is still
    limited (the only limited chain was cancelled or parked, so nothing is left to release): the hold ends. None when
    there is no hold, the chain is over, or a limited chain is left (the usual refusal stands). Refused like `resume_usage`
    while chaining is off, in observe mode or on a corrupt config."""
    rec, damaged = store.read_episode()
    if (rec is None and not damaged) or chain["state"] in stage_chain.TERMINAL \
            or "a usage limit is in force" not in str(chain.get("last_hold") or "") \
            or any(c.get("state") == "usage-limited" for c in chains):
        return None
    why = store.launch_hold()
    if why:
        return fail(NOTHING, f"held: {why}; the hold and the chain are unchanged")
    if store.load_config().get("valid") is not True:
        return fail(NOTHING, "held: config is corrupt; the hold and the chain are unchanged")
    store.clear_episode()
    say(f"the usage hold is ended: {chain['chain_id']} was only held by it, and no limited chain is left")
    return OK


def cmd_resume(args: argparse.Namespace, adapter: stage_chain_sessions.Sessions | None = None,
               step_gate: stage_chain_steps.StepGate | None = None) -> int:
    adapter = adapter or stage_chain_sessions.RealSessions()
    try:
        with store.locked():
            require_user(adapter)  # inside the lock: a launcher holds it until the new session's id is saved
            chains = load_all()
            run = find_run(args.ref, load_runs_lenient())
            if run is not None:
                return resume_master(run, chains)
            chain = pick_chain(args.ref, chains)
            refuse_review_only(chain)
            if unconfirmed_launch(chain):
                return fail(NOTHING, intent_advice(chain))
            stamp = store.now()
            listing = safe_list(adapter)
            if stage_chain.usage_resumable(chain):  # before the PR-watching and other re-entries: the same conversation, never fresh
                return resume_usage(chain, chains, stamp, listing, adapter)
            ended = resume_held(chain, chains)
            if ended is not None:
                return ended
            obs = build_observations(chain, chains, stamp, listing=listing, step_gate=step_gate, resuming=True)
            waiting = None
            if chain["state"] == "parked":
                obs["conversation"] = conversation_observation(chain.get("parked_session"), adapter)
                obs["confirmed"] = bool(getattr(args, "confirm", False))
            else:
                waiting = stage_chain.waiting_session(chain)  # its stage's own question; the session may be retired
                if waiting is not None:
                    obs["session_gone"] = stage_chain_sessions.waiting_session_gone(chain, listing)
                    if obs["session_gone"] is True:
                        obs["conversation"] = conversation_observation(waiting[1], adapter)
            subject = stage_chain.resume_subject(chain)
            if subject is not None:  # the same facts `next:` reads, from the same builder the tick uses (read-only here)
                obs["session_facts"] = resume_facts(chain, subject, listing, adapter, stamp)
            decision = stage_chain.user_resume(chain, obs, stamp, store.load_config())
            if waiting is not None and obs.get("conversation", {}).get("found") is not True \
                    and obs.get("session_gone") is True and any(a.get("type") == "launch" for a in decision.launches):
                print(f"stage-chain: the {waiting[0]} conversation cannot be reopened (it is gone or could not be "
                      f"checked); starting {waiting[0]} fresh instead. To ask yourself: "
                      f"{stage_chain.stage_command(chain, waiting[0])}", file=sys.stderr)
            if decision.chain is None or decision.held:
                return fail(NOTHING, decision.message or decision.held or "nothing to resume")
            working = busy_in_own_session(chain, listing) if decision.launches else None
            if working:  # a second session of the same stage would work on the same branch beside it
                return fail(NOTHING, f"the {chain['link']} session {working} is still working; nothing resumed. "
                                     "Let it finish, or stop it first")
            if getattr(args, "confirm", False):  # the user has seen the other pushed part(s): the chain goes on beside them
                decision.chain["split_ack"] = sorted({str(r.get("pr#") or "?") for r in pushed_rows(decision.chain)}
                                                     | set(decision.chain.get("split_ack") or []))
            store.save_chain(decision.chain)  # the intent is on disk before anything is launched
            store.append_events(decision.events + [{"ts": stamp, "chain": chain["chain_id"], "event": "user-resume",
                                                    "from": chain["state"], "to": decision.chain["state"],
                                                    "actions": [a["type"] for a in decision.actions]}])
            new = decision.chain
            if decision.launches:
                for action in decision.launches:  # only the split gate reads these
                    action["confirmed"] = bool(getattr(args, "confirm", False))
                    action["caller"] = os.environ.get(SESSION_ENV, "").strip() or None
                new = launch_and_save(decision, adapter, stamp, obs["records"], time.monotonic() + TICK_BUDGET, step_gate)
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    if decision.launches and new["state"] == "needs-user":
        return fail(REFUSED, new["reason"])
    if not decision.launches and new["state"] in ("needs-user", "blocked"):
        return fail(NOTHING, f"nothing resumed: {new['reason']}")
    say(decision.message or f"chain {new['chain_id']} is now {new['state']}: {new['reason']}")
    return OK


# ----------------------------------------------------------------------------- tick

UNLISTED_GRACE = 120  # a launched session that is still unlisted this long after the launch is lost, not slow


def _unknown(chain: dict, why: str, stamp: int, events: list[dict]) -> dict:
    events.append({"ts": stamp, "chain": chain["chain_id"], "event": "launch-unknown", "why": why})
    if chain["state"] == "needs-user":  # already with the user: keep the intent, do not repeat the failure
        return chain
    return stage_chain.unknown_launch(chain, why, stamp)


def reconcile_intent(chain: dict, listing: list[dict] | None, stamp: int, events: list[dict]) -> dict:
    """Settle a launch intent left by an earlier process. Called under the lock, so a `launching` intent seen here
    belongs to a process that died. Never launches and never touches a session it cannot match on its saved id.
      launching            -> needs-user, intent kept (a session may or may not exist; nothing relaunches)
      launched, id listed  -> adopted (sessions entry, intent cleared), whatever the chain's state
      launched, unlisted   -> waits a short grace, then needs-user with the intent kept
      launched, listing unreadable -> unchanged (try again next tick)"""
    intent = chain.get("intent")
    if not isinstance(intent, dict) or intent.get("phase") not in ("launching", "launched"):
        return chain
    if intent.get("phase") == "launching":
        return _unknown(chain, "a launch was decided but the process ended before it finished", stamp, events)
    short = intent.get("short_id")
    if not isinstance(short, str) or not stage_chain_sessions.SHORT_ID.match(short):
        return _unknown(chain, "a launched session has no usable saved id", stamp, events)
    if listing is None:
        return chain
    found = [e["sessionId"] for e in listing if isinstance(e.get("sessionId"), str) and e["sessionId"].startswith(short)]
    if len(found) == 1:
        events.append({"ts": stamp, "chain": chain["chain_id"], "event": "launch-adopted", "short_id": short})
        return stage_chain.confirm_launch(chain, short, stamp, session_id=found[0])
    decided = intent.get("decided_at")
    if not found and stage_chain.is_int(decided) and 0 <= stamp - decided < UNLISTED_GRACE:
        return chain
    return _unknown(chain, "the launched session id is " + ("ambiguous" if found else "not listed"), stamp, events)


def session_observation(chain: dict, listing: list[dict] | None, stamp: int, boot: str | None) -> tuple[dict | None, dict]:
    """(observation, new watch) for the session of the chain's current link. Nothing observed when the list or the
    saved session id is missing."""
    last = next((s for s in reversed(chain["sessions"]) if s.get("stage") == chain["link"] and s.get("session_id")), None)
    if last is None or listing is None:
        return None, chain.get("watch") or {}
    entry = next((e for e in listing if e.get("sessionId") == last["session_id"]), None)
    return world.classify_session(last["session_id"], entry, chain.get("watch"), stamp, boot,
                                  epoch=len(chain["sessions"]))


HOSTQ_JOBS_MAX = 200


def hostq_dir() -> Path | None:
    """The hostq state folder; under the test seams only STAGE_CHAIN_HOSTQ_DIR counts (None without it)."""
    seam = stage_result.seam_env("STAGE_CHAIN_HOSTQ_DIR")
    if seam:
        return Path(seam)
    if stage_result.test_mode():
        return None
    base = os.environ.get("HOSTQ_DIR")
    if base:
        return Path(base)
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "hostq"


def hostq_outputs(chain: dict) -> list[Path]:
    """Output logs of the hostq jobs that run in this chain's repo: a long test run writes there while the session
    itself is silent. A job belongs to the repo when its `cwd` is the repo folder or below it; the stronghold's own
    folder holds every other repo, so for it only the exact folder counts."""
    root, found = hostq_dir(), stage_result.find_repo_dir(chain["repo"])
    if root is None or found is None:
        return []
    repo = str(found[1])
    worktree = stronghold_worktree(chain, found[1])
    try:
        jobs = sorted((entry for entry in (root / "jobs").iterdir() if entry.is_dir()),
                      key=lambda entry: entry.stat().st_mtime, reverse=True)[:HOSTQ_JOBS_MAX]
    except OSError:
        return []
    out: list[Path] = []
    for job in jobs:
        try:
            cwd = (job / "cwd").read_text().strip()
        except OSError:
            continue
        inside = cwd == repo or (chain["repo"] != "stronghold" and cwd.startswith(repo.rstrip("/") + "/"))
        if worktree is not None and (cwd == worktree or cwd.startswith(worktree + "/")):
            inside = True  # a stronghold branch plan's gate and tests run in its worktree, not in ~/code
        if inside and (job / "out").is_file():
            out.append(job / "out")
    return out


def stronghold_worktree(chain: dict, root: Path) -> str | None:
    """The absolute worktree folder of a stronghold plan that has a `branch:` (from its `worktree:` frontmatter, which
    names `stronghold/.claude/worktrees/<slug>`), None for another repo, a branchless plan or an unreadable plan."""
    if chain["repo"] != "stronghold" or not chain.get("plan"):
        return None
    found = open_plan(f"{chain['repo']}/{chain['plan']}", completed_ok=True)
    if isinstance(found, str):
        return None
    front = found[1].frontmatter
    value = str(front.get("worktree") or "").strip()
    if not (front.get("branch") or "").strip() or not value:
        return None
    prefix = stronghold_landed.LANDING_PREFIX  # the same `stronghold/` as a plan's branch prefix and `worktree:` value
    relative = value[len(prefix):] if value.startswith(prefix) else value
    if not relative.startswith(".claude/worktrees/") or ".." in relative.split("/"):
        return None
    return str(root / relative).rstrip("/")


def attach_session_facts(session: dict | None, chain: dict, adapter: stage_chain_sessions.Sessions) -> None:
    """Add what the machine needs and the classifier cannot see: for a live session the time of its last sign of life
    (`progress_at`: transcript, subagent files and hostq output), for a lost one what its conversation file says
    (`transcript`: found, and only the type and error of the last entry). A failed look leaves progress unknown (never
    parks) and the transcript unreadable (never resumes)."""
    if not isinstance(session, dict):
        return
    sid = next((s["session_id"] for s in reversed(chain["sessions"])
                if s.get("stage") == chain["link"] and s.get("session_id")), None)
    if sid is None:
        return
    kind = session.get("kind")
    try:
        reading = (*stage_chain.WATCHING, "usage-limited")  # a held chain reads them too: did the session go on by itself?
        if kind in ("busy", "waiting", "unknown") and chain["state"] in reading:
            value = adapter.progress_at(sid, hostq_outputs(chain))
            session["progress_at"] = int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        if kind in stage_chain.LOST_KINDS or chain["state"] in reading:
            session["transcript"] = adapter.transcript_info(sid)  # a limit-stopped session can be listed busy or finished
    except Exception:  # noqa: BLE001 - an unreadable file must read as "unknown", never as "idle" or "fine"
        if kind in stage_chain.LOST_KINDS:
            session["transcript"] = {"found": None, "last": None}  # unreadable: never resumes
        elif "progress_at" not in session:
            session["progress_at"] = None  # unreadable: no limit known, progress unknown
    if kind == "unknown":
        attach_idle_facts(session, chain, adapter, sid)


def read_background_and_login(adapter: stage_chain_sessions.Sessions, sid: str) -> dict:
    """{"background": <adapter.background_work answer>, "login_expired": bool} for one session. Every failed look reads
    as unknown (`found` None, login not expired): callers then behave as they did before these facts existed. The one
    builder of these two facts (the chain's observation and any later reader share it)."""
    try:
        background = adapter.background_work(sid)
        if not isinstance(background, dict) or background.get("found") is not True:
            background = stage_chain_background.unknown()
    except Exception:  # noqa: BLE001 - an unreadable file must read as "unknown", never as "no background work"
        background = stage_chain_background.unknown()
    try:
        expired = world.login_expired(adapter.transcript_info(sid).get("last"))
    except Exception:  # noqa: BLE001 - same rule: unknown is "not expired", today's behaviour
        expired = False
    return {"background": background, "login_expired": expired}


def session_facts(chain: dict, listing: list[dict] | None, adapter: stage_chain_sessions.Sessions, stamp: int,
                  session_id: str, observed: object = _UNSET) -> dict:
    """What a re-check needs to know about one session, from the listing plus the background, login and conversation
    reads: `{listed, kind, entry_kind, status, why, background {found, live, kinds, oldest_at}, login_expired,
    session_gone, conversation {found}}`. The one builder: the tick (which passes the classification it already made as
    `observed`, so `odd_since` and `lost_since` advance once) and `chain-resume` (which classifies read-only with the
    chain's saved watch and discards the new one) cannot disagree. `listed` None (the listing could not be read) and
    `kind` None (a vanished session still inside its grace) both mean: no conclusion."""
    facts: dict = {"listed": None, "kind": None, "entry_kind": None, "status": None, "why": None,
                   "background": stage_chain_background.unknown(), "login_expired": False, "session_gone": None,
                   "conversation": {"found": None}}
    if listing is None:
        return facts
    facts["listed"] = True
    entry = next((e for e in listing if e.get("sessionId") == session_id), None)
    if entry is not None:
        facts["entry_kind"], facts["status"] = entry.get("kind"), entry.get("status")
    if observed is _UNSET:
        observed, _watch = world.classify_session(session_id, entry, chain.get("watch"), stamp, world.boot_id(),
                                                  epoch=len(chain["sessions"]))
    if isinstance(observed, dict):
        facts["kind"] = observed.get("kind")
        facts["why"] = observed.get("why")
    facts["session_gone"] = stage_chain_sessions.session_ended(listing, session_id)
    read = read_background_and_login(adapter, session_id)
    facts["background"], facts["login_expired"] = read["background"], read["login_expired"]
    if facts["kind"] in (*stage_chain.LOST_KINDS, "finished"):
        facts["conversation"] = conversation_observation(session_id, adapter)
    return facts


def attach_retry_facts(obs: dict, chain: dict, listing: list[dict] | None, adapter: stage_chain_sessions.Sessions,
                       stamp: int) -> None:
    """`obs["session_facts"]` for a chain that waits to re-check a block (`waiting-retry`, at and after `retry.next_at`)
    or whose queued re-check waits for room (`waiting-capacity`, every tick)."""
    retry, intent = chain.get("retry"), chain.get("intent")
    if chain.get("state") == "waiting-retry" and isinstance(retry, dict) and stage_chain.is_int(retry.get("next_at")) \
            and stamp >= retry["next_at"] and isinstance(retry.get("session_id"), str):
        sid = retry["session_id"]
    elif chain.get("state") == "waiting-capacity" and isinstance(intent, dict) and intent.get("phase") == "queued" \
            and isinstance(intent.get("resume"), dict) and intent["resume"].get("recheck") \
            and isinstance(intent["resume"].get("session_id"), str):
        sid = intent["resume"]["session_id"]
    else:
        return
    same = sid == stage_chain.stage_session(chain, chain["link"]) and "session" in obs  # the tick's own classification of the link's session
    obs["session_facts"] = session_facts(chain, listing, adapter, stamp, sid, obs["session"] if same else _UNSET)


def _under(path: Path, folder: Path) -> bool:
    """Does `path` resolve (symlinks followed) to a place inside `folder`?"""
    try:
        return path.resolve().is_relative_to(folder.resolve())
    except (OSError, RuntimeError):
        return False


def repair_launch_sources(chain: dict) -> dict:
    """What names the folder and branch the chain accepted to launch the split with, for a `push-again` repair: the
    handoff file the git-push record named (`split_handoff`, or the one beside the manifest), the manifest's own lines, the
    plan's frontmatter `branch:` and the folder of this chain's own `split-pr` record. Each read fails to None; the machine
    decides whether the sources agree."""
    sources: dict = {}
    try:
        plan_path = stage_result.find_plan(chain["repo"], chain["plan"])
    except Exception:  # noqa: BLE001 - an unreadable plan folder names nothing
        plan_path = None
    handoff = chain.get("split_handoff")
    if isinstance(handoff, str) and handoff:
        if plan_path is not None and _under(Path(handoff), plan_path.parent / "split"):  # never a path outside the plan's split folder
            part = read_launch_lines(Path(handoff))
            if part is not None:
                sources["handoff_file"] = part
    elif plan_path is not None:
        part = read_launch_lines(plan_path.parent / "split" / "split-handoff.md")
        if part is not None:
            sources["handoff_file"] = part
    if plan_path is not None:
        part = read_launch_lines(plan_path.parent / "split" / "split-manifest.md")
        if part is not None:
            sources["manifest"] = part
        sources["plan_branch"] = stage_result.plan_branch(plan_path)
    launched = chain.get("launched")
    split = launched.get("split-pr") if isinstance(launched, dict) else None
    if isinstance(split, dict):
        sources["split_record_repo_dir"] = split.get("repo_dir")
    return sources


def repair_session_facts(chain: dict, listing: list[dict] | None, adapter: stage_chain_sessions.Sessions) -> dict | None:
    """`{session_id: facts}` for every live session this chain owns for the stage a repair launches or stops (`git-push`,
    `split-pr`, the linked stage), for the machine's idle check before it stops them. None when the sessions cannot be
    listed (the machine then holds). Facts that cannot be read stay missing, and the machine reads that as not idle."""
    if listing is None:
        return None
    stages = {"git-push", "split-pr", chain.get("link")}
    owned = {s["session_id"] for s in chain.get("sessions") or []
             if isinstance(s, dict) and s.get("stage") in stages and isinstance(s.get("session_id"), str)}
    out: dict = {}
    for entry in listing:
        sid = entry.get("sessionId") if isinstance(entry, dict) else None
        if sid not in owned or not world.pid_alive(entry.get("pid")):
            continue
        facts = {"kind": entry.get("kind"), "status": entry.get("status"), "state": entry.get("state"),
                 "waitingFor": entry.get("waitingFor") or None}
        background = read_background_and_login(adapter, sid)["background"]
        if background.get("found") is True:
            facts["background"] = {"live": background["live"]}
        try:
            facts["progress_at"] = whole_seconds(adapter.progress_at(sid, hostq_outputs(chain)))
        except Exception:  # noqa: BLE001 - unknown progress is never quiet
            facts["progress_at"] = None
        out[sid] = facts
    return out


def attach_repair_facts(obs: dict, chain: dict, listing: list[dict] | None, adapter: stage_chain_sessions.Sessions) -> None:
    """The reads a repair of a split needs (only for a chain in a split, or holding or pending one): the split rows (a
    `pushed` row with its PR number and branch, or why the manifest cannot be read), the launch sources, and the live
    sessions to stop before a fresh launch. Decides nothing here."""
    link = chain.get("link")
    repairable = {stage for repair in ("rerun-stage", "push-again") for stage in stage_result.REPAIR_STAGES[repair]}  # a fresh-launch repair
    if not (link in repairable or "held_repair" in chain or "pending_repair" in chain or chain.get("split")):
        return
    rows = manifest_rows(chain)
    info: dict = {"rows": None, "error": None}
    if rows is not None:
        info["rows"] = [{"pr": stage_result.pr_number(r.get("pr#")), "status": r.get("status"), "branch": r.get("branch")}
                        for r in rows if isinstance(r, dict)]
    elif chain.get("split") or link == "split-pr":
        info["error"] = "no readable manifest"
    obs["split_info"] = info
    obs["launch_sources"] = repair_launch_sources(chain)
    obs["repair_sessions"] = repair_session_facts(chain, listing, adapter)


def whole_seconds(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def attach_idle_facts(session: dict, chain: dict, adapter: stage_chain_sessions.Sessions, sid: str) -> None:
    """For a live session that is not busy, in any chain state: its background work (only when it could be read), whether
    its login expired, and the time of its last sign of life. Decides nothing here; the state machine reads them."""
    facts = read_background_and_login(adapter, sid)
    session["login_expired"] = facts["login_expired"]
    background = facts["background"]
    if background.get("found") is True:
        session["background"] = {"live": background["live"], "kinds": list(background["kinds"]),
                                 "oldest_at": whole_seconds(background.get("oldest_at"))}
    if "progress_at" not in session:
        try:
            session["progress_at"] = whole_seconds(adapter.progress_at(sid, hostq_outputs(chain)))
        except Exception:  # noqa: BLE001 - unknown progress never parks and never clears a stop
            session["progress_at"] = None


def execute_park(chain: dict, action: dict, adapter: stage_chain_sessions.Sessions, stamp: int) -> dict:
    """Stop the session of a question nobody answered for 48 hours, after re-checking everything. Returns the chain to
    save. Checks, in order, each of which calls the park off (the chain stays `waiting-user`):
      1. the kill switch and the mode (a fresh read);
      2. a fresh session list: the session is still `blocked` and waiting, with the very pid and pid start time the
         watcher bound to it;
      3. no sign of life newer than the one the decision was made on (transcript, subagent files, hostq output);
      4. the kill switch and mode once more, right before the stop.
    Then `claude stop`. `claude stop` cannot be made conditional, so a window of seconds remains in which an answer can
    land; afterwards the session is looked at again, and if anything moved the chain is parked as `raced` (the notice
    says so) and a session that did not stop is left alone. A crash or an unclear stop keeps `park_intent`: the next
    tick finishes the park when it sees the session stopped, and drops the intent when it sees it running."""
    sid, chain_id = action["session_id"], chain["chain_id"]
    watch = chain.get("watch") or {}

    def called_off(why: str, restart: bool = False) -> dict:
        store.append_events([{"ts": stamp, "chain": chain_id, "event": "park-called-off", "why": why}])
        new = stage_chain.park_called_off(chain, why, stamp, restart)
        store.save_chain(new)
        return new

    def still_waiting(listing: list[dict]) -> str | None:
        entry = next((e for e in listing if e.get("sessionId") == sid), None)
        if entry is None or entry.get("state") != "blocked" or not (entry.get("status") == "waiting" or entry.get("waitingFor")):
            return "the session is no longer waiting for an answer"
        pid = entry.get("pid")
        if not world.pid_alive(pid) or watch.get("pid") is None or pid != watch.get("pid") \
                or world.pid_start(pid) != watch.get("pid_start"):
            return "the session's process is not the one that was watched"
        return None

    why = store.launch_hold()
    if why:
        return called_off(why)
    try:
        listing = adapter.list()
    except Exception as exc:  # noqa: BLE001 - nothing was stopped
        return called_off(f"sessions could not be listed ({type(exc).__name__})")
    why = still_waiting(listing)
    if why:
        return called_off(why, restart=True)
    try:
        progress = adapter.progress_at(sid, hostq_outputs(chain))
    except Exception as exc:  # noqa: BLE001
        return called_off(f"activity could not be checked ({type(exc).__name__})")
    if not isinstance(progress, (int, float)) or int(progress) > action["progress_at"]:
        return called_off("there was activity since the park was decided", restart=True)
    why = store.launch_hold()
    if why:
        return called_off(why)
    crash_point("park-checked")
    try:
        adapter.stop(sid)
    except stage_chain_sessions.LaunchRefused as exc:  # certain nothing was stopped
        return called_off(f"stop refused: {exc}"[:200])
    except Exception as exc:  # noqa: BLE001 - it may have stopped: the intent stays, the next tick settles it
        store.append_events_quietly([{"ts": stamp, "chain": chain_id, "event": "park-stop-unclear",
                                      "error": f"{type(exc).__name__}"}])
        return chain
    crash_point("park-stopped")
    raced = False
    try:
        after = adapter.progress_at(sid, hostq_outputs(chain))
        raced = not isinstance(after, (int, float)) or int(after) > action["progress_at"]
        entry = next((e for e in adapter.list() if e.get("sessionId") == sid), None)
        if entry is not None and entry.get("state") in ("working", "blocked") and world.pid_alive(entry.get("pid")):
            store.append_events_quietly([{"ts": stamp, "chain": chain_id, "event": "park-stop-not-effective"}])
            return chain  # still running: not parked; park_intent is dropped once the next tick sees it running
    except Exception:  # noqa: BLE001 - cannot tell: park it, flagged as raced
        raced = True
    decision = stage_chain.park_done(chain, stamp, raced, store.load_config())
    new = decision.chain
    assert new is not None
    enqueue_alerts([a for a in decision.actions if a["type"] == "alert"], new, stamp)
    store.save_chain(new)
    store.append_events(decision.events + [
        {"ts": stamp, "chain": chain_id, "event": "alert", **{k: v for k, v in a.items() if k != "type"}}
        for a in decision.actions if a["type"] == "alert"])
    return new


def conversation_observation(sid: object, adapter: stage_chain_sessions.Sessions) -> dict:
    """Whether the conversation of session `sid` (a parked chain's, or a retired stage's) still exists:
    {"found": True|False|None}."""
    if not isinstance(sid, str):
        return {"found": False}
    try:
        info = adapter.transcript_info(sid)
    except Exception:  # noqa: BLE001
        return {"found": None}
    return {"found": info.get("found") if isinstance(info, dict) else None}


def enqueue_alerts(actions: list[dict], chain: dict, stamp: int) -> None:
    """Put the machine's alerts in the outbox. A failure never stops the chain: the next tick's reconcile recreates the
    notice from the chain's state. Logged on change, then hourly."""
    if not actions:
        return
    try:
        alerts.enqueue_all(actions, chain, stamp)
    except Exception as exc:  # noqa: BLE001
        text = f"outbox not written: {type(exc).__name__}: {alerts.URL_RE.sub('link', stage_result.mask(' '.join(str(exc).split())))[:120]}"
        if store.should_log("outbox", text, stamp):
            print(f"stage-chain: {text}", file=sys.stderr)
            store.append_events_quietly([{"ts": stamp, "event": "outbox-error", "error": text}])


def plan_ci_steps(chain: dict) -> tuple[str, ...]:
    """The CI steps the chain's plan names as proof (`[ci: ...]` boxes). They only add a line to the ready notice, so a
    plan that cannot be read asks for none."""
    try:
        path = stage_result.find_plan(chain["repo"], chain["plan"])
        names = plan_parse.ci_steps(plan_parse.parse_plan(path)) if path else []
    except Exception as exc:  # noqa: BLE001
        store.append_events_quietly([{"ts": store.now(), "chain": chain.get("chain_id"), "event": "plan-ci-steps-unread",
                                      "error": type(exc).__name__}])
        return ()
    return tuple(name for name in names if len(name) <= CI_STEP_NAME_MAX)[:CI_STEPS_MAX]


def poll_main(chain: dict, timeout: float, reader: deploy.RunReader | None) -> dict:
    """The push runs of a merge commit (item 19): `{"event": "main-runs", "runs": [...], "error": ""}`. A failed read says
    so in `error` and carries no runs, so it is never read as "no run"."""
    reader = reader or deploy.RealRunReader()
    main = chain["main_run"]
    try:
        runs = reader.push_runs(main["repo_dir"] if isinstance(main.get("repo_dir"), str) else "", main["sha"], timeout)
        return {"event": "main-runs", "runs": runs, "error": ""}
    except Exception as exc:  # noqa: BLE001 - any failure of the reader is "GitHub could not be read", never a verdict
        text = stage_result.mask(" ".join(str(exc).split()))[:160]
        return {"event": "main-runs", "runs": None, "error": f"{type(exc).__name__}: {text}"}


def poll_pr(chain: dict, stamp: int, deadline: float, reader: stage_chain_pr.PrReader | None,
            runs_reader: deploy.RunReader | None = None) -> dict | None:
    """The PR observation for a chain waiting for a merge: one read-only `pr-state.sh --json` every five minutes, never
    longer than a minute and never into the time reserved for the alert round. None when no read is due or there is
    no time to start one (the next tick tries again; nothing is concluded from a read that was not made)."""
    main = stage_chain.main_poll_due(chain, stamp)
    if not main and not stage_chain.pr_poll_due(chain, stamp):
        return None
    left = deadline - time.monotonic() - tick_budget() * ALERT_RESERVE_SHARE
    timeout = stage_chain_pr.timeout_for(left)
    if timeout is None:
        return None
    if main:
        return poll_main(chain, timeout, runs_reader)
    reader = reader or stage_chain_pr.RealPrReader()
    repo_dir, number = chain.get("pr_repo_dir"), chain.get("pr")
    try:
        answer = reader.read(repo_dir, number, timeout, plan_ci_steps(chain))  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001 - a crash in the reader reads as "GitHub unavailable", never as a verdict
        answer = stage_chain_pr.failed(f"reader failed: {type(exc).__name__}")
    if not isinstance(answer, dict):
        answer = stage_chain_pr.failed("reader gave no answer")
    return {"event": "poll", "exit": answer.get("exit"), "data": answer.get("data"), "error": answer.get("error", "")}


def merged_answer(poll: object) -> bool:
    """Does this PR observation say the PR merged (a poll answer with exit 0, state MERGED and a merge time, or the
    older `merged-split` event)?"""
    if not isinstance(poll, dict):
        return False
    if poll.get("event") == "merged-split":
        return True
    data = poll.get("data")
    return poll.get("event") == "poll" and poll.get("exit") == 0 and isinstance(data, dict) \
        and data.get("state") == "MERGED" and bool(data.get("merged_at"))


def refresh_gone_reminder(chain: dict, listing: list[dict] | None, stamp: int) -> bool:
    """A chain stopped on its stage's question whose session was closed: its open needs-you notice (same episode) now names
    `chain-resume` instead of "its chat", in place, so nothing new is sent and the reminder count stays. Only for a chain
    that waits on a session (which already means no pending intent). A failure never stops the chain; logged like
    `enqueue_alerts`. True when the notice was rewritten."""
    if chain.get("link") not in stage_chain.GONE_LINE_STAGES or stage_chain.waiting_session(chain) is None \
            or stage_chain_sessions.waiting_session_gone(chain, listing) is not True:
        return False  # a plan-creator chain keeps its own text (as `next_action` does)
    try:
        return alerts.refresh_needs_you(chain, stage_chain.gone_notice(chain), stage_chain.resume_command(chain))
    except Exception as exc:  # noqa: BLE001
        text = f"outbox not refreshed: {type(exc).__name__}: {alerts.URL_RE.sub('link', stage_result.mask(' '.join(str(exc).split())))[:120]}"
        if store.should_log("outbox", text, stamp):
            print(f"stage-chain: {text}", file=sys.stderr)
            store.append_events_quietly([{"ts": stamp, "event": "outbox-error", "error": text}])
        return False


def stop_probe(chain: dict, action: dict, adapter: stage_chain_sessions.Sessions, deadline: float, stamp: int) -> dict:
    """A probe nobody answered: its session is stopped (the guarded stop, never a kill). A stop that fails or is called
    off marks the chain `usage_probe_stuck`, so the next probe goes to the next held chain; the chain stays held."""
    try:
        stage_chain_sessions.stop_idle(adapter, action["session_id"], deadline)
        why = None
    except stage_chain_sessions.LaunchRefused as exc:  # includes LaunchCalledOff
        why = f"{type(exc).__name__}: {exc}"[:200]
    store.append_events_quietly([{"ts": stamp, "chain": chain["chain_id"], "event": "usage-probe-stop",
                                  "ok": why is None, "why": why}])
    if why is not None:
        chain["usage_probe_stuck"] = True
        store.save_chain(chain)
    return chain


def tick_chain(chain: dict, chains: list[dict], adapter: stage_chain_sessions.Sessions, listing: list[dict] | None,
               capacity: object, boot: str | None, stamp: int, config: dict, deadline: float,
               poll: dict | None = None, step_gate: stage_chain_steps.StepGate | None = None,
               reruns: list[dict] | None = None) -> dict:
    """One chain's pass. Returns the chain as saved. `poll` is a PR answer read BEFORE the state lock was taken (see
    `_apply_polls`); this function never reads GitHub itself. The rerun actions it decides (saved as attempted first) are
    appended to `reruns`: the caller sends them once the state lock is released."""
    events: list[dict] = []
    original = chain
    chain = reconcile_intent(chain, listing, stamp, events)
    if chain is not original:
        store.save_chain(chain)
    refresh_gone_reminder(chain, listing, stamp)
    if chain["intent"] is not None and chain["intent"].get("phase") in ("launching", "launched"):
        store.save_chain(chain)
        store.append_events(events)
        return chain  # still unconfirmed: nothing else happens to this chain until it is settled
    obs = build_observations(chain, chains, stamp, listing=listing, capacity=capacity, step_gate=step_gate)
    obs["session"], watch = session_observation(chain, listing, stamp, boot)
    attach_session_facts(obs["session"], chain, adapter)
    attach_user_turn(obs, chain, adapter)
    attach_retry_facts(obs, chain, listing, adapter, stamp)
    attach_repair_facts(obs, chain, listing, adapter)
    intent = chain["intent"]
    if isinstance(intent, dict) and intent.get("phase") == "queued" and intent.get("kind") == "resume" \
            and isinstance(intent.get("resume"), dict) and intent["resume"].get("ask_again") is True:
        # a queued ask-again resume: is its session still ended right now (this tick's own listing)? a revived one is not
        obs["resume_ended"] = stage_chain_sessions.session_ended(listing, intent["resume"].get("session_id"))
    obs["pr"] = poll
    answer = poll.get("data") if isinstance(poll, dict) else None
    if chain.get("state") == "waiting-merge" and stage_chain.is_split(chain) and merged_answer(poll):
        obs["split_gate"] = split_gate(chain, adapter, listing, stamp)  # only when a part has just been seen merged
    elif chain.get("state") in stage_chain.WATCHING and stage_chain.is_split(chain) \
            and stage_chain.split_pending_of(chain) is not None:
        obs["split_gate"] = split_gate(chain, adapter, listing, stamp)  # the merge is already known: no PR read
    if chain.get("state") == "waiting-merge" and poll is not None and not (isinstance(answer, dict) and answer.get("ready") is True):
        held = fixer_hold(chain, listing)  # only a PR that is not ready can get a fixer: a ready one costs no git reads
        # (unknown counts as busy: fail closed)
        obs["fix_busy"], obs["fix_busy_why"] = held is not None, held
    decision = stage_chain.step(chain, obs, stamp, config)
    new = decision.chain
    if new is None:
        store.append_events(events + decision.events)
        return chain
    new["watch"] = watch
    enqueue_alerts([a for a in decision.actions if a["type"] == "alert"], new, stamp)  # before the save: a crash in
    # between repeats the same notice (same episode, one item); the other order could lose it
    store.save_chain(new)  # the intent (if any) is on disk before anything is launched
    store.append_events(events + decision.events + [
        {"ts": stamp, "chain": chain["chain_id"], "event": "alert", **{k: v for k, v in a.items() if k != "type"}}
        for a in decision.actions if a["type"] == "alert"])
    if reruns is not None:
        reruns.extend(a for a in decision.actions if a["type"] == "rerun")
    if decision.launches:
        new = launch_and_save(decision, adapter, stamp, obs["records"], deadline, step_gate)
    else:
        parks = [a for a in decision.actions if a["type"] == "park"]
        if parks:  # the intent is on disk; one stop per chain per tick
            new = execute_park(new, parks[0], adapter, stamp)
        for stop in (a for a in decision.actions if a["type"] == "stop-probe"):
            new = stop_probe(new, stop, adapter, deadline, stamp)
    return new


def isolate_failure(chain: dict, exc: Exception, stamp: int) -> dict:
    """One chain's pass raised: log it, park the chain as `needs-user` when the saved copy can be re-read and saved
    safely, and hand back the chain as it is on disk now (the in-memory one may be stale). Never raises. The error
    text is masked and short; no environment value is ever logged."""
    chain_id = chain.get("chain_id", "?")
    error = f"{type(exc).__name__}: {alerts.URL_RE.sub('link', stage_result.mask(' '.join(str(exc).split())))[:120]}"
    parked_ok, fresh = False, None
    try:
        fresh = store.load_chain(chain_id)
        parked = stage_chain.park_after_error(fresh, error, stamp)
        if parked is None:
            return fresh  # already with the user (or finished): leave it as it is, say nothing more every minute
        store.save_chain(parked)
        parked_ok, result = True, parked
    except Exception as exc2:  # noqa: BLE001 - the last line of defence of the tick: nothing may escape from here
        text2 = f"not parked: {type(exc2).__name__}: {alerts.URL_RE.sub('link', stage_result.mask(' '.join(str(exc2).split())))[:120]}"
        if quiet_ok(f"chain-park:{chain_id}", text2, stamp):
            print(f"stage-chain: chain {chain_id}: {text2}", file=sys.stderr)
        result = fresh if fresh is not None else chain
    alert = {"kind": "needs-you", "plan": f"{chain.get('repo')}/{chain.get('plan')}", "stage": chain.get("link"),
             "text": "a chain hit an internal error and is waiting for you"}
    if parked_ok:  # first time only: a parked chain returns early above
        enqueue_alerts([{"type": "alert", **alert}], result, stamp)
    # A chain that fails the same way every minute is logged once, then at most hourly.
    if parked_ok or quiet_ok(f"chain-error:{chain_id}", error, stamp):
        print(f"stage-chain: chain {chain_id}: error during the tick: {error}", file=sys.stderr)
        events = [{"ts": stamp, "chain": chain_id, "event": "tick-chain-error", "error": error, "parked": parked_ok}]
        if parked_ok:
            events.append({"ts": stamp, "chain": chain_id, "event": "alert", **alert})
        store.append_events_quietly(events)
    return result


def quiet_ok(key: str, text: str, stamp: int) -> bool:
    """`store.should_log` that cannot raise: True (log it) when the throttle itself fails."""
    try:
        return store.should_log(key, text, stamp)
    except Exception:  # noqa: BLE001
        return True


def read_runs_for_alerts() -> tuple[list[dict] | None, bool]:
    """(master runs, any file unreadable) for the alert round. `None` runs: the store could not be listed, so the notices
    of master runs are neither rebuilt nor dropped this round. Never raises."""
    try:
        runs, bad = masters.load_runs()
    except (store.StoreError, OSError):
        return None, True
    return runs, bool(bad)


def check_masters_heartbeat(stamp: int) -> None:
    """The masters pass writes `masters-heartbeat` at the end of every pass. With an unfinished master run and no pass
    for 15 minutes the user is told once per heartbeat value (its own marker, not a run state). Never raises."""
    try:
        runs, _bad = masters.load_runs()
        beat = store.read_heartbeat(masters.HEARTBEAT_FILE)
        if not masters.heartbeat_stale(runs, beat, stamp):
            return
        marker = store.state_dir() / "masters-stale-seen"
        episode = f"masters-stale@{beat or 0}"
        with contextlib.suppress(OSError):
            if marker.read_text().strip() == episode:
                return
        store.write_atomic(marker, f"{episode}\n")
        store.append_events_quietly([{"ts": stamp, "event": "masters-heartbeat-stale", "last": beat}])
        alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": "masters",
                        "text": "a master run is waiting but the masters pass has not run for over 15 minutes "
                                "(is its cron line installed? make host-guard)", "command": "make chain-ls",
                        "episode": episode, "slot": "masters"}, None, stamp)
    except Exception as exc:  # noqa: BLE001 - a report must never stop the tick
        text = f"masters heartbeat check failed: {type(exc).__name__}"
        if quiet_ok("masters-heartbeat", text, stamp):
            store.append_events_quietly([{"ts": stamp, "event": "masters-heartbeat-error", "error": text}])


def run_alerts(chains: list[dict] | None, stamp: int, sender: alerts.Sender) -> None:
    """The alert round of a tick: reconcile, resolve, and send at most one message. Never raises and never changes a
    chain. `chains` None means the chain files could not be read strictly: use the readable ones and raise the one
    notice that a file is unreadable. A failed send is logged on change, then hourly, and retried by the next tick."""
    try:
        bad: list[tuple[str, str]] = []
        if chains is None:
            chains, bad = store.load_chains()
        if bad:
            alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": alerts.GLOBAL_STAGE,
                            "text": "a chain state file is unreadable, so nothing launches", "command": "make chain-ls",
                            "episode": "unreadable-state"}, None, stamp)
        runs, runs_bad = read_runs_for_alerts()
        if runs_bad:
            alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": alerts.GLOBAL_STAGE,
                            "text": "a master run file is unreadable, so its notices cannot be checked", "command": "make chain-ls",
                            "episode": "unreadable-masters", "slot": "masterfile"}, None, stamp)
        events, error = alerts.flush(stamp, chains, bool(bad), sender, runs, runs_bad)
        store.append_events_quietly(events)
        if error and quiet_ok("alert-send", error, stamp):
            print(f"stage-chain: {error}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - an alert problem must not stop the heartbeat or the other chains
        text = f"alert round failed: {type(exc).__name__}: {alerts.URL_RE.sub('link', stage_result.mask(' '.join(str(exc).split())))[:120]}"
        if quiet_ok("alert-round", text, stamp):
            print(f"stage-chain: {text}", file=sys.stderr)
            store.append_events_quietly([{"ts": stamp, "event": "alert-round-error", "error": text}])


def check_breaker(chains: list[dict], stamp: int) -> None:
    """The circuit breaker: BREAKER_FAILURES failed launches (any chains) within an hour switch everything off, as
    `chain-off` does, and tell the user at once. Only failures newer than the last trip count, so clearing OFF with
    `chain-on` is not undone by the same failures. It never raises: a failing check must not stop the tick."""
    try:
        marker = store.state_dir() / "breaker-seen"
        try:
            after = int(marker.read_text().strip())
        except (OSError, ValueError):
            after = 0
        failures = stage_chain.breaker_failures(chains, stamp, after)
        if len(failures) < stage_chain.BREAKER_FAILURES:
            return
        newly = store.read_off() is False
        if newly:
            store.create_off("circuit breaker")
        store.write_atomic(marker, f"{failures[-1]}\n")
        store.append_events_quietly([{"ts": stamp, "event": "circuit-breaker", "failures": len(failures), "off_created": newly}])
        if newly:
            alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": "circuit-breaker", "urgent": True,
                            "text": f"{len(failures)} launches failed within an hour, so everything is switched off",
                            "command": "make chain-on", "episode": f"breaker@{failures[-1]}", "slot": "breaker"}, None, stamp)
    except Exception as exc:  # noqa: BLE001
        text = f"circuit breaker check failed: {type(exc).__name__}"
        if quiet_ok("breaker", text, stamp):
            store.append_events_quietly([{"ts": stamp, "event": "breaker-error", "error": text}])


def housekeeping(chains: list[dict], config: dict, stamp: int) -> None:
    """Retention (hourly) after the pass; never raises."""
    try:
        done = store.prune_retention(chains, config, stamp)
        if any(done.values()):
            store.append_events_quietly([{"ts": stamp, "event": "retention", **done}])
    except Exception as exc:  # noqa: BLE001
        text = f"retention failed: {type(exc).__name__}"
        if quiet_ok("retention", text, stamp):
            store.append_events_quietly([{"ts": stamp, "event": "retention-error", "error": text}])


def refusal_exit(exc: Refusal, stamp: int) -> int:
    """The exit code of a refused tick; the message is printed once per change, then hourly (cron would otherwise
    repeat the same line every minute)."""
    if quiet_ok("tick-refusal", str(exc), stamp):
        return fail(exc.code, str(exc))
    return exc.code


def tick_budget() -> float:
    """Seconds one tick may work (90). STAGE_CHAIN_TICK_TENTHS (test seam) shortens it."""
    value = stage_result.seam_env("STAGE_CHAIN_TICK_TENTHS")
    return int(value) / 10 if value and value.isdigit() and int(value) > 0 else float(TICK_BUDGET)


def launch_room(budget: float | None = None) -> float:
    """Seconds of the tick that must be left before a launch or resume may start: a `claude` call can take 60 s."""
    return (tick_budget() if budget is None else budget) * LAUNCH_ROOM_SHARE


def children_of_self() -> list[int]:
    """Direct child processes of this one, read from /proc (real /proc: this is about the real tick process)."""
    me, found = os.getpid(), []
    try:
        names = [entry for entry in os.listdir("/proc") if entry.isdigit()]
    except OSError:
        return []
    for name in names:
        try:
            text = Path("/proc", name, "stat").read_text()
            if int(text[text.rindex(")") + 1:].split()[1]) == me:
                found.append(int(name))
        except (OSError, ValueError, IndexError):
            continue
    return found


def arm_watchdog(seconds: float) -> bool:
    """End the whole tick, alert round included, after `seconds`: log it, kill the tick's own children and exit
    TICK_TIMEOUT. The state lock is a flock, so it dies with the process and the next tick runs. A launch that was cut
    off leaves its saved intent, which the next tick treats as an orphan (`needs-user`, never relaunched). False when it
    cannot be armed (not the main thread)."""
    def expire(_signum: int, _frame: object) -> None:
        try:
            for pid in children_of_self():  # first: whole process groups (each adapter child leads its own)
                with contextlib.suppress(OSError):
                    os.killpg(pid, signal.SIGKILL)
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            stamp = store.now()
            message = f"tick stopped after {seconds:g}s (its own limit); the next tick runs"
            with contextlib.suppress(OSError):
                os.write(2, f"stage-chain: {message}\n".encode())  # not print(): the handler may land mid-write
            store.append_events_quietly([{"ts": stamp, "event": "tick-timeout", "seconds": seconds}])
        finally:
            os._exit(TICK_TIMEOUT)
    try:
        signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    except ValueError:
        return False
    return True


def disarm_watchdog() -> None:
    with contextlib.suppress(ValueError):
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)


def listing_failures() -> int:
    """Consecutive ticks that could not list sessions (login environment or `claude agents` failed)."""
    try:
        return max(0, int((store.state_dir() / "listing-failures").read_text().strip()))
    except (OSError, ValueError):
        return 0


def note_listing(ok: bool, stamp: int) -> None:
    """Count ticks that could not list sessions; after LISTING_ALERT_AFTER in a row tell the user once (a chain would
    otherwise wait for ever in silence while the heartbeat keeps advancing)."""
    path = store.state_dir() / "listing-failures"
    if ok:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return
    count = listing_failures() + 1
    with contextlib.suppress(OSError):
        store.write_atomic(path, f"{count}\n")
    if count == LISTING_ALERT_AFTER:
        with contextlib.suppress(Exception):
            alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": alerts.GLOBAL_STAGE, "urgent": True,
                            "text": f"the chain watcher could not list sessions for {count} ticks in a row, so nothing "
                                    "launches or resumes. Run stage-chain.sh env-names and check ~/.zshrc and PATH",
                            "command": "make chain-ls", "episode": f"no-listing@{stamp}", "slot": "listing"}, None, stamp)


def read_cursor(name: str = "rr-cursor") -> str | None:
    try:
        return (store.state_dir() / name).read_text().strip() or None
    except OSError:
        return None


def write_cursor(chain_id: str, name: str = "rr-cursor") -> None:
    with contextlib.suppress(OSError):
        store.write_atomic(store.state_dir() / name, chain_id + "\n")


def clear_cursor(name: str = "rr-cursor") -> None:
    """Every chain got its pass: the next tick starts from the oldest again."""
    with contextlib.suppress(OSError):
        (store.state_dir() / name).unlink(missing_ok=True)


def round_robin(chains: list[dict], cursor: str | None) -> list[dict]:
    """Chains oldest first, starting after the one the previous tick ended on, so a tick that runs out of time never
    starves the chains at the end of the list."""
    ordered = sorted(chains, key=lambda c: (c["created_at"], c["chain_id"]))
    ids = [c["chain_id"] for c in ordered]
    if cursor in ids:
        start = ids.index(cursor) + 1
        return ordered[start:] + ordered[:start]
    return ordered


def report_gap(previous: int | None, chains: list[dict], stamp: int) -> None:
    """The first tick after a gap over 10 minutes (host off, watcher down, cron disabled) says so: one event always,
    and an information notice when a chain was waiting to be watched. Never raises."""
    try:
        if previous is None or not 0 < stamp - previous > GAP_REPORT_AFTER:
            return
        gap = stamp - previous
        watched = [c for c in chains if c["state"] not in stage_chain.TERMINAL]
        store.append_events_quietly([{"ts": stamp, "event": "watcher-gap", "seconds": gap, "chains": len(watched)}])
        if watched:
            alerts.enqueue({"kind": "info", "plan": alerts.GLOBAL_PLAN, "stage": alerts.GLOBAL_STAGE,
                            "text": f"the watcher did not run for {alerts.format_age(gap)} (host off or watcher stopped); "
                                    "chains were not watched in that time"}, None, stamp)
    except Exception as exc:  # noqa: BLE001 - a report must never stop the tick
        store.append_events_quietly([{"ts": stamp, "event": "gap-report-error", "error": type(exc).__name__}])


def cron_log_path() -> Path:
    """The file the cron line appends the tick's stderr to (host_guard.py `STATE`)."""
    if stage_result.test_mode():
        return store.state_dir() / "tick-cron.log"
    return Path(os.environ.get("HOSTQ_DIR") or Path.home() / ".local" / "state" / "hostq") / "stage-chain-tick-cron.log"


def masters_cron_log_path() -> Path:
    """The file the masters cron line appends the pass's stderr to (host_guard.py `STATE`)."""
    return cron_log_path().with_name("masters-cron.log" if stage_result.test_mode() else "stage-chain-masters-cron.log")


def rotate_cron_log(path: Path | None = None) -> None:
    """Keep the cron log from growing for ever: past 2 MB it moves to `.1` (one old copy). The cron shell opens the
    file anew every run, so a rename between runs is safe. Never raises."""
    path = path or cron_log_path()
    with contextlib.suppress(OSError):
        if path.stat().st_size >= CRON_LOG_MAX:
            os.replace(path, path.with_name(path.name + ".1"))


def cmd_tick(_args: argparse.Namespace, adapter: stage_chain_sessions.Sessions | None = None,
             sender: alerts.Sender | None = None, pr_reader: stage_chain_pr.PrReader | None = None,
             step_gate: stage_chain_steps.StepGate | None = None, windows: cw.Windows | None = None,
             cleanup_world: cleanup.CleanupWorld | None = None, runs_reader: deploy.RunReader | None = None,
             rerunner: deploy.Rerunner | None = None) -> int:
    """One pass over every chain that is not over. A tick that finds the lock held exits 17: the earlier tick is still
    working. The whole tick, alert round included, ends after its budget (90 s): see `arm_watchdog`. With no chain in
    a non-final state it never runs `claude` or `gh`, but still sends alerts, prunes and writes the heartbeat. The plan
    windows pass runs last (see `run_windows`); the real tmux adapter is built only when the config key `windows` is 1."""
    paused = landing.pause_reason()  # `stronghold-land.sh` is updating the live tree (or left it unfinished)
    if paused:
        print(f"stage-chain: tick skipped: {paused}", file=sys.stderr)
        return OK
    adapter = adapter or stage_chain_sessions.RealSessions()
    sender = sender or alerts.RealSender()
    windows = windows if windows is not None else windows_if_on()
    cleanup_world = cleanup_world or cleanup.RealCleanupWorld(adapter)
    budget = tick_budget()
    deadline = time.monotonic() + budget
    armed = arm_watchdog(budget)
    try:
        return _tick(adapter, sender, deadline, budget, pr_reader, step_gate, windows, cleanup_world, runs_reader, rerunner)
    finally:
        if armed:
            disarm_watchdog()


class TickRun:
    """What one tick shares between its passes: the chains as they are now, the session listing, capacity, the one
    launch allowed, and the chains whose PR read was deferred until the state lock is free."""

    def __init__(self, adapter: stage_chain_sessions.Sessions, deadline: float, budget: float, stamp: int,
                 pr_reader: stage_chain_pr.PrReader | None, step_gate: stage_chain_steps.StepGate | None = None,
                 runs_reader: deploy.RunReader | None = None, rerunner: deploy.Rerunner | None = None) -> None:
        self.adapter, self.deadline, self.budget, self.stamp, self.pr_reader = adapter, deadline, budget, stamp, pr_reader
        self.step_gate = step_gate
        self.runs_reader, self.rerunner = runs_reader, rerunner
        self.reruns: list[dict] = []  # rerun actions decided this tick: sent after the state lock is released
        self.alert_chains: list[dict] | None | bool = False  # False: no alert round; None: chain files unreadable
        self.chains: list[dict] = []
        self.config: dict = {}
        self.listing: list[dict] | None = None
        self.boot: str | None = None
        self.capacity_by_repo: dict[str, bool | None] = {}
        self.launched = False
        self.deferred: list[tuple[dict, str]] = []  # (chain, its saved text when the read was decided)


def _run_one(run: TickRun, chain: dict, poll: dict | None = None) -> dict:
    if run.launched:
        capacity: bool | None = False  # one launch per tick: the next chain waits for the memory to show up
    else:
        if chain["repo"] not in run.capacity_by_repo:
            run.capacity_by_repo[chain["repo"]] = safe_capacity(chain, run.listing)
        capacity = run.capacity_by_repo[chain["repo"]]
    before = chain.get("intent")
    try:
        new = tick_chain(chain, run.chains, run.adapter, run.listing, capacity, run.boot, run.stamp, run.config,
                         run.deadline, poll, run.step_gate, run.reruns)
    except Exception as exc:  # noqa: BLE001 - one bad chain must not stop the others or the heartbeat
        new = isolate_failure(chain, exc, run.stamp)
        if new is chain or (isinstance(new.get("intent"), dict)
                            and new["intent"].get("phase") in ("launching", "launched")):
            run.launched = True  # a launch may be under way (or the saved state is unknown): no second one
    run.chains = [new if c["chain_id"] == new["chain_id"] else c for c in run.chains]
    if new.get("state") == "usage-limited" and (chain.get("state") != "usage-limited"
                                                 or new.get("usage_hit_at") != chain.get("usage_hit_at")):
        try:
            register_usage(new, run.chains, run.stamp)  # the chain joins the usage episode (its hold, its release slot)
        except Exception as exc:  # noqa: BLE001 - the chain is saved; a failed record write is retried by nothing, so say so
            store.append_events_quietly([{"ts": run.stamp, "chain": new["chain_id"], "event": "usage-episode-error",
                                          "error": f"{type(exc).__name__}: {exc}"[:200]}])
    if len(new["launches"]) > len(chain["launches"]) or len(new["sessions"]) > len(chain["sessions"]) \
            or (new.get("intent") != before and new["intent"]):  # usage resumes and probes add a session, not a launch
        run.launched = True
    return new


def _first_pass(run: TickRun) -> None:
    """Every chain except the ones with a PR read due, under the state lock. Those are set aside: a read can take a
    minute, and `chain-cancel`, `chain-resume` and `chain-off` must never wait for GitHub."""
    stamp = run.stamp
    with store.locked(wait=TICK_LOCK_WAIT):
        if stage_result.seam_env("STAGE_CHAIN_HANG_AT") == "tick":
            time.sleep(3600)  # test seam: a tick that hangs, ended only by its own watchdog
        try:
            run.chains = load_all()  # strict: one unreadable chain file means no launches this tick
        except Refusal as exc:
            if exc.code == BAD_STATE:
                run.alert_chains = None  # the user still hears about it, after the lock is released
            raise
        run.config = store.load_config()
        settle_usage_episode(run.chains, stamp)
        previous_beat = store.read_heartbeat()
        report_gap(previous_beat, run.chains, stamp)
        watching = [c for c in run.chains if c["state"] not in stage_chain.TERMINAL]
        if watching:  # nothing to watch: no `claude`, no `gh`
            run.listing, run.boot = safe_list(run.adapter), world.boot_id()
            note_listing(run.listing is not None, stamp)
            if run.listing is None and quiet_ok("tick-no-listing", "no listing", stamp):
                store.append_events([{"ts": stamp, "event": "tick-no-listing", "in_a_row": listing_failures()}])
        else:
            note_listing(True, stamp)
        check_breaker(run.chains, stamp)
        check_masters_heartbeat(stamp)
        for chain in round_robin(run.chains, read_cursor()):
            if chain["state"] in stage_chain.TERMINAL:
                continue  # a cancelled chain never adopts, launches or resumes
            if time.monotonic() >= run.deadline - run.budget * ALERT_RESERVE_SHARE:
                store.append_events([{"ts": stamp, "event": "tick-out-of-time"}])
                break
            write_cursor(chain["chain_id"])
            if chain.get("intent") is None and (stage_chain.pr_poll_due(chain, stamp)
                                                or stage_chain.main_poll_due(chain, stamp)):
                run.deferred.append((chain, stage_chain.dumps(chain)))  # its read and its step come after the lock
                continue
            _run_one(run, chain)
        else:
            clear_cursor()  # only a tick that ran out of time leaves a cursor for the next one
        run.alert_chains = run.chains
        check_breaker(run.chains, stamp)
        housekeeping(run.chains, run.config, stamp)
        rotate_cron_log()
        store.write_heartbeat(stamp)  # last: only a tick that got this far counts as alive


def _send_reruns(run: TickRun) -> None:
    """The rerun commands the machine decided this tick (each already saved as attempted, so a tick that dies before or
    after the call never sends one twice). They run here, after the state lock was released, one timeout each. A refused
    or unsent rerun gives the chain one `main-rerun-failed` pass."""
    for action in run.reruns:
        timeout = stage_chain_pr.timeout_for(run.deadline - time.monotonic() - run.budget * ALERT_RESERVE_SHARE)
        error = None if timeout is not None else "no time was left in the tick to send it"
        if timeout is not None:
            try:
                error = (run.rerunner or deploy.RealRerunner()).rerun(str(action.get("repo_dir") or ""), action["run_id"], timeout)
            except Exception as exc:  # noqa: BLE001 - whatever the command did, the chain is told it did not work
                error = f"{type(exc).__name__}: {stage_result.mask(' '.join(str(exc).split()))[:160]}"
        store.append_events_quietly([{"ts": store.now(), "chain": action["chain"], "event": "main-rerun-sent",
                                      "run": action["run_id"], "ok": error is None, "error": error}])
        if error is not None:
            _rerun_failed(run, action, error)


def _rerun_failed(run: TickRun, action: dict, error: str) -> None:
    run.stamp = store.now()
    try:
        with store.locked(wait=APPLY_LOCK_WAIT):
            chains = load_all()
            current = next((c for c in chains if c["chain_id"] == action["chain"]), None)
            if current is None or current.get("state") != "main-watch" or current.get("intent") is not None:
                return  # the chain moved on (cancelled, ended) while the command ran: nothing to tell it
            run.chains = chains
            _run_one(run, current, {"event": "main-rerun-failed", "run": action["run_id"], "error": error})
            run.alert_chains = run.chains
    except (store.LockBusy, Refusal) as exc:
        store.append_events_quietly([{"ts": run.stamp, "chain": action["chain"], "event": "main-rerun-failure-unrecorded",
                                      "why": str(exc)[:160]}])


def _read_polls(run: TickRun) -> dict[str, dict | None]:
    """The PR reads of the deferred chains, with NO lock on the state, in a rotation that starts after the chain the
    last tick read first, one shared time budget (a slow read leaves the later ones for the next tick). The tick lock
    is still held, so no other tick runs meanwhile."""
    answers: dict[str, dict | None] = {}
    by_id = {c["chain_id"]: c for c, _ in run.deferred}
    for chain in round_robin(list(by_id.values()), read_cursor(PR_CURSOR)):
        left = run.deadline - time.monotonic() - run.budget * ALERT_RESERVE_SHARE
        if stage_chain_pr.timeout_for(left) is None:  # no time to start this read: the cursor stays on the last one tried
            store.append_events([{"ts": run.stamp, "event": "tick-pr-reads-out-of-time"}])
            return answers
        write_cursor(chain["chain_id"], PR_CURSOR)  # before the read: a read that ends the tick is not first again
        poll = poll_pr(chain, run.stamp, run.deadline, run.pr_reader, run.runs_reader)
        if poll is None:
            continue  # not due after all: nothing to read for this one
        answers[chain["chain_id"]] = poll
    clear_cursor(PR_CURSOR)
    return answers


def _apply_polls(run: TickRun, answers: dict[str, dict | None]) -> None:
    """Take the state lock, reload every deferred chain and give it its step with the answer ONLY when the saved chain is
    exactly the one the read was made for (same state, link, PR number, head and every other field). A chain the user
    cancelled, resumed or changed meanwhile, or that is gone, discards the answer and waits for the next tick."""
    run.stamp = stamp = store.now()  # the reads may have taken a minute: events and read times use the time of the step
    try:
        with store.locked(wait=APPLY_LOCK_WAIT):
            try:
                reloaded = {c["chain_id"]: c for c in load_all()}
            except Refusal:
                store.append_events([{"ts": stamp, "event": "tick-pr-apply-skipped", "why": "chain files unreadable"}])
                return
            run.chains = list(reloaded.values())  # what is saved now, user changes during the reads included
            for chain, saved in run.deferred:
                if time.monotonic() >= run.deadline - APPLY_MIN_LEFT:
                    store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "tick-out-of-time"}])
                    continue  # a step is cheap and a launch refuses itself when little time is left
                current = reloaded.get(chain["chain_id"])
                if current is None or stage_chain.dumps(current) != saved:
                    store.append_events([{"ts": stamp, "chain": chain["chain_id"], "event": "pr-answer-discarded",
                                          "why": "the chain changed while GitHub was read"}])
                    continue
                _run_one(run, current, answers.get(current["chain_id"]))
            run.alert_chains = run.chains
    except store.LockBusy:
        store.append_events([{"ts": stamp, "event": "tick-pr-apply-skipped", "why": "state lock busy",
                              "chains": [c["chain_id"] for c, _ in run.deferred]}])


# ----------------------------------------------------------------------------- the start queue (the tick's pass)

QUEUE_MARK_CODES = (NO_PLAN, STARTED, NO_RECORD, ACTIVE_CHAIN, USAGE)  # a refusal about the entry itself: it is marked once
QUEUE_GLOBAL_CODES = (OFF_PRESENT, NO_ALERTS, OBSERVE_MODE, LOCK_BUSY)  # a refusal about the whole queue: held, never marked
QUEUE_STARTED, QUEUE_MARKED, QUEUE_HELD = "started", "marked", "held"
QUEUE_TEXT_MAX = 200


def queue_text(text: object) -> str:
    """One masked line of at most `QUEUE_TEXT_MAX` characters: what a mark or a hold stores."""
    return stage_result.mask(" ".join(str(text).split()))[:QUEUE_TEXT_MAX]


def queue_reserve_reached(run: TickRun) -> bool:
    """Has the tick reached the time it keeps for the alert round? The same guard the chain passes use."""
    return time.monotonic() >= run.deadline - run.budget * ALERT_RESERVE_SHARE


def alert_damaged_queue(stamp: int) -> None:
    """The one notice of a damaged queue: the same episode every tick (named by the file's digest), so it is sent once and
    then only as a slow reminder, and a file changed by hand is told again."""
    try:
        digest = hashlib.sha256(store.queue_path().read_bytes()).hexdigest()
    except OSError:
        digest = "unreadable"
    alerts.enqueue({"kind": "needs-you", "slot": "queue", "plan": alerts.GLOBAL_PLAN, "stage": "queue",
                    "episode": f"{alerts.QUEUE_DAMAGED_PREFIX}{digest}", "text": qdoc.DAMAGED_TEXT,
                    "command": "make chain-queue-repair"}, None, stamp)


def adopt_entries(doc: dict, chains: list[dict], runs: list[dict], stamp: int) -> list[dict]:
    """Remove from `doc` every entry that was already started, with an event and no start: one whose id is stamped on a
    chain or run (a crash between creating it and writing the queue), and one whose plan has a chain or master run made
    at or after the entry was added that is not cancelled (started by hand; `review_only`, `shadow` and practice runs do
    not count, as in `dependency_state`). Returns the events."""
    stamped = {item["queue_entry"] for item in (*chains, *runs) if item.get("queue_entry")}
    kept: list[dict] = []
    events: list[dict] = []
    for entry in doc["entries"]:
        bucket, name = qdoc.split_ref(entry["plan"])
        if entry["kind"] == "master":
            made = [r for r in runs if (r.get("repo"), r.get("plan")) == (bucket, name) and r.get("state") != "cancelled"
                    and r.get("practice") is not True]
        else:
            made = [c for c in chains if (c.get("repo"), c.get("plan")) == (bucket, name) and c.get("state") != "cancelled"
                    and c.get("review_only") is not True and c.get("shadow") is not True]
        by_hand = [item for item in made if item["created_at"] >= entry["added_at"]]
        if entry["id"] in stamped:
            why = "its chain or run was already created"
        elif by_hand:
            why = "it was started by hand"
        else:
            kept.append(entry)
            continue
        events.append({"ts": stamp, "event": "queue-adopt", "id": entry["id"], "plan": entry["plan"], "why": why})
    doc["entries"] = kept
    return events


def clear_last_holds(doc: dict, keep: str | None) -> bool:
    """Forget the stored hold of every entry except `keep`; True when any was set. Only the entry being checked may carry
    one, so a screen never shows a hold that no tick is looking at any more."""
    changed = False
    for entry in doc["entries"]:
        if entry["id"] != keep and entry["last_hold"] is not None:
            entry["last_hold"] = None
            changed = True
    return changed


def hold_entry(doc: dict, entry: dict, code: int, reason: str, stamp: int) -> str:
    """Hold the queue at this entry and save why as its `last_hold` (written only when the code or reason changed)."""
    reason = queue_text(reason)
    old = entry["last_hold"]
    if old is None or (old["code"], old["reason"]) != (code, reason):
        entry["last_hold"] = {"code": code, "reason": reason, "at": stamp}
        store.write_queue(doc)
    return QUEUE_HELD


def mark_entry(doc: dict, entry: dict, code: int, reason: str, stamp: int) -> str:
    """Mark the entry refused, once. The notice is queued first: a crash between the two steps can only repeat it."""
    reason = queue_text(reason)
    alerts.enqueue({"kind": "needs-you", "slot": f"queue-{entry['id']}", "plan": entry["plan"], "stage": "queue",
                    "episode": f"{entry['id']}-{stamp}", "command": f"make chain-queue-release ID={entry['id']}",
                    "text": f"queue entry {entry['id']} was refused and stays in the queue: {reason}"}, None, stamp)
    entry["refused"] = {"code": code, "reason": reason, "at": stamp}
    entry["last_hold"] = None
    store.write_queue(doc)
    store.append_events([{"ts": stamp, "event": "queue-refused", "id": entry["id"], "plan": entry["plan"], "code": code,
                          "reason": reason}])
    return QUEUE_MARKED


def queue_capacity(run: TickRun, repo: str) -> bool | None:
    """Room for one more chained session for `repo`: the tick's own answer when the chain pass made one, else measured
    here (reading the session list too when the chain pass had nothing to watch)."""
    if repo not in run.capacity_by_repo:
        if run.listing is None:
            run.listing = safe_list(run.adapter)
        run.capacity_by_repo[repo] = safe_capacity({"repo": repo}, run.listing)
    return run.capacity_by_repo[repo]


def create_queue_start(run: TickRun, entry: dict, chains: list[dict], runs: list[dict]) -> dict:
    """The chain or master run an entry asks for, made by the same bodies as `start`, `plan` and a master `start`."""
    if entry["kind"] == "master":
        return create_master_run(entry["plan"], chains, runs, queue_entry=entry["id"], queue_pass=True)
    request = entry["request"]
    if request is not None:
        plan_request_checks(entry["plan"], request)
    return create_chain(entry["plan"], entry["from_stage"] or DEFAULT_FROM, chains, request=request, allow_shadow=False,
                        queue_entry=entry["id"], queue_pass=True, step_gate=run.step_gate)


def queue_refused(doc: dict, entry: dict, exc: Refusal, stamp: int) -> str:
    """What a refused start does: an entry's own refusal marks it, a global one holds the queue and nothing else, and any
    other code (or a step check that gave no answer) holds the queue with its reason saved on the entry."""
    if isinstance(exc, Unanswered) or exc.code not in (*QUEUE_MARK_CODES, *QUEUE_GLOBAL_CODES):
        return hold_entry(doc, entry, exc.code, str(exc), stamp)
    if exc.code in QUEUE_GLOBAL_CODES:
        return QUEUE_HELD
    return mark_entry(doc, entry, exc.code, str(exc), stamp)


def queue_failed(run: TickRun, doc: dict, entry: dict, exc: Exception) -> str:
    """An error that is not a refusal, raised while checking or creating one entry. When its chain or run was already
    saved the entry is left alone (the next tick adopts it); otherwise it is marked with the masked error text."""
    chains, runs, _unreadable = queue_inputs()
    if any(item.get("queue_entry") == entry["id"] for item in (*chains, *runs)):
        run.launched = True
        return QUEUE_STARTED
    text = f"{type(exc).__name__}: {exc}"
    print(f"stage-chain: queue entry {entry['id']} failed: {queue_text(text)}", file=sys.stderr)
    return mark_entry(doc, entry, BAD_STATE, f"the start failed with {queue_text(text)}", run.stamp)


def start_entry(run: TickRun, doc: dict, entry: dict, chains: list[dict], runs: list[dict]) -> str:
    """Try to start one ready entry: `started`, `marked` (refused; go on to the next row) or `held` (stop for this tick)."""
    stamp = run.stamp
    usage = squeue.entry_usage_hold(entry, chains, stamp)  # asked again on purpose (fail-safe): the view a moment ago may be stale
    if usage is not None:
        return hold_entry(doc, entry, 0, usage, stamp)
    repo = qdoc.split_ref(entry["plan"])[0]
    if queue_capacity(run, repo) is not True:
        return hold_entry(doc, entry, 0, f"no room to start a chained session for {repo} now (or its capacity could not be measured)", stamp)
    try:
        made = create_queue_start(run, entry, chains, runs)
    except store.LockBusy:
        store.append_events_quietly([{"ts": stamp, "event": "queue-start-lock-busy", "id": entry["id"]}])
        return QUEUE_HELD
    except Refusal as exc:
        return queue_refused(doc, entry, exc, stamp)
    except Exception as exc:  # noqa: BLE001 - one entry that raises must not block the entries behind it
        return queue_failed(run, doc, entry, exc)
    run.launched = True  # nothing else starts this tick; the new chain launches through the normal `starting` path
    crash_point("queue-started")
    doc["entries"].remove(entry)
    store.write_queue(doc)
    event = {"ts": stamp, "event": "queue-start", "id": entry["id"], "plan": entry["plan"], "kind": entry["kind"]}
    if entry["kind"] == "master":
        event["master_id"] = made["master_id"]
    else:
        event["chain"] = made["chain_id"]
        run.chains = [*run.chains, made]
    store.append_events([event])
    return QUEUE_STARTED


def queue_pass(run: TickRun) -> None:
    """Under the state lock: a damaged queue starts nothing and is reported; otherwise adopt the entries already started,
    stop while anything holds the queue, and start the first ready entry (refused ones are marked and passed over)."""
    stamp = run.stamp
    doc, damaged = store.read_queue()
    if damaged or doc is None:
        alert_damaged_queue(stamp)
        return
    chains, runs, unreadable = queue_inputs()
    events = adopt_entries(doc, chains, runs, stamp)
    if events:
        store.write_queue(doc)
        store.append_events(events)
    hold = None if run.launched else squeue.queue_hold(chains, runs, unreadable, stamp)
    if run.launched or hold is not None or not doc["entries"]:
        return
    rows = squeue.queue_view(doc, False, chains, runs, squeue.RealPlanReader(), None, stamp)["rows"]
    ready = [row for row in rows if squeue.is_tick_candidate(row)]
    if not ready and clear_last_holds(doc, None):
        store.write_queue(doc)
    by_id = {entry["id"]: entry for entry in doc["entries"]}
    for row in ready:
        if queue_reserve_reached(run):
            store.append_events([{"ts": stamp, "event": "tick-out-of-time"}])
            return
        entry = by_id[row["id"]]
        if clear_last_holds(doc, entry["id"]):
            store.write_queue(doc)
        if start_entry(run, doc, entry, chains, runs) != QUEUE_MARKED:
            return


def run_queue(run: TickRun) -> None:
    """The queue pass of a tick, after the chain passes (a chain whose PR read launches this tick keeps the launch). It
    takes the state lock again and reloads; a busy lock skips only this pass, and an error in it is logged and never stops
    the rest of the tick or a running chain."""
    try:
        if queue_reserve_reached(run):
            return
        with store.locked(wait=APPLY_LOCK_WAIT):
            queue_pass(run)
    except store.LockBusy:
        store.append_events_quietly([{"ts": run.stamp, "event": "queue-pass-skipped", "why": "state lock busy"}])
    except Exception as exc:  # noqa: BLE001 - see the docstring
        text = queue_text(f"{type(exc).__name__}: {exc}")
        print(f"stage-chain: queue pass failed: {text}", file=sys.stderr)
        store.append_events_quietly([{"ts": run.stamp, "event": "queue-pass-error", "error": text}])


CLOSE_QUIET = {"done": stage_chain.CLOSE_AFTER, "blocked": stage_chain.CLOSE_AFTER,
               "working": stage_chain.CLOSE_AFTER_WORKING}


def _close_one(run: TickRun, chain: dict, sid: str, entry: dict | None) -> dict:
    """Close one session whose stage is over. Only a listed background session that is `done`, `blocked` or `working`,
    `idle`, not waiting and silent for its `CLOSE_QUIET` time is stopped; anything unknown leaves it open. `blocked` is
    Claude's own label for a last turn that left something open: with the stage over it is out of date, and a real
    pending question shows as `waiting`, not `idle`. `working` can stay on an idle session for hours after its last turn
    (2026-12-28: four of them filled the session limit); it may also mean a background job, hence the longer silence.
    Returns the chain to go on with."""
    if entry is None or stage_chain_sessions.listed_gone(entry):
        return _close_gone(run, chain, sid)
    if any(s.get("session_id") == sid and "gone_ticks" in s for s in chain["sessions"]):
        chain = stage_chain.clear_gone(chain, sid)  # it came back: the count of absent ticks starts over
        store.save_chain(chain)
    quiet_needed = CLOSE_QUIET.get(entry.get("state"))
    if entry.get("kind") != "background" or quiet_needed is None or entry.get("status") != "idle" \
            or entry.get("waitingFor"):
        return chain
    quiet_since = run.adapter.progress_at(sid)
    if isinstance(quiet_since, bool) or not isinstance(quiet_since, (int, float)) \
            or store.now() - quiet_since < quiet_needed:
        return chain  # the user may be talking to it
    if store.launch_hold():
        return chain  # chaining was switched off meanwhile: every session is left alone
    run.adapter.stop(sid)
    store.append_events_quietly([{"ts": run.stamp, "chain": chain["chain_id"], "event": "session-closed",
                                  "session": sid[:8], "short_id": sid[:8], "stage": _session_stage(chain, sid),
                                  "how": "stopped"}])
    new = stage_chain.mark_closed(chain, sid, run.stamp, "stopped")
    store.save_chain(new)
    return new


def _session_stage(chain: dict, sid: str) -> str | None:
    """The stage of the session's newest entry in the chain."""
    return next((s.get("stage") for s in reversed(chain["sessions"]) if s.get("session_id") == sid), None)


def _close_gone(run: TickRun, chain: dict, sid: str) -> dict:
    """The session is not listed (or listed stopped) this tick: count it, and mark it closed only once it has been gone
    for GONE_TICKS_TO_CLOSE ticks in a row, so a session away for a moment (a Claude Code upgrade) is not lost."""
    chain, ticks = stage_chain.note_gone(chain, sid)
    if ticks < stage_chain.GONE_TICKS_TO_CLOSE:
        store.save_chain(chain)
        return chain
    store.append_events_quietly([{"ts": run.stamp, "chain": chain["chain_id"], "event": "session-closed",
                                  "session": sid[:8], "short_id": sid[:8], "stage": _session_stage(chain, sid),
                                  "how": "gone"}])
    new = stage_chain.mark_closed(chain, sid, run.stamp, "gone")
    store.save_chain(new)
    return new


def _restart_gone_counts(chains: list[dict], by_id: dict) -> bool:
    """A session that is listed this tick (not gone) starts its count of absent ticks over, whether or not it is due for
    closing, so GONE_TICKS_TO_CLOSE really means consecutive ticks. True when a chain was saved."""
    saved = False
    for chain in chains:
        for sid in {s.get("session_id") for s in chain["sessions"] if "gone_ticks" in s}:
            entry = by_id.get(sid)
            if entry is not None and not stage_chain_sessions.listed_gone(entry):
                chain = stage_chain.clear_gone(chain, sid)
                store.save_chain(chain)
                saved = True
    return saved


def plan_over(chain: dict) -> bool:
    """Is a stopped chain's plan landed (stronghold: a landing record for its branch) or moved to `completed/` (a PR
    merged elsewhere finishes it)? Local reads only. Unreadable or any doubt: False (the sessions stay)."""
    if chain["state"] not in ("needs-user", "blocked") or not chain.get("plan"):
        return False
    try:
        found = open_plan(f"{chain['repo']}/{chain['plan']}", completed_ok=True)
        if isinstance(found, str):
            return False
        path, doc = found
        if path.parent.parent.name == "completed":
            return True
        branch = str(doc.frontmatter.get("branch") or "").strip()
        if chain["repo"] == "stronghold" and stronghold_landed.is_landing_branch(branch):
            return stronghold_landed.is_plan_landed(path, branch, path.parents[2].name, path.stem)
    except Exception:  # noqa: BLE001 - an unreadable plan is "not over"
        return False
    return False


def _close_finished(run: TickRun) -> None:
    """Close the chains' own sessions whose stage is over (conversations are kept). It runs after every step of the tick,
    on freshly loaded chains, so it can neither hold one up nor discard a PR answer."""
    if store.launch_hold():
        return
    try:
        with store.locked(wait=APPLY_LOCK_WAIT):
            loaded = load_all()
            due = [(c, sid) for c in loaded for sid in stage_chain.closable_sessions(c, run.stamp, plan_over(c))]
            counting = any("gone_ticks" in s and not stage_chain.is_int(s.get("closed_at"))
                           for c in loaded for s in c["sessions"])
            listing = safe_list(run.adapter) if due or counting else None
            if listing is None:
                return
            by_id = {e.get("sessionId"): e for e in listing}
            if _restart_gone_counts(loaded, by_id):  # a saved chain: take the due list from the saved state
                due = [(c, sid) for c in load_all() for sid in stage_chain.closable_sessions(c, run.stamp, plan_over(c))]
            chains = {c["chain_id"]: c for c, _ in due}
            for chain, sid in due:
                if time.monotonic() >= run.deadline - run.budget * ALERT_RESERVE_SHARE:
                    return  # the next tick goes on
                try:
                    chains[chain["chain_id"]] = _close_one(run, chains[chain["chain_id"]], sid, by_id.get(sid))
                except Exception as exc:  # noqa: BLE001 - a session left open is harmless; the next tick tries again
                    if quiet_ok(f"close:{sid}", type(exc).__name__, run.stamp):
                        store.append_events_quietly([{"ts": run.stamp, "chain": chain["chain_id"],
                                                      "event": "session-close-failed", "session": sid[:8],
                                                      "error": type(exc).__name__}])
    except (Refusal, store.LockBusy, store.StoreError):
        return  # already reported by the passes before this one


def _cleanup_merged(run: TickRun, world: cleanup.CleanupWorld | None) -> None:
    """After the sessions are closed: remove the worktrees of merged PRs that are due, then stop what the sessions closed
    on an earlier tick started in their worktrees (`stage_chain_cleanup`). It runs under the tick lock and outside the
    state lock, and an exception in either pass logs and leaves the other pass and the tick's other work alone."""
    if world is None:
        return
    for name, one_pass in (("cleanup-pass", cleanup.run_cleanup), ("stage-stop-pass", cleanup.run_stage_stops),
                           ("issue-close-pass", cleanup.run_issue_closes), ("orphan-pass", orphans.run_orphans)):
        try:
            one_pass(world, run.stamp, run.deadline, run.budget)
        except Exception as exc:  # noqa: BLE001 - a removal or stop left for the next tick is harmless
            error = f"{type(exc).__name__}: {stage_result.mask(' '.join(str(exc).split()))[:120]}"
            print(f"stage-chain: {name} failed: {error}", file=sys.stderr)
            if quiet_ok(name, error, run.stamp):
                store.append_events_quietly([{"ts": run.stamp, "event": "worktree-cleanup-failed", "error": error,
                                              "pass": name}])


def _memory_record(run: TickRun) -> None:
    """After the main pass: one claude.slice memory record when the last is MEMORY_RECORD_EVERY old. An unreadable reading logs one
    `memory-unreadable` event an hour; nothing here ever changes a chain or the tick's result."""
    error = stage_chain_memory.record_pass(run.stamp, run.chains, run.config)
    if error and quiet_ok("memory-unreadable", error, run.stamp):
        store.append_events_quietly([{"ts": run.stamp, "event": "memory-unreadable", "error": error}])


def windows_if_on() -> cw.Windows | None:
    """The real tmux adapter when the config key `windows` is 1, else None (no tmux process is ever started). Read before
    any chain; a config that cannot be read leaves windows off."""
    try:
        return cw.RealWindows() if store.load_config().get("windows") == 1 else None
    except Exception:  # noqa: BLE001
        return None


def run_windows(deadline: float, stamp: int, windows: cw.Windows | None) -> None:
    """The plan windows pass, after the alert round. It reads its own config and chains (`run.config` is empty after a
    refused tick), never raises and never changes a chain or the tick's exit code. `windows` None still lets it log a bad
    `windows` config value once."""
    cw.windows_pass(deadline, stamp, windows)


def _tick(adapter: stage_chain_sessions.Sessions, sender: alerts.Sender, deadline: float, budget: float,
          pr_reader: stage_chain_pr.PrReader | None = None,
          step_gate: stage_chain_steps.StepGate | None = None, windows: cw.Windows | None = None,
          cleanup_world: cleanup.CleanupWorld | None = None, runs_reader: deploy.RunReader | None = None,
          rerunner: deploy.Rerunner | None = None) -> int:
    stamp = store.now()
    run = TickRun(adapter, deadline, budget, stamp, pr_reader, step_gate, runs_reader, rerunner)
    try:
        with store.locked(wait=TICK_LOCK_WAIT, name="tick-lock"):  # one tick at a time, even while the state lock is free
            _first_pass(run)
            if run.deferred:
                _apply_polls(run, _read_polls(run))
            _send_reruns(run)
            run_queue(run)
            _close_finished(run)
            _cleanup_merged(run, cleanup_world)
            _memory_record(run)
    except Refusal as exc:
        code = refusal_exit(exc, stamp)
        if run.alert_chains is not False:
            run_alerts(run.alert_chains, stamp, sender)
        run_windows(deadline, stamp, windows)  # also after a refused tick (an unreadable chain file), never after the two below
        return code
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    # the alert round runs after the state lock is released: a slow Discord never holds up user commands or the next tick
    run_alerts(run.alert_chains, stamp, sender)
    run_windows(deadline, stamp, windows)
    return OK


# ----------------------------------------------------------------------------- watchdog and status

def uptime_seconds() -> float | None:
    """Seconds the host has been up (`/proc/uptime`; STAGE_CHAIN_PROC_DIR replaces /proc under the test seams)."""
    try:
        return float((world.proc_dir() / "uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


DEADMAN_FILE = "deadman.json"


def read_deadman() -> dict:
    try:
        data = json.loads((store.state_dir() / DEADMAN_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def set_deadman(data: dict | None) -> None:
    path = store.state_dir() / DEADMAN_FILE
    with contextlib.suppress(OSError):
        if data is None:
            path.unlink(missing_ok=True)
        else:
            store.write_atomic(path, json.dumps(data) + "\n")


def recheck_pause() -> None:
    """Wait DEADMAN_RECHECK seconds (real runs); under the test flag no wait, so tests step the clock instead."""
    if not stage_result.test_mode():
        time.sleep(DEADMAN_RECHECK)


def cmd_deadman(_args: argparse.Namespace, sender: alerts.Sender | None = None) -> int:
    """The watcher's own watchdog (a systemd user timer fires it every 5 minutes; it is independent of cron and of
    the tick). It alerts when a chain is in a non-final state and the heartbeat is over 10 minutes old, and does nothing
    until the host has been up 10 minutes (a catch-up run right after a boot cannot beat the first cron tick). It takes no
    state lock (a stuck tick would hide the very thing it looks for), sends the one alert itself through the same outbox
    and alert script, and tells the user once per stopped period, again after 6 hours. Exit: 0 fine or alerted,
    23 a needed alert was not delivered (the unit then shows as failed)."""
    sender = sender or alerts.RealSender()
    stamp = store.now()
    up = uptime_seconds()
    if up is not None and up < DEADMAN_UPTIME:
        return OK  # just booted: the first cron tick has not had its chance yet
    try:
        chains, bad = store.load_chains()
    except store.StoreError:
        chains, bad = [], [("chains", "unreadable directory")]  # cannot prove nothing is being watched
    watching = bool(bad) or any(c["state"] not in stage_chain.TERMINAL for c in chains)
    beat = store.read_heartbeat()
    stale = beat is None or abs(stamp - beat) > DEADMAN_STALE
    if watching and stale:
        # a catch-up run after a suspend or a long gap can start in the same minute as the cron tick: look again once,
        # after the next tick has had its chance, before telling anyone the watcher stopped
        recheck_pause()
        stamp = store.now()
        beat = store.read_heartbeat()
        stale = beat is None or abs(stamp - beat) > DEADMAN_STALE
    if not watching or not stale:
        if read_deadman():
            set_deadman(None)  # recovered: the next stop is a new episode
        return OK
    episode = beat or 0
    told = read_deadman()
    if told.get("episode") == episode and isinstance(told.get("alerted_at"), int) \
            and 0 <= stamp - told["alerted_at"] < DEADMAN_REPEAT:
        return OK
    since = "has never run" if beat is None else f"last ran {alerts.format_age(stamp - beat)} ago"
    alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": alerts.GLOBAL_STAGE, "urgent": True,
                    "text": f"the chain watcher {since}, so chains are not being watched. "
                            + ("A chain state file cannot be read, and a tick that cannot read it does not count as a "
                               "run: check the tick log in ~/.local/state/hostq first, then crontab -l" if bad else
                               "Check crontab -l and the tick log in ~/.local/state/hostq"),
                    "command": "make host-guard", "episode": f"watcher-stopped@{episode}", "slot": "watcher"},
                   None, stamp)
    events, error = alerts.flush(stamp, chains, bool(bad), sender)
    delivered = any(e.get("event") == "alert-sent" and "global.watcher.needs-you" in e.get("keys", []) for e in events)
    # no state lock here, so no log rotation either (rotation needs the lock)
    store.append_events_quietly(events + [{"ts": stamp, "event": "deadman", "heartbeat": beat, "delivered": delivered}],
                                rotate=False)
    if delivered:
        set_deadman({"episode": episode, "alerted_at": stamp})
        return OK
    if error:
        print(f"stage-chain: {error}", file=sys.stderr)
    return ALERT_FAILED


def masters_flags(stamp: int) -> list[dict]:
    """The masters pass in `status`: a warning only while an unfinished master run exists and the pass has not completed
    for 15 minutes (a host with no run needs no pass). Unreadable run files warn too: their notices cannot be checked."""
    try:
        runs, bad = masters.load_runs()
    except store.StoreError:
        return [{"level": "warn", "text": "the master run directory cannot be read; make chain-ls"}]
    flags = []
    if bad:
        flags.append({"level": "warn", "text": f"{len(bad)} master run file(s) unreadable; make chain-ls"})
    beat = store.read_heartbeat(masters.HEARTBEAT_FILE)
    if masters.heartbeat_stale(runs, beat, stamp):
        last = "never ran" if beat is None else f"last ran {alerts.format_age(max(stamp - beat, 0))} ago"
        flags.append({"level": "warn", "text": f"a master run is waiting and the masters pass {last}; "
                                               "check crontab -l (stage-chain.sh masters) and its log"})
    return flags


def windows_flags(stamp: int, windows: cw.Windows | None = None) -> list[dict]:
    """One warning when the window passes have failed for over 30 minutes with `windows` = 1 while tmux is running (a tmux
    that is down explains itself). Read-only; a missing or unreadable `windows-failing` counts as not failing."""
    try:
        if store.load_config().get("windows") != 1:
            return []
        since = cw.failing_since()
        if since is None or stamp - since <= cw.FAILING_WARN_AFTER:
            return []
        if not (windows or cw.RealWindows()).alive():
            return []
    except Exception:  # noqa: BLE001 - a status line must never fail the status
        return []
    return [{"level": "warn", "text": f"stage-chain plan windows have failed for {alerts.format_age(stamp - since)} "
                                      "while tmux is running; see window-error in the events log"}]


def status_report(stamp: int | None = None, windows: cw.Windows | None = None) -> dict:
    """What `make doctor` and `make host-health` show: watcher age, mode, OFF, parked and shadow chains, undelivered
    alerts, each as a level (warn|info) plus a line. Read-only, no lock."""
    stamp = store.now() if stamp is None else stamp
    flags: list[dict] = []
    beat = store.read_heartbeat()
    try:
        chains, bad = store.load_chains()
    except store.StoreError:
        chains, bad = [], [("chains", "unreadable directory")]
    watching = [c for c in chains if c["state"] not in stage_chain.TERMINAL]
    up = uptime_seconds()
    booting = up is not None and up < DEADMAN_UPTIME
    age = None if beat is None else stamp - beat
    mode, off = store.read_mode(), store.read_off()
    parked = [c for c in chains if c["state"] == "parked"]
    shadow = [c for c in watching if c.get("shadow")]
    undelivered, failing = 0, 0
    try:
        for entry in alerts.outbox_dir().iterdir():
            if entry.name.endswith(".json") and entry.name != "meta.json":
                item = alerts.read_item(entry.name[:-5])
                if item is not None and item["delivered_at"] is None:
                    undelivered += 1
        meta = json.loads((alerts.outbox_dir() / "meta.json").read_text())
        failing = int(meta.get("failures", {}).get("count", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if age is None:
        if watching and not booting:
            flags.append({"level": "warn", "text": "stage-chain watcher has never run but a chain is waiting; make host-guard"})
        else:
            flags.append({"level": "info", "text": "stage-chain watcher has not run yet"})
    elif age > DEADMAN_STALE and not booting:
        flags.append({"level": "warn", "text": f"stage-chain watcher last ran {alerts.format_age(age)} ago; "
                                               "check crontab -l (make host-guard) and the tick log"})
    else:
        flags.append({"level": "info", "text": f"stage-chain watcher ran {alerts.format_age(max(age, 0))} ago"})
    flags.append({"level": "info", "text": f"stage-chain mode {mode}"})
    if listing_failures() >= 2 and watching:
        flags.append({"level": "warn", "text": f"stage-chain could not list sessions for {listing_failures()} ticks in a row; "
                                               "run stage-chain.sh env-names"})
    if off is not False:
        what = "stage-chain OFF is set" if off else "stage-chain OFF cannot be checked"
        flags.append({"level": "warn", "text": f"{what}: nothing launches until make chain-on"})
    if parked:
        flags.append({"level": "warn", "text": f"{len(parked)} stage-chain chain(s) parked after 48 h with no answer; make chain-ls"})
    if shadow:
        flags.append({"level": "info", "text": f"{len(shadow)} shadow chain(s) (observe mode: nothing is launched for them)"})
    if bad:
        flags.append({"level": "warn", "text": f"{len(bad)} stage-chain state file(s) unreadable; nothing launches"})
    for chain in chains:  # info only: a removal that waits or was given up never changes the exit code
        flags += [{"level": "info", "text": f"{chain['chain_id']} {line}"} for line in cleanup_lines(chain)]
    flags += masters_flags(stamp)
    flags += windows_flags(stamp, windows)
    config = store.load_config()
    refused = config_refused_line(config)
    if refused:
        flags.insert(0, {"level": "warn", "text": refused})
    if undelivered or failing:
        flags.append({"level": "warn", "text": f"{undelivered} stage-chain alert(s) not delivered yet"
                                               + (f", {failing} failed send(s) in a row; check the webhook file" if failing else "")})
    return {"heartbeat_age": age, "mode": mode, "off": off, "chains": len(watching), "parked": len(parked),
            "shadow": len(shadow), "undelivered": undelivered, "flags": flags,
            "config_valid": refused is None, "config_problem": config.get("problem") if refused else None}


def cmd_status(args: argparse.Namespace) -> int:
    report = status_report()
    if args.json:
        say(json.dumps(report))
    else:
        for flag in report["flags"]:
            say(f"{flag['level']:<5} {flag['text']}")
    return DENIED if any(f["level"] == "warn" for f in report["flags"]) else OK


def cmd_memory(args: argparse.Namespace) -> int:
    """Print the claude.slice memory figures of the last N hours (default 24), grouped by active chains."""
    say(stage_chain_memory.report(args.hours, store.now()))
    return OK


def cmd_window_open(args: argparse.Namespace, win: cw.Windows | None = None) -> int:
    """Open (or adopt) the tmux window of the plan or master run REF names, or the overview (`plans`), now. A user
    command: refused inside a chain session (15); an explicit request, so it ignores OFF and observe mode but needs the
    config key `windows` to be 1. Exit 21: nothing opened, with one plain line saying why."""
    try:
        require_user()
    except Refusal as exc:
        return fail(exc.code, str(exc))
    ok, message = cw.open_now(args.ref, win)
    if not ok:
        return fail(NOTHING, message)
    say(message)
    return OK


def cmd_env_names(_args: argparse.Namespace) -> int:
    """The NAMES (never values) of the environment a launch would give `claude`, marked where each came from, so the
    environment of a cron launch can be compared with a normal session. Exit 20 when it cannot be built."""
    try:
        env, facts = stage_chain_sessions.build_session_env()
    except stage_chain_sessions.LoginEnvError as exc:
        return fail(REFUSED, f"the launch environment cannot be built, so nothing would launch: {stage_result.mask(str(exc))[:200]}")
    login = set(facts["login_names"])
    for name in sorted(env):
        say(f"{name} {'login' if name in login else 'caller-or-default'}")
    say(f"variables={facts['variables']} from_login={facts['from_login']} shell={facts['shell']} dur={facts['seconds']}s")
    return OK


# ----------------------------------------------------------------------------- test alert

def cmd_test_alert(_args: argparse.Namespace, sender: alerts.Sender | None = None) -> int:
    """Send one test message through the alert script; `alert-proof` is written only after delivery succeeded (that file
    is what lets `start` run). Takes no lock: it changes nothing but that one file."""
    sender = sender or alerts.RealSender()
    try:
        require_user()
    except Refusal as exc:
        return fail(exc.code, str(exc))
    stamp = store.now()
    ok, error = sender.send("stage-chain test alert. If you can read this, chain alerts reach you.")
    if not ok:
        store.append_events_quietly([{"ts": stamp, "event": "test-alert", "delivered": False, "error": alerts.clean(error, 160)}])
        return fail(ALERT_FAILED, f"the test alert was not delivered ({alerts.clean(error, 160)}); alert-proof not written")
    try:
        store.write_alert_proof(stamp)
    except OSError as exc:
        return fail(BAD_STATE, f"the test alert was delivered but alert-proof could not be written: {type(exc).__name__}")
    store.append_events_quietly([{"ts": stamp, "event": "test-alert", "delivered": True}])
    say("test alert delivered; alert-proof written (chain-start accepts it for 30 days)")
    return OK


# ----------------------------------------------------------------------------- off, on, mode, live, observe

def cmd_off(args: argparse.Namespace, adapter: stage_chain_sessions.Sessions | None = None) -> int:
    try:
        store.create_off(f"pid {os.getpid()}")
    except OSError as exc:
        return fail(BAD_STATE, f"cannot create OFF: {exc}")
    with contextlib.suppress(OSError):  # lockless: no rotation; a logging failure never blocks the switch
        store.append_events([{"ts": store.now(), "event": "off", "by": f"pid {os.getpid()}"}], rotate=False)
    say("OFF created: nothing will launch, resume or park until make chain-on")
    if not args.stop:
        return OK
    adapter = adapter or stage_chain_sessions.RealSessions()
    try:
        # A launch in flight holds the lock until it has saved its id (up to the launch timeout): wait for it, so its
        # session is named before we stop.
        with store.locked(wait=stage_chain_sessions.LAUNCH_TIMEOUT + 10):
            chains = load_all(lenient=True)
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, f"OFF is set, but sessions were NOT stopped: {exc}")
    except Refusal as exc:
        return fail(exc.code, str(exc))
    owned = [c for c in chains if c.get("state") not in ("finished",)]  # a cancelled chain's session is still ours
    ids = [s.get("session_id") or s.get("short_id") for c in owned for s in c["sessions"]
           if s.get("session_id") or s.get("short_id")]
    ids += [c["intent"]["short_id"] for c in owned if isinstance(c.get("intent"), dict)
            and isinstance(c["intent"].get("short_id"), str)]  # launched but not yet confirmed: still ours
    for c in owned:
        intent = c.get("intent")
        if isinstance(intent, dict) and not intent.get("short_id") and intent.get("phase") in ("launching", "launched"):
            say(f"warning: chain {c['chain_id']} has a launch whose session id was never saved; a session may be "
                "running that cannot be named (check claude agents)")
    ids = list(dict.fromkeys(i for i in ids if isinstance(i, str)))  # one stop per session, in the order the chains name them
    failures = []
    for session_id in ids:  # every session gets its stop; one failure must not leave the rest running
        try:
            adapter.stop(session_id)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{session_id}: {type(exc).__name__}: {exc}")
    if failures:
        return fail(REFUSED, f"OFF is set, but {len(failures)} of {len(ids)} session(s) were NOT stopped: "
                    + "; ".join(failures))
    return OK


def cmd_on(_args: argparse.Namespace) -> int:
    try:
        with store.locked():
            require_user()
            store.clear_off()
            store.append_events([{"ts": store.now(), "event": "on"}])
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except OSError as exc:
        return fail(BAD_STATE, f"cannot clear OFF: {exc}")
    say("OFF cleared")
    return OK


def cmd_mode(_args: argparse.Namespace) -> int:
    say(store.read_mode())
    return OK


def cmd_live(args: argparse.Namespace) -> int:
    try:
        with store.locked():
            require_user()
            chains = load_all()
            shadows = [c for c in chains if c["shadow"] and c["state"] not in stage_chain.TERMINAL]
            for chain in shadows:
                last = chain["would_launch"][-1] if chain["would_launch"] else "-"
                say(f"shadow chain {chain['chain_id']} {chain['repo']}/{chain['plan']} state={chain['state']} "
                    f"last would-launch={last}")
            if not args.confirm:
                say("nothing changed: pass --confirm (make chain-live CONFIRM=1) to go live")
                return NEEDS_CONFIRM
            stamp = store.now()
            events = []
            for chain in shadows:
                converted = stage_chain.convert_shadow_chain(chain, stamp)
                if converted is not None:
                    store.save_chain(converted)
                    events.append({"ts": stamp, "chain": chain["chain_id"], "event": "shadow-converted"})
            store.write_mode("live")
            store.append_events(events + [{"ts": stamp, "event": "mode", "mode": "live"}])
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except (store.StoreError, OSError) as exc:
        return fail(BAD_STATE, str(exc))
    say(f"mode is live; {len(shadows)} shadow chain(s) now need a resume (make chain-resume PLAN=<repo>/<plan>, "
        "one per chain; make chain-ls lists them). Nothing was launched.")
    return OK


def cmd_observe(_args: argparse.Namespace) -> int:
    try:
        with store.locked():
            require_user()
            store.write_mode("observe")
            store.append_events([{"ts": store.now(), "event": "mode", "mode": "observe"}])
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except (store.StoreError, OSError) as exc:
        return fail(BAD_STATE, str(exc))
    say("mode is observe: nothing will launch, resume or stop")
    return OK


# ----------------------------------------------------------------------------- policy

def deny_policy(session: str, why: str) -> int:
    """Exit 1 (the same code for every denial). A session that belongs to a chain (any state) or cannot be checked
    also says so on stderr, so a skill can tell "the chain withdrew its authority or the check failed" from "this is
    the user's own session" (silent): the first must fail closed, the second is never stopped or asked."""
    try:
        owned = not session or store.chain_owns_session(session)  # no session id: ownership cannot be proven either way
    except store.StoreError:
        owned = True
    if owned:
        print(f"stage-chain: policy denied for a chain session ({why}); its authority is withdrawn or unreadable",
              file=sys.stderr)
    return DENIED


def step_grants(chain: dict, entry: dict) -> dict:
    """What only the newest plan-creator session of a master step's chain may do: make the step's worktree and issue.
    Computed from the live chain at policy time and never stored in `authorizations`; nothing for any other stage,
    an older session, a chain without a usable step parent, or a chain that has moved past plan-creator."""
    parent = chain.get("parent")
    if entry.get("stage") != stage_chain.FIRST_STAGE or chain.get("from_stage") != stage_chain.FIRST_STAGE \
            or chain.get("link") != stage_chain.FIRST_STAGE or stage_chain.parent_problems(parent, False):
        return {}
    newest = [e for e in chain["sessions"] if e.get("stage") == stage_chain.FIRST_STAGE][-1:]
    if not newest or newest[0] is not entry:
        return {}
    return {"create_step_worktree": True, "create_step_issue": True,
            "parent": {key: parent[key] for key in ("master_repo", "master", "step")}}



def plan_grants(chain: dict, entry: dict) -> dict:
    """What only the newest plan-creator session of a standalone request chain may do: make its plan's own branch and
    worktree. Computed from the live chain at policy time; fails closed (`false`/`null`) in every other case, and a
    master step's chain keeps its own `create_step_worktree` grant."""
    denied = {"create_plan_worktree": False, "plan_branch_prefix": None}
    first = stage_chain.FIRST_STAGE
    if chain.get("shadow") is not False or chain.get("request") is None or chain.get("parent") is not None \
            or entry.get("stage") != first or chain.get("from_stage") != first or chain.get("link") != first:
        return denied
    sessions = chain.get("sessions")
    newest = [e for e in sessions if isinstance(e, dict) and e.get("stage") == first][-1:] \
        if isinstance(sessions, list) else []
    if not newest or newest[0] is not entry:
        return denied
    return {"create_plan_worktree": True,
            "plan_branch_prefix": "stronghold/" if chain.get("repo") == "stronghold" else None}


def choice_grants(chain: dict, entry: dict) -> dict:
    """`technical_choices` is "claude" only for the chain's newest plan-creator, plan-reviewer, run-plan or git-push session of an
    active, non-shadow chain (a superseded session of the stage is not granted); every other case is "user" (the session
    asks as today)."""
    claude = chain.get("shadow") is False and store.is_active(chain) and entry.get("stage") in CHOICE_STAGES
    if claude:
        sessions = chain.get("sessions")
        same_stage = []
        if isinstance(sessions, list):
            same_stage = [e for e in sessions if isinstance(e, dict) and e.get("stage") == entry["stage"]]
        claude = bool(same_stage) and same_stage[-1] is entry
    return {"technical_choices": "claude" if claude else "user"}


def push_grants(chain: dict, entry: dict) -> dict:
    """The commit whose screenshots the user approved, for the chain's `/git-push` session only."""
    head = chain.get("ui_approved_head")
    if entry.get("stage") != "git-push" or not isinstance(head, str) or not stage_result.SHA_RE.match(head):
        return {}
    return {"ui_approved_head": head}


def attach_user_turn(obs: dict, chain: dict, adapter: stage_chain_sessions.Sessions) -> None:
    """`obs["user_turn"]` for a stopped chain whose own stage session is busy again: the time of the user's newest typed
    prompt or AskUserQuestion answer there after the stop's record (None when there is none or it cannot be told). Reads the
    conversation file only when every cheap condition of `stage_chain.return_candidate` already holds."""
    if not stage_chain.return_candidate(chain):
        return
    session = obs.get("session")
    stage = chain["link"]
    sid = stage_chain.stage_session(chain, stage)
    verdict = obs.get("records", {}).get(stage)
    rec = verdict.get("record") if isinstance(verdict, dict) and verdict.get("status") == "not-continuing" else None
    if sid is None or not isinstance(session, dict) or session.get("kind") != "busy" or not isinstance(rec, dict) \
            or rec.get("session_id") != sid or not stage_chain.is_int(rec.get("written_at")) \
            or not isinstance(rec.get("record_id"), str):
        return
    try:
        at = adapter.user_turn_at(sid, rec["written_at"])
    except Exception:  # noqa: BLE001 - an unreadable conversation is "no user turn"
        at = None
    obs["user_turn"] = {"session_id": sid, "record_id": rec["record_id"], "at": at if stage_chain.is_int(at) else None}


def settle_stop_for_policy(chain_id: str, session: str, adapter: stage_chain_sessions.Sessions | None) -> dict | None:
    """The chain saved as `running` when the session asking for its policy is the stopped chain's own stage session and the
    user has answered in it (the same `stage_chain.user_return` the tick uses); None otherwise. Under the store lock; any
    failure to read or save is a denial, never a grant."""
    adapter = adapter or stage_chain_sessions.RealSessions()
    try:
        with store.locked():
            chains = load_all()
            chain = next((c for c in chains if c["chain_id"] == chain_id), None)
            if chain is None or not stage_chain.return_candidate(chain) \
                    or stage_chain.stage_session(chain, chain["link"]) != session:
                return None
            stamp = store.now()
            listing = safe_list(adapter)
            obs = build_observations(chain, chains, stamp, listing=listing)
            obs["session"], _watch = session_observation(chain, listing, stamp, world.boot_id())
            attach_user_turn(obs, chain, adapter)
            decision = stage_chain.user_return(chain, obs, stamp, store.load_config())
            if decision is None or decision.chain is None:
                return None
            store.save_chain(decision.chain)
            store.append_events(decision.events)
            return decision.chain
    except (Refusal, store.StoreError, OSError):
        return None


def one_pr_grants(chain: dict) -> dict:
    """The plan's `one_pr` key as policy output, read from the live plan each call. Absent, or a plan not found yet
    (plan-creator asks before the file exists), adds nothing; invalid, ambiguous or unreadable adds `one_pr_error`."""
    try:
        path = stage_result.find_plan(chain["repo"], chain["plan"])
        if path is None:
            return {}
        one_pr = plan_parse.one_pr(plan_parse.parse_plan(path))
    except Exception as exc:  # noqa: BLE001 - fail closed: an unreadable plan reports an error, never "absent"
        return {"one_pr_error": " ".join(f"one_pr could not be read: {exc}"[:200].split())}
    if one_pr.state == "valid":
        return {"one_pr": one_pr.reason}
    if one_pr.state == "invalid":
        return {"one_pr_error": one_pr.error}
    return {}


def cmd_policy(args: argparse.Namespace, adapter: stage_chain_sessions.Sessions | None = None) -> int:
    """Exit 0 and the saved authorizations only for a session this plan's active chain launched or resumed. A stopped chain
    grants nothing, except to its own stage session after the user answered in it: that returns the chain to running first."""
    session = args.session if args.session is not None else os.environ.get(SESSION_ENV, "")
    try:
        bucket, name = stage_result.split_plan_arg(args.plan)
        if not session:
            return deny_policy(session, "no session id")
        chains = load_all()
    except stage_result.Usage:
        return deny_policy(session, "bad plan argument")
    except Refusal:
        return deny_policy(session, "chain state unreadable")
    if store.read_off() is not False:
        return deny_policy(session, "kill switch set or unreadable")  # it also withdraws sessions already running
    for chain in chains:
        if (chain["repo"], chain["plan"]) == (bucket, name) and store.is_active(chain) \
                and stage_chain.return_candidate(chain) and stage_chain.stage_session(chain, chain["link"]) == session:
            chain = settle_stop_for_policy(chain["chain_id"], session, adapter) or chain  # still stopped: denied below
        if (chain["repo"], chain["plan"]) != (bucket, name) or not store.is_active(chain) \
                or chain["state"] in ("needs-user", "blocked", "parked"):
            continue
        for entry in chain["sessions"]:
            if entry.get("session_id") == session:
                if entry.get("stage") == "pr-review-fixer" and (
                        entry is not chain["sessions"][-1] or chain["state"] not in FIXER_POLICY_STATES):
                    continue  # an earlier round's session, or one that outlived its round: never granted again
                say(json.dumps({**chain["authorizations"], **step_grants(chain, entry), **plan_grants(chain, entry),
                                **choice_grants(chain, entry), **push_grants(chain, entry),
                                **one_pr_grants(chain),
                                "chain_id": chain["chain_id"], "plan": f"{bucket}/{name}",
                                "stage": entry.get("stage"), "round": chain["round"]}, sort_keys=True))
                return OK
    return deny_policy(session, "no active chain grants this plan to this session")


# ----------------------------------------------------------------------------- main

# ----------------------------------------------------------------------------- the start queue (user commands)

def queue_loaded() -> dict:
    """The saved queue for a change, or the damaged refusal (a damaged file is never written over, only repaired)."""
    found, damaged = store.read_queue()
    if damaged or found is None:
        raise Refusal(BAD_STATE, qdoc.DAMAGED_TEXT)
    return found


def queue_inputs() -> tuple[list[dict], list[dict], list[str]]:
    """(chains, runs, the names that could not be read) for `queue_view` and `queue_hold`: lenient loads, so an
    unreadable chain or run file or folder holds the queue and is named instead of raising."""
    unreadable: list[str] = []
    chains: list[dict] = []
    runs: list[dict] = []
    try:
        chains, bad = store.load_chains()
        unreadable += [name for name, _why in bad]
    except store.StoreError as exc:
        unreadable.append(str(exc))
    try:
        runs, bad = masters.load_runs()
        unreadable += [name for name, _why in bad]
    except store.StoreError as exc:
        unreadable.append(str(exc))
    return chains, runs, unreadable


def queue_screen_view() -> dict:
    """`queue_view` for `list`: lenient loads (an unreadable chain or run file holds the queue and is named), no lock."""
    chains, runs, unreadable = queue_inputs()
    return squeue.saved_queue_view(chains, runs, unreadable, store.now())


def queue_list(args: argparse.Namespace) -> int:
    view = queue_screen_view()
    if args.json:
        say(json.dumps(view, indent=2, sort_keys=True))
    else:
        for line in qedit.list_lines(view):
            say(line)
    return OK


def running_work(plan: str, chains: list[dict], runs: list[dict]) -> str | None:
    """Names the active chain or unfinished master run of a plan, or None."""
    bucket, name = stage_result.split_plan_arg(plan)
    for run in runs:
        if (run["repo"], run["plan"]) == (bucket, name) and masters.is_unfinished(run):
            return f"master run {run['master_id']} ({run['state']})"
    for chain in chains:
        if (chain["repo"], chain["plan"]) == (bucket, name) and store.is_active(chain):
            return f"chain {chain['chain_id']} ({chain['state']})"
    return None


def queue_plan_kind(ref: str, found: tuple[Path, object], from_stage: str | None) -> str:
    """`plan` or `master` for a plan file, the way `start` tells them apart; an orchestrator or legacy master is refused."""
    path, parsed = found
    reason = plan_parse.reconcile_skip_reason(parsed, path)
    if reason == "not-master":
        return "plan"
    if reason in MASTER_REFUSED:
        raise Refusal(USAGE, f"{ref} is not queued as a master run: {MASTER_REFUSED[reason]}")
    if from_stage is not None:
        raise Refusal(USAGE, f"--from is not accepted for a master plan ({ref}): its steps start where they belong")
    return "master"


def queue_after_entries(plan: str, names: list[str], doc: dict, chains: list[dict], runs: list[dict]) -> list[tuple[str, str]]:
    """(kind, plan) for each `--after` name, or the refusal naming the first that could never read finished."""
    reader = squeue.RealPlanReader()
    found_after: list[tuple[str, str]] = []
    for ref in names:
        try:
            stage_result.split_plan_arg(ref)
        except stage_result.Usage as exc:
            raise Refusal(USAGE, f"--after {ref}: {exc}") from exc
        if ref == plan:
            raise Refusal(USAGE, f"--after {ref}: an entry cannot wait for itself")
        queued = next((e for e in doc["entries"] if e["plan"] == ref), None)
        if queued is not None:
            found_after.append((queued["kind"], ref))
            continue
        opened = open_plan(ref, completed_ok=True)
        if isinstance(opened, str):
            raise Refusal(NO_PLAN, f"--after {ref}: {opened}")
        kind = queue_plan_kind(ref, opened, None)
        if opened[0].parent.parent.name == "completed" and running_work(ref, chains, runs) is None \
                and squeue.dependency_state({"kind": kind, "plan": ref}, chains, runs, reader)[0] != squeue.FINISHED:
            raise Refusal(USAGE, f"--after {ref}: it is under completed/ and nothing proves it merged, so it could never read "
                                 "finished; queue it (or its follow-up stage) or wait for the merge")
        found_after.append((kind, ref))
    return found_after


def queue_add_refusals(args: argparse.Namespace, doc: dict) -> tuple[str, str | None, str | None]:
    """(kind, start stage, request) of an entry to add, after the checks that need no saved chain state."""
    try:
        stage_result.split_plan_arg(args.plan)
    except stage_result.Usage as exc:
        raise Refusal(USAGE, str(exc)) from exc
    if not qdoc.PLAN_REF.match(args.plan):
        raise Refusal(USAGE, f"{args.plan} is not a plain <bucket>/<name>")
    from_stage, request = args.from_stage, args.request
    if request is not None:
        if from_stage not in (None, stage_chain.FIRST_STAGE):
            raise Refusal(USAGE, f"--request goes only with a start at plan-creator, not --from {from_stage}")
        from_stage = stage_chain.FIRST_STAGE
        plan_request_checks(args.plan, request)
        if not Path(request).is_file():
            raise Refusal(USAGE, f"--request: {request} does not exist")
    elif from_stage == stage_chain.FIRST_STAGE:
        raise Refusal(USAGE, "--from plan-creator needs --request <file>: without one the entry could never start")
    elif from_stage is not None and from_stage not in stage_chain.START_STAGES:
        raise Refusal(USAGE, f"--from must be one of {', '.join(stage_chain.START_STAGES)}")
    queued = next((e for e in doc["entries"] if e["plan"] == args.plan), None)
    if queued is not None:
        raise Refusal(USAGE, f"{args.plan} is already queued as {queued['id']}")
    if request is not None:
        return "plan", from_stage, request
    opened = open_plan(args.plan, completed_ok=from_stage in ("git-push", "split-pr"))
    if isinstance(opened, str):
        raise Refusal(NO_PLAN, opened)
    return queue_plan_kind(args.plan, opened, from_stage), from_stage, None


def queue_add(args: argparse.Namespace, doc: dict, stamp: int) -> tuple[list[str], dict | None]:
    """`queue add`: every refusal is one line and leaves the queue unchanged. No capacity or start check runs here; the
    tick runs those at start time."""
    kind, from_stage, request = queue_add_refusals(args, doc)
    chains, runs = load_all(), load_runs_strict()
    busy = running_work(args.plan, chains, runs)
    if busy is not None:
        raise Refusal(ACTIVE_CHAIN, f"{args.plan} already has {busy}: queue a follow-up stage only after it ends")
    names = list(dict.fromkeys(n.strip() for n in (args.after or "").split(",") if n.strip()))
    after = queue_after_entries(args.plan, names, doc, chains, runs)
    hold = qedit.check_reason(args.hold, "--hold") if args.hold is not None else None
    loop = qedit.cycle_through(doc, args.plan, [p for _kind, p in after])
    if loop is not None:
        raise Refusal(USAGE, f"--after would make a loop among queued entries: {loop}")
    entry = qedit.new_entry(qdoc.new_entry_id(stamp), kind, args.plan, from_stage, request, after, hold, stamp)
    position = qedit.insert(doc, entry, args.at)
    held = f"; held by you: {hold}" if hold else ""
    return ([f"queued {entry['id']} for {args.plan} at position {position} of {len(doc['entries'])}{held}"],
            {"event": "queue-add", "id": entry["id"], "plan": args.plan, "at": position})


def queue_remove(args: argparse.Namespace, doc: dict, stamp: int) -> tuple[list[str], dict | None]:
    entry = doc["entries"].pop(qedit.find(doc, args.id))
    lines = [f"removed {entry['id']} ({entry['plan']}); {len(doc['entries'])} left in the queue"]
    for waiting in qedit.dependents(doc, entry["plan"]):
        lines.append(f"{waiting['id']} ({waiting['plan']}) still waits for {entry['plan']}: it waits on that plan's own "
                     f"state until you act (make chain-queue-rm ID={waiting['id']} drops it)")
    return lines, {"event": "queue-remove", "id": entry["id"], "plan": entry["plan"]}


def queue_move(args: argparse.Namespace, doc: dict, stamp: int) -> tuple[list[str], dict | None]:
    entry, position = qedit.move(doc, args.id, args.position)
    return ([f"moved {entry['id']} ({entry['plan']}) to position {position} of {len(doc['entries'])}"],
            {"event": "queue-move", "id": entry["id"], "plan": entry["plan"], "at": position})


def queue_hold_entry(args: argparse.Namespace, doc: dict, stamp: int) -> tuple[list[str], dict | None]:
    reason = qedit.check_reason(args.reason, "the hold reason")
    entry = doc["entries"][qedit.find(doc, args.id)]
    entry["hold"] = reason
    return ([f"held {entry['id']} ({entry['plan']}): {reason}"],
            {"event": "queue-hold", "id": entry["id"], "plan": entry["plan"], "reason": reason})


def queue_release(args: argparse.Namespace, doc: dict, stamp: int) -> tuple[list[str], dict | None]:
    entry = doc["entries"][qedit.find(doc, args.id)]
    changes = qedit.released(entry)
    line = qedit.release(entry)
    return [line], ({"event": "queue-release", "id": entry["id"], "plan": entry["plan"]} if changes else None)


def queue_repair(stamp: int) -> tuple[list[str], dict | None]:
    """Move a damaged `queue.json` aside (kept, never deleted) and start an empty queue. A healthy file is refused."""
    _found, damaged = store.read_queue()
    if not damaged:
        raise Refusal(USAGE, "queue.json is not damaged: repair would lose its entries, so nothing changed")
    path = store.queue_path()
    kept = path.with_name(f"{path.name}.corrupt-{stamp}")
    extra = 1
    while kept.exists():
        extra += 1
        kept = path.with_name(f"{path.name}.corrupt-{stamp}-{extra}")
    try:
        os.replace(path, kept)
    except OSError as exc:
        raise Refusal(BAD_STATE, f"could not move {path} aside: {type(exc).__name__}") from exc
    store.write_queue(qdoc.empty_doc())
    return ([f"the damaged queue is kept at {kept}; the queue is now empty and its entries must be added again"],
            {"event": "queue-repair", "kept": kept.name})


QUEUE_CHANGES = {"add": queue_add, "remove": queue_remove, "move": queue_move, "hold": queue_hold_entry,
                 "release": queue_release}


def cmd_queue(args: argparse.Namespace) -> int:
    """`queue list|add|remove|move|hold|release|repair`. `list` reads only. Every change is the user's (exit 15 for a chained
    session), runs under the state lock on a copy of the queue that is saved only when the command succeeds, and appends
    one `queue-*` event."""
    sub = args.queue_cmd
    try:
        if sub == "list":
            return queue_list(args)
        require_user()
        with store.locked():
            stamp = store.now()
            if sub == "repair":
                lines, event = queue_repair(stamp)
            else:
                work = copy.deepcopy(queue_loaded())
                lines, event = QUEUE_CHANGES[sub](args, work, stamp)
                if event is not None:
                    store.write_queue(work)
            if event is not None:
                store.append_events([{"ts": stamp, **event}])
    except Refusal as exc:
        return fail(exc.code, str(exc))
    except qedit.EditRefused as exc:
        return fail(USAGE, str(exc))
    except store.LockBusy as exc:
        return fail(LOCK_BUSY, str(exc))
    except store.StoreError as exc:
        return fail(BAD_STATE, str(exc))
    for line in lines:
        say(line)
    return OK


def positive_hours(text: str) -> int:
    if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= 8760:
        raise argparse.ArgumentTypeError("hours must be a whole number from 1 to 8760")
    return int(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stage-chain.sh")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("plan")
    start.add_argument("--from", dest="from_stage", default=None, help=f"default {DEFAULT_FROM}; refused for a master plan")
    how = start.add_mutually_exclusive_group()
    how.add_argument("--check", action="store_true")
    how.add_argument("--practice", action="store_true", help="start a shadow chain only; refused when mode is live")
    plan_cmd = sub.add_parser("plan")
    plan_cmd.add_argument("plan")
    plan_cmd.add_argument("--request", required=True)
    plan_cmd.add_argument("--check", action="store_true")
    listing = sub.add_parser("ls")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--masters", action="store_true", help="master runs only (with --json: the array of runs)")
    for name in ("show", "cancel", "resume"):
        sub.add_parser(name).add_argument("ref")
    sub.choices["resume"].add_argument("--confirm", action="store_true")
    leave = sub.add_parser("leave")
    leave.add_argument("ref")
    leave.add_argument("--reason", default=None, help="one line (1 to 200 characters) written beside each item left")
    sub.add_parser("after-merge").add_argument("plan")
    void_cmd = sub.add_parser("void-split")
    void_cmd.add_argument("plan")
    void_cmd.add_argument("--in-session", action="store_true")
    off = sub.add_parser("off")
    off.add_argument("--stop", action="store_true")
    sub.add_parser("on")
    sub.add_parser("mode")
    live = sub.add_parser("live")
    live.add_argument("--confirm", action="store_true")
    sub.add_parser("observe")
    sub.add_parser("tick")
    sub.add_parser("deadman")
    sub.add_parser("env-names")
    sub.add_parser("window-open").add_argument("ref")
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    memory = sub.add_parser("memory")
    memory.add_argument("--hours", type=positive_hours, default=24, help="look-back window, 1 to 8760 hours")
    sub.add_parser("test-alert")
    policy = sub.add_parser("policy")
    policy.add_argument("plan")
    policy.add_argument("--session")
    add_queue_parser(sub)
    return parser


def add_queue_parser(sub: argparse._SubParsersAction) -> None:
    queue = sub.add_parser("queue")
    steps = queue.add_subparsers(dest="queue_cmd", required=True)
    steps.add_parser("list").add_argument("--json", action="store_true")
    add = steps.add_parser("add")
    add.add_argument("plan")
    add.add_argument("--from", dest="from_stage", default=None)
    add.add_argument("--request", default=None)
    add.add_argument("--after", default=None, help="comma-separated plans this entry waits for")
    add.add_argument("--hold", default=None)
    add.add_argument("--at", type=int, default=None)
    steps.add_parser("remove").add_argument("id")
    move = steps.add_parser("move")
    move.add_argument("id")
    move.add_argument("position", type=int)
    hold = steps.add_parser("hold")
    hold.add_argument("id")
    hold.add_argument("reason")
    steps.add_parser("release").add_argument("id")
    steps.add_parser("repair")


COMMANDS = {"start": cmd_start, "plan": cmd_plan, "ls": cmd_ls, "show": cmd_show, "cancel": cmd_cancel, "resume": cmd_resume,
            "leave": cmd_leave, "after-merge": cmd_after_merge, "void-split": cmd_void_split,
            "off": cmd_off, "on": cmd_on, "mode": cmd_mode, "live": cmd_live, "observe": cmd_observe,
            "policy": cmd_policy, "tick": cmd_tick, "test-alert": cmd_test_alert, "deadman": cmd_deadman,
            "status": cmd_status, "memory": cmd_memory, "env-names": cmd_env_names, "window-open": cmd_window_open,
            "queue": cmd_queue}


def main(argv: list[str]) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return USAGE if exc.code else OK
    try:
        return COMMANDS[args.command](args)
    except Exception as exc:  # noqa: BLE001 - a crash must not read as a success or as a policy grant
        print(f"stage-chain: internal error: {stage_result.mask(f'{type(exc).__name__}: {exc}')[:300]}", file=sys.stderr)
        return DENIED if args.command == "policy" else BAD_STATE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
