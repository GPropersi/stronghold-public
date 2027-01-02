#!/usr/bin/env python3
"""A master run: the rules that decide what a master plan does next, and its saved file (stdlib only).

A master run walks one master plan step by step. It never launches a session: it only asks for the next step's
chain to be created (an `action`), waits for it, and follows the master. This module has two halves.

Rules (pure, no disk, clock, network or process): `new_run`, `run_problems`, `step(run, view, now)`,
`resume_run`, and the lookups `chains_for_run` / `active_chain_by_name`. `step` returns `(new run, actions)` and never
changes its arguments. Everything it learns comes in through `view`, which the masters pass builds on every pass:

    off              False when the kill switch is clear; True or None (unreadable) means nothing happens at all
    mode             "live" or another mode (another mode, and a practice run, create and reconcile nothing)
    steps            every step of the parsed master (lettered steps included), each a dict:
                     label, title, branch, sub_plan (the linked plan's file stem or None), sub_started (bool),
                     sub_reviewed (bool, a current `ready` review exists), rank (plan_deps rank; MOVED_RANK for
                     moved), state (resolver `ready`|`waiting`|`broken`, None when the resolver cannot see it),
                     status (the status word), reasons (broken reasons), waits (unmet dependencies, each a dict:
                     kind `after`|`step`|`event`|`record`, text, command; `record` is a step already merged that
                     still needs a `deployed` or `live-checked` record)
    chains           every chain of the store, as dicts (a chain file that cannot be read is `bad_chains`)
    bad_chains       how many chain files could not be read (any: nothing is created)
    plan_exists      `<bucket>/<stem>` of every plan of the store (for the "name taken" check)
    repo_buckets     repo directory -> its `Plans bucket` seam value; master_dir: the master's repo directory
    default_branches optional list of branch names that mean "the default branch" (default main, master)
    alerts_proven    bool; refusals: step label (or "review") -> {code, text, chain_id?} from start_checks
    new_chain_id     an id the pass reserved for a chain created in this call (no id, no create-chain)
    reconcile_result / sync_result   the outcome of the call an earlier `step` asked for, applied once

Actions: `create-chain`, `reconcile`, `sync`, `notice`, `event`. A view that is not understood changes nothing and
creates nothing (fail closed). Silence is never consent: nothing here answers, approves or merges.

Store: `masters/<id>.json` under the stage-chain state directory, written with the store's atomic writer. A file that
cannot be read is reported by `load_runs`, never read as "no runs".
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import plan_deps  # noqa: E402
import stage_chain  # noqa: E402
import stage_chain_store  # noqa: E402
import stage_result  # noqa: E402
from plan_lifecycle import STEP_REPO_RE  # noqa: E402

SCHEMA = 1
STATES = ("reviewing", "step", "idle", "needs-user", "finished", "cancelled")
TERMINAL = ("finished", "cancelled")
MASTER_FILE = re.compile(stage_chain.MASTER_ID.pattern[:-1].replace("^", "^(", 1) + r")\.json$")  # one rule for the id
CHAIN_ID = re.compile(r"^c-\d+-[0-9a-f]{8}$")
WAIT_KINDS = ("after", "step", "event", "record")
RESOLVER_STATES = ("ready", "waiting", "broken", None)
DEFAULT_BRANCHES = ("main", "master")
MERGED = plan_deps.RANKS["merged"]
IN_FLIGHT_RANKS = (plan_deps.RANKS["in-progress"], plan_deps.RANKS["done"])
RECONCILE_EVERY = 300  # a reconcile (and a sync) is tried at most this often
RECONCILE_TIMEOUT = 120
RECONCILE_ATTEMPTS = 6  # counted attempts (30 minutes) before the user is told the master does not show the merge
LOCK_LIMIT = 1800  # consecutive "locked" answers this long: the user is told
SYNC_BUSY_CODE = 4  # stronghold-sync.sh "could not run" (land lock held, fetch failed, push timeout): worth a quick retry
SYNC_BUSY_RETRY = 60  # seconds before that retry, in place of RECONCILE_EVERY
SYNC_REPORT_AFTER = 1800  # a sync that keeps failing this long is reported once
RECONCILE_KEYS = ("next_at", "attempts", "last_error", "locked_since")
CHAIN_KEYS = ("chain_id", "repo", "plan", "state")


# ----------------------------------------------------------------------------- the run document

def new_run(master_id: str, repo: str, plan: str, topic: str, now: int, practice: bool = False, reviewed: bool = False) -> dict:
    """A fresh run. `repo` is the master's Plans bucket. It starts in `reviewing` unless the master was reviewed already."""
    return {
        "schema": SCHEMA, "master_id": master_id, "repo": repo, "plan": plan, "topic": topic,
        "state": "idle" if reviewed else "reviewing", "state_since": now, "created_at": now, "updated_at": now,
        "reason": "", "practice": bool(practice), "step": None, "chain_id": None, "chains": {}, "reviewed": bool(reviewed),
        "reconcile": {"next_at": 0, "attempts": 0, "last_error": None, "locked_since": None}, "sync_pending": False,
        "notified": None, "notice_owed": False, "refusal_noticed": None,
    }


def run_problems(run: object) -> list[str]:
    """Why a run document cannot be trusted; empty when usable. Fields added after the first runs were saved
    (`notice_owed`, `refusal_noticed`, `waiting_logged`, `released`, `sync`) may be missing."""
    if not isinstance(run, dict):
        return ["run is not an object"]
    problems = []
    if run.get("schema") != SCHEMA:
        problems.append("unknown schema")
    if not isinstance(run.get("master_id"), str) or not stage_chain.MASTER_ID.match(run["master_id"]):
        problems.append("master_id is not a master run id")
    for key in ("repo", "plan", "topic"):
        if not isinstance(run.get(key), str) or not stage_chain.NAME_RE.match(run[key]):
            problems.append(f"{key} missing or not a plain name")
    if run.get("state") not in STATES:
        problems.append(f"unknown state {run.get('state')!r}")
    for key in ("state_since", "created_at", "updated_at"):
        if not stage_chain.is_int(run.get(key)):
            problems.append(f"{key} missing or not an integer")
    for key in ("practice", "reviewed", "sync_pending"):
        if not isinstance(run.get(key), bool):
            problems.append(f"{key} missing or not a boolean")
    if "queue_entry" in run and not (isinstance(run["queue_entry"], str) and stage_chain.QUEUE_ID.match(run["queue_entry"])):
        problems.append("queue_entry is not a queue entry id")
    for key in ("notice_owed", "info_owed", "waiting_seen"):
        if key in run and not isinstance(run[key], bool):
            problems.append(f"{key} is not a boolean")
    if not isinstance(run.get("reason"), str):
        problems.append("reason missing or not text")
    step_label = run.get("step")
    if step_label is not None and not (isinstance(step_label, str) and stage_chain.STEP_LABEL.match(step_label)):
        problems.append("step is not a step label")
    if run.get("chain_id") is not None and not (isinstance(run["chain_id"], str) and CHAIN_ID.match(run["chain_id"])):
        problems.append("chain_id is not a chain id")
    problems += _chains_problems(run.get("chains"))
    problems += _reconcile_problems(run.get("reconcile"))
    for key in ("notified", "refusal_noticed", "waiting_logged"):
        if run.get(key) is not None and not isinstance(run[key], str):
            problems.append(f"{key} is not text")
    released = run.get("released", [])
    if not isinstance(released, list) or not all(isinstance(item, str) and CHAIN_ID.match(item) for item in released):
        problems.append("released is not a list of chain ids")
    if "sync" in run and not isinstance(run["sync"], dict):
        problems.append("sync is not an object")
    if "deploy" in run and not (isinstance(run["deploy"], dict) and all(isinstance(key, str) and isinstance(value, dict)
                                                                         for key, value in run["deploy"].items())):
        problems.append("deploy is not an object of objects")
    return problems


def _chains_problems(chains: object) -> list[str]:
    if not isinstance(chains, dict):
        return ["chains missing or not an object"]
    for label, ids in chains.items():
        if not (isinstance(label, str) and stage_chain.STEP_LABEL.match(label)) or not isinstance(ids, list) \
                or not all(isinstance(item, str) and CHAIN_ID.match(item) for item in ids):
            return ["chains maps a step label to a list of chain ids"]
    return []


def _reconcile_problems(rec: object) -> list[str]:
    if not isinstance(rec, dict) or not all(key in rec for key in RECONCILE_KEYS):
        return ["reconcile missing or incomplete"]
    problems = []
    for key in ("next_at", "attempts"):
        if not stage_chain.is_int(rec[key]):
            problems.append(f"reconcile {key} is not an integer")
    if rec["locked_since"] is not None and not stage_chain.is_int(rec["locked_since"]):
        problems.append("reconcile locked_since is not an integer")
    if rec["last_error"] is not None and not isinstance(rec["last_error"], str):
        problems.append("reconcile last_error is not text")
    return problems


def with_defaults(run: dict) -> dict:
    """A copy with the optional fields filled in; a run saved before a field existed loads with its safe value."""
    out = copy.deepcopy(run)
    out.setdefault("notice_owed", False)
    out.setdefault("info_owed", False)
    out.setdefault("refusal_noticed", None)
    out.setdefault("waiting_logged", None)
    out.setdefault("released", [])
    out.setdefault("sync", {})
    return out


def dumps(run: dict) -> str:
    return json.dumps(run, indent=2, sort_keys=True) + "\n"


def label_key(label: str) -> tuple[int, str]:
    """`2 < 6 < 6b < 10`."""
    found = re.match(r"^(\d+)([a-z]?)$", label)
    return (int(found.group(1)), found.group(2)) if found else (10**9, label)


# ----------------------------------------------------------------------------- lookups

def _parent_of(chain: dict) -> dict:
    parent = chain.get("parent")
    return parent if isinstance(parent, dict) else {}


def chains_for_run(chains: list[dict], master_id: str, label: str | None) -> list[dict]:
    """Chains whose `parent` names this run and step, whatever their state; `label` None is the review-only chain."""
    out = []
    for chain in chains:
        parent = _parent_of(chain)
        if parent.get("master_id") != master_id or parent.get("step") != label:
            continue
        if label is None and chain.get("review_only") is not True:
            continue
        if label is not None and chain.get("review_only") is True:
            continue
        out.append(chain)
    return out


def active_chain_by_name(chains: list[dict], repo: str, plan: str) -> dict | None:
    """Any active chain whose (repo, plan) is this one, with or without a `parent`."""
    for chain in chains:
        if chain.get("repo") == repo and chain.get("plan") == plan and chain.get("state") in stage_chain.ACTIVE \
                and chain.get("review_only") is not True:
            return chain
    return None


# ----------------------------------------------------------------------------- naming

@dataclass(frozen=True)
class Target:
    repo_dir: str  # the repo directory, as `make plan-next` prints it
    bucket: str  # the chain's repo and the plan's bucket (the repo's `Plans bucket` seam value)
    plan: str  # the plan's name (file stem)


def kebab(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def step_target(run: dict, info: _StepInfo, view: _View) -> tuple[Target | None, str | None]:
    """(target, None) or (None, why not): the one place that turns a step into (repo, plan name), shared by the prompt,
    the chain and the "name taken" check."""
    prefix = STEP_REPO_RE.match(info.title)
    if prefix:
        repo_dir = prefix.group(1)
        bucket = "stronghold" if repo_dir == "stronghold" else view.repo_buckets.get(repo_dir)
        if not bucket:
            return None, f'the step title names repo "{repo_dir}", which has no repo directory with a Plans bucket'
    else:
        repo_dir, bucket = view.master_dir, run["repo"]
    plan, why = _plan_name(info, prefix, view)
    if plan is None:
        return None, why
    if not (stage_chain.NAME_RE.match(plan) and stage_chain.SAFE_ARG.match(plan) and stage_chain.SAFE_ARG.match(repo_dir)
            and stage_chain.NAME_RE.match(bucket)):
        return None, f'"{plan}" cannot be used as a plan name'
    return Target(repo_dir, bucket, plan), None


def _plan_name(info: _StepInfo, prefix: re.Match | None, view: _View) -> tuple[str | None, str | None]:
    if info.sub_plan:
        return info.sub_plan, None
    token = (info.branch or "").split(None, 1)[0].strip("`,;") if (info.branch or "").strip() else ""
    if not token or token == "none":
        return None, "it has neither a Branch nor a Sub-plan"
    if token in view.default_branches:  # a Default-branch step has no branch name to borrow
        title = info.title[prefix.end():] if prefix else info.title
        name = kebab(title)
        return (name, None) if name else (None, "its title gives no plan name")
    return token.rsplit("/", 1)[-1], None


# ----------------------------------------------------------------------------- the view

@dataclass
class _StepInfo:
    label: str
    title: str
    branch: str | None
    sub_plan: str | None
    sub_started: bool
    sub_reviewed: bool
    rank: int
    state: str | None
    status: str
    reasons: list[str]
    waits: list[dict]


@dataclass
class _View:
    off: object
    mode: str
    steps: list[_StepInfo]
    chains: list[dict]
    bad_chains: int
    plan_exists: set[str]
    repo_buckets: dict[str, str]
    master_dir: str
    default_branches: tuple[str, ...]
    alerts_proven: bool
    refusals: dict[str, dict]
    new_chain_id: str | None
    reconcile_result: dict | None = None
    sync_result: dict | None = None
    by_label: dict[str, _StepInfo] = field(default_factory=dict)
    by_id: dict[str, dict] = field(default_factory=dict)


def _read_step(raw: object) -> _StepInfo | None:
    if not isinstance(raw, dict):
        return None
    label, rank = raw.get("label"), raw.get("rank")
    if not (isinstance(label, str) and stage_chain.STEP_LABEL.match(label)) or not stage_chain.is_int(rank):
        return None
    if not isinstance(raw.get("title"), str) or raw.get("state") not in RESOLVER_STATES:
        return None
    for key in ("branch", "sub_plan"):
        if raw.get(key) is not None and not isinstance(raw[key], str):
            return None
    for key in ("sub_started", "sub_reviewed"):
        if not isinstance(raw.get(key, False), bool):
            return None
    reasons, waits = raw.get("reasons", []), raw.get("waits", [])
    if not isinstance(reasons, list) or not all(isinstance(item, str) for item in reasons) or not isinstance(waits, list):
        return None
    for wait in waits:
        if not isinstance(wait, dict) or wait.get("kind") not in WAIT_KINDS or not isinstance(wait.get("text", ""), str) \
                or not isinstance(wait.get("command", ""), str):
            return None
    return _StepInfo(label, raw["title"], raw.get("branch"), raw.get("sub_plan") or None, raw.get("sub_started", False),
                     raw.get("sub_reviewed", False), rank, raw.get("state"), str(raw.get("status") or "todo"), list(reasons),
                     [dict(wait) for wait in waits])


def _read_chains(raw: object) -> list[dict] | None:
    if not isinstance(raw, list):
        return None
    for chain in raw:
        if not isinstance(chain, dict) or not all(isinstance(chain.get(key), str) for key in CHAIN_KEYS) \
                or chain["state"] not in stage_chain.STATES or not CHAIN_ID.match(chain["chain_id"]):
            return None
    return raw


def _read_refusals(raw: object) -> dict[str, dict] | None:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, dict) or not isinstance(value.get("code"), str) \
                or not isinstance(value.get("text", ""), str):
            return None
    return raw


def _read_result(raw: object) -> dict | None | bool:
    """A reconcile or sync outcome; None when absent, False when it is junk (the whole view is then refused)."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not stage_chain.is_int(raw.get("at")):
        return False
    for key in ("skipped", "timeout", "merged"):
        if not isinstance(raw.get(key, False), bool):
            return False
    if raw.get("code") is not None and not stage_chain.is_int(raw["code"]):
        return False
    if not isinstance(raw.get("error", ""), str) or not isinstance(raw.get("status", ""), str):
        return False
    return raw


def read_view(view: object) -> _View | None:
    """The view as typed values, or None when any part of it is not understood (the run then changes nothing)."""
    if not isinstance(view, dict) or "off" not in view or not isinstance(view.get("mode"), str):
        return None
    raw_steps = view.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return None
    steps = [_read_step(item) for item in raw_steps]
    if any(item is None for item in steps) or len({item.label for item in steps}) != len(steps):
        return None
    chains, refusals = _read_chains(view.get("chains")), _read_refusals(view.get("refusals"))
    buckets, exists = view.get("repo_buckets"), view.get("plan_exists")
    reconcile, sync = _read_result(view.get("reconcile_result")), _read_result(view.get("sync_result"))
    branches = view.get("default_branches", DEFAULT_BRANCHES)
    bad = view.get("bad_chains", 0)
    new_id = view.get("new_chain_id")
    if chains is None or refusals is None or reconcile is False or sync is False:
        return None
    if not isinstance(buckets, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in buckets.items()):
        return None
    if not isinstance(exists, (list, set, tuple, frozenset)) or not all(isinstance(item, str) for item in exists):
        return None
    if not isinstance(view.get("master_dir"), str) or not isinstance(view.get("alerts_proven"), bool) or not stage_chain.is_int(bad):
        return None
    if not isinstance(branches, (list, tuple)) or not all(isinstance(item, str) for item in branches):
        return None
    if new_id is not None and not (isinstance(new_id, str) and CHAIN_ID.match(new_id)):
        return None
    ordered = sorted(steps, key=lambda item: label_key(item.label))
    return _View(view["off"], view["mode"], ordered, chains, bad, set(exists), dict(buckets), view["master_dir"], tuple(branches),
                 view["alerts_proven"], refusals, new_id, reconcile, sync, {item.label: item for item in ordered},
                 {chain["chain_id"]: chain for chain in chains})


# ----------------------------------------------------------------------------- actions

def _event(name: str, **fields: object) -> dict:
    return {"type": "event", "name": name, **fields}


def _notice(key: str, text: str, kind: str = "needs-you", step: str | None = None) -> dict:
    return {"type": "notice", "key": key, "kind": kind, "text": stage_chain.public_text(text, stage_chain.MAX_NOTICE), "step": step}


# ----------------------------------------------------------------------------- the decision

def step(run: dict, view: object, now: int) -> tuple[dict, list[dict]]:
    """One pass over one run: `(new run, actions)`. The inputs are never changed. A run that cannot be trusted, a view
    that is not understood, a kill switch that is not clear and a finished run change nothing; no other path starts
    a step."""
    problems = run_problems(run) if stage_chain.is_int(now) else ["now is not an integer"]
    if problems:
        return run, [_event("master-run-unusable", problems=problems), _notice("unusable", "A master run file cannot be used: "
                                                                          + "; ".join(problems) + ". Run make chain-ls.")]
    current = with_defaults(run)
    if current["state"] == "cancelled":
        return current, []
    parsed = read_view(view)
    if parsed is None:
        return current, [_event("master-view-unusable", master_id=current["master_id"])]
    if parsed.off is not False:
        return current, []
    before = copy.deepcopy(current)
    work = _Pass(current, parsed, now)
    work.apply_results()
    if current["state"] != "finished":
        work.decide()
    work.maybe_sync()
    if current["step"] != before["step"]:
        # the counters belong to one step: a step that merged some other way must not leave its tries to the next one
        current["reconcile"].update({"attempts": 0, "last_error": None, "locked_since": None})
    if current != before:
        current["updated_at"] = now
    return current, work.actions


class _Pass:
    """The work of one `step` call. Methods change `self.run` (a private copy) and append to `self.actions`."""

    def __init__(self, run: dict, view: _View, now: int) -> None:
        self.run, self.v, self.now = run, view, now
        self.actions: list[dict] = []
        self.live = view.mode == "live" and not run["practice"]

    # ---- state helpers
    def state(self, state: str, reason: str = "") -> None:
        run = self.run
        if run["state"] != state:
            run["state_since"] = self.now
        run["state"] = state
        run["reason"] = reason if state == "needs-user" else ""
        if state != "needs-user":
            run["notice_owed"], run["notified"], run["refusal_noticed"] = False, None, None

    def needs_user(self, code: str, text: str, owned: bool, label: str | None = None, refusal: bool = False) -> None:
        """Enter or stay in `needs-user`. `owned` is true for a cause the run itself notices (the chain already told the
        user about its own); the notice goes out once per cause (`notified`) and per refusal (`refusal_noticed`)."""
        run = self.run
        text = stage_chain.public_text(text, stage_chain.MAX_NOTICE)
        self.state("needs-user", text)
        run["notice_owed"] = owned
        if not owned:
            run["notified"], run["refusal_noticed"] = None, None
            return
        key, field_name, other = f"{code}:{label or ''}", "notified", "refusal_noticed"
        if refusal:
            field_name, other = other, field_name
        run[other] = None
        if run[field_name] != key:
            run[field_name] = key
            self.actions.append(_notice(key, text, step=label))

    def event(self, name: str, **fields: object) -> None:
        self.actions.append(_event(name, master_id=self.run["master_id"], **fields))

    def event_once(self, marker: str, name: str, **fields: object) -> None:
        if self.run["waiting_logged"] != marker:
            self.run["waiting_logged"] = marker
            self.event(name, **fields)

    # ---- results of the calls an earlier call asked for
    def apply_results(self) -> None:
        if self.v.reconcile_result is not None:
            self.apply_reconcile(self.v.reconcile_result)
        if self.v.sync_result is not None:
            self.apply_sync(self.v.sync_result)

    def apply_reconcile(self, result: dict) -> None:
        rec = self.run["reconcile"]
        if result["at"] <= rec.get("last_at", -1):
            return  # already applied
        rec["last_at"] = result["at"]
        if result.get("skipped"):
            rec["next_at"] = self.now + 1  # a delay only: tried again next pass (not in this call), no attempt counted
            return
        rec["next_at"] = result["at"] + RECONCILE_EVERY
        code, error = result.get("code"), result.get("error") or ""
        if code == 6 and not result.get("timeout"):
            rec["locked_since"] = rec["locked_since"] if rec["locked_since"] is not None else result["at"]
            rec["last_error"] = error or "the plan file is locked"
            return
        rec["locked_since"] = None
        if code == 0 and not result.get("timeout"):
            self.run["sync_pending"] = True
            if self.run["step"]:
                self.run["sync"]["step"] = self.run["step"]  # names the step in the sync's commit message
            if result.get("merged"):
                rec["attempts"], rec["last_error"] = 0, None
                return
            rec["attempts"] += 1
            rec["last_error"] = f"step {self.run['step']} still reads {result.get('status') or 'unmerged'}"
            return
        rec["attempts"] += 1
        rec["last_error"] = "timeout" if result.get("timeout") else (error or f"exit {code}")

    def apply_sync(self, result: dict) -> None:
        sync = self.run["sync"]
        if result["at"] <= sync.get("last_at", -1):
            return
        sync["last_at"] = result["at"]
        if result.get("skipped"):
            sync["next_at"] = self.now + 1
        elif result.get("code") == 0 and not result.get("timeout"):
            self.run["sync_pending"] = False
            self.run["sync"] = {"last_at": result["at"]}
        else:
            busy = result.get("code") == SYNC_BUSY_CODE and not result.get("timeout")
            sync["next_at"] = result["at"] + (SYNC_BUSY_RETRY if busy else RECONCILE_EVERY)
            sync["last_error"] = "timeout" if result.get("timeout") else (result.get("error") or f"exit {result.get('code')}")

    def maybe_sync(self) -> None:
        run = self.run
        if not run["sync_pending"] or run["state"] == "cancelled":
            return
        sync = run["sync"]
        since = sync.setdefault("since", self.now)
        if self.now - since >= SYNC_REPORT_AFTER and not sync.get("reported"):
            sync["reported"] = True  # its own marker: not a run state, not rebuilt by the outbox
            self.actions.append(_notice("sync-failed", f"The plans sync has failed for {SYNC_REPORT_AFTER // 60} minutes"
                                        f" ({sync.get('last_error') or 'no answer'}). Run .claude/scripts/stronghold-sync.sh.",
                                        step=run["step"]))
        if self.now < sync.get("next_at", 0):
            return
        sync["next_at"] = self.now + RECONCILE_EVERY
        if self.live:
            self.actions.append({"type": "sync", "timeout": RECONCILE_TIMEOUT})
        else:
            if not sync.get("would_logged"):  # its own slot: `waiting_logged` is shared with the would-start marker
                sync["would_logged"] = True
                self.event("master-would-sync")

    # ---- deciding
    def decide(self) -> None:
        if not self.run["reviewed"]:
            if not self.decide_review():
                return
        self.decide_step()

    def decide_review(self) -> bool:
        """The master itself in a review-only chain. True when the review is over and the next step may be chosen."""
        run, v = self.run, self.v
        chains = [c for c in chains_for_run(v.chains, run["master_id"], None) if c["chain_id"] not in run["released"]]
        active = [c for c in chains if c["state"] in stage_chain.ACTIVE]
        own = v.by_id.get(run["chain_id"]) if run["chain_id"] and run["chain_id"] not in run["released"] else None
        found = own or (active[0] if active else None) or (chains[-1] if chains else None)
        if found is None and not v.bad_chains and run["chain_id"]:
            self.event("master-chain-missing", chain_id=run["chain_id"])
            run["chain_id"] = None
        if found is None:
            self.start_review()
            return False
        run["chain_id"] = found["chain_id"]
        chain_state = found["state"]
        if chain_state == "finished":
            run["reviewed"], run["chain_id"] = True, None
            self.state("idle")
            return True
        if chain_state == "cancelled":
            self.needs_user("review-cancelled", "You cancelled the review of the master plan. Resume it with make chain-resume.", True)
        elif chain_state in ("needs-user", "blocked"):
            self.needs_user("review-chain", found.get("reason") or f"The master's review chain is {chain_state}.", False)
        else:
            self.state("reviewing")
        return False

    def start_review(self) -> None:
        run = self.run
        if not self.live:
            self.state("reviewing")
            self.event_once("would-start:review", "master-would-start", kind="review", plan=run["plan"])
            return
        if self.start_blocked("review", None):
            return
        if self.v.new_chain_id is None:
            self.state("reviewing")
            return
        parent = {"master_id": run["master_id"], "master_repo": run["repo"], "master": run["plan"], "step": None}
        self.actions.append({"type": "create-chain", "kind": "review", "step": None, "repo": run["repo"], "plan": run["plan"],
                             "repo_dir": self.v.master_dir, "from_stage": "plan-reviewer", "review_only": True, "parent": parent,
                             "chain_id": self.v.new_chain_id})
        run["chain_id"] = self.v.new_chain_id
        self.state("reviewing")

    def unsettled(self) -> list[_StepInfo]:
        return [s for s in self.v.steps if s.rank < MERGED]

    def hold_for_after_merge(self) -> bool:
        """The run's chain still owes the after-merge stage (running it, waiting for the user, or about to launch it): the
        step is not over even when it already reads merged, so nothing is started. The chain owns the user notice. True
        when this settled the pass. `chain_id` and `step` stay as they are."""
        run = self.run
        cur = self.v.by_id.get(run["chain_id"]) if run["chain_id"] else None
        if cur is None or run["chain_id"] in run["released"] or not stage_chain.holds_after_merge(cur):
            return False
        self.state("step")
        self.event_once(f"after-merge:{cur['chain_id']}", "master-step-after-merge", step=run["step"], chain_state=cur["state"])
        return True

    def decide_step(self) -> None:
        if self.hold_for_after_merge() or self.follow_current_chain() or self.finished_unmerged() or self.rule_in_flight():
            return
        pending = self.unsettled()
        broken = [s for s in pending if s.state == "broken"]
        if broken:
            first = broken[0]
            self.needs_user("step-broken", f"Step {first.label} cannot start: {'; '.join(first.reasons) or 'its dependencies are broken'}",
                            True, first.label)
            return
        ready = [s for s in pending if s.state == "ready" and s.rank == 0]
        if ready:
            self.start_step(ready[0])
            return
        self.run["step"], self.run["chain_id"] = None, None
        if not pending:
            self.finish()
        else:
            self.wait_for_something(pending)

    def finish(self) -> None:
        self.state("finished")
        self.run["info_owed"] = True  # cleared by the pass once the notice is in the outbox; the outbox rebuilds it while set
        self.actions.append(_notice("finished", f"Master {self.run['plan']} is finished: every step is merged or moved.", kind="info"))

    def wait_for_something(self, pending: list[_StepInfo]) -> None:
        run = self.run
        invisible = [s for s in pending if s.state is None]
        if invisible:
            first = invisible[0]
            self.needs_user("step-invisible", f"Step {first.label} has neither a Branch nor a Sub-plan, so the master run cannot"
                            f" see it. Add a Branch to {run['plan']}.", True, first.label)
            return
        records = [(s, w) for s in pending for w in s.waits if w["kind"] in ("event", "record")]
        if records:
            first, wait = records[0]
            command = wait.get("command") or "record it in the plan"
            self.needs_user("waiting-record", f"Step {first.label} waits on {wait.get('text') or wait['kind']}. To continue: {command}",
                            True, first.label)
            return
        if any(not s.waits for s in pending):
            lone = next(s for s in pending if not s.waits)
            self.needs_user("wait-unexplained", f"Step {lone.label} is not ready and nothing says what it waits for. Check its"
                            " Depends on and Blocked by lines.", True, lone.label)
            return
        run["waiting_seen"] = True  # a queue-started master that a pass found waiting no longer holds the start queue
        self.state("idle")

    # ---- the run's current chain, and chains found by parent or by name
    def release_filter(self, chains: list[dict]) -> list[dict]:
        return [c for c in chains if c["chain_id"] not in self.run["released"]]

    def active_chain_for(self, info: _StepInfo) -> tuple[dict | None, str]:
        """(chain, how found) for a step: the run's own, one whose parent names it, or one with the step's computed name."""
        run = self.run
        current = self.v.by_id.get(run["chain_id"]) if run["chain_id"] and run["step"] == info.label else None
        if current is not None and current["state"] in stage_chain.ACTIVE and current["chain_id"] not in run["released"]:
            return current, "current"
        for chain in self.release_filter(chains_for_run(self.v.chains, run["master_id"], info.label)):
            if chain["state"] in stage_chain.ACTIVE:
                return chain, "parent"
        target, _why = step_target(run, info, self.v)
        if target is not None:
            named = active_chain_by_name(self.v.chains, target.bucket, target.plan)
            if named is not None and named["chain_id"] not in run["released"]:
                return named, "name"
        return None, ""

    def follow_current_chain(self) -> bool:
        """The run's recorded chain, when it is over. True when this settled the pass."""
        run = self.run
        if not run["chain_id"]:
            return False
        cur = self.v.by_id.get(run["chain_id"])
        if run["chain_id"] in run["released"] or (cur is None and not self.v.bad_chains):
            if cur is None:
                self.event("master-chain-missing", chain_id=run["chain_id"])
            run["chain_id"] = None
            return False
        if cur is None:
            return True  # a chain file could not be read: nothing is decided
        label = run["step"]
        info = self.v.by_label.get(label) if label else None
        if cur["state"] not in stage_chain.TERMINAL:
            return False
        if info is not None and info.rank >= MERGED:
            run["step"], run["chain_id"] = None, None
            return False
        if cur["state"] == "cancelled":
            self.needs_user("chain-cancelled", f"You cancelled step {label}. Resume it with make chain-resume, or finish the step"
                            " by hand.", True, label)
            return True
        if info is None:
            self.needs_user("step-gone", f"Step {label} is no longer in {run['plan']}.", True, label)
            return True
        return False  # finished, step not merged yet: finished_unmerged() takes it

    def finished_unmerged(self) -> bool:
        """A step whose chain finished but which the master does not show as merged: reconcile, never start the next."""
        for info in self.unsettled():
            chains = self.release_filter(chains_for_run(self.v.chains, self.run["master_id"], info.label))
            if any(c["state"] == "finished" for c in chains) and self.active_chain_for(info)[0] is None:
                self.run["step"] = info.label
                self.reconcile_path(info)
                return True
        return False

    def rule_in_flight(self) -> bool:
        """Rule 1: any step in progress, done but unmerged, or with an active chain is the current step, whoever started it."""
        run = self.run
        for info in self.unsettled():
            chain, how = self.active_chain_for(info)
            if chain is None and info.rank not in IN_FLIGHT_RANKS and not info.sub_started:
                continue
            run["step"] = info.label
            self.state("step")
            if chain is not None:
                self.adopt(info, chain, how)
                return True
            run["chain_id"] = None
            self.event_once(f"waiting:{info.label}", "master-step-waiting", step=info.label)
            if info.rank == IN_FLIGHT_RANKS[1]:
                self.reconcile_path(info)
            return True
        return False

    def adopt(self, info: _StepInfo, chain: dict, how: str) -> None:
        run = self.run
        if run["chain_id"] != chain["chain_id"]:
            self.event("adopted-by-name" if how == "name" else "adopted-by-parent", step=info.label, chain_id=chain["chain_id"])
        run["chain_id"] = chain["chain_id"]
        ids = run["chains"].setdefault(info.label, [])
        if chain["chain_id"] not in ids:
            ids.append(chain["chain_id"])

    # ---- reconcile
    def reconcile_path(self, info: _StepInfo) -> None:
        run = self.run
        rec = run["reconcile"]
        run["step"] = info.label
        if rec["attempts"] >= RECONCILE_ATTEMPTS:
            self.needs_user("reconcile-failed", f"Step {info.label}'s PR merged but {run['plan']} does not show it after"
                            f" {RECONCILE_ATTEMPTS} tries: {rec['last_error'] or 'no error text'}.", True, info.label)
            return
        if rec["locked_since"] is not None and self.now - rec["locked_since"] >= LOCK_LIMIT:
            self.needs_user("reconcile-locked", f"The plan file for step {info.label} has been locked for {LOCK_LIMIT // 60} minutes:"
                            f" {rec['last_error'] or 'locked'}.", True, info.label)
            return
        self.state("step")
        if self.now < rec["next_at"]:
            return
        rec["next_at"] = self.now + RECONCILE_EVERY
        if self.live:
            repo_arg = "stronghold" if run["repo"] == "stronghold" else self.v.master_dir  # the argument `bucket_for` accepts
            self.actions.append({"type": "reconcile", "repo": repo_arg, "topic": run["topic"], "step": info.label,
                                 "timeout": RECONCILE_TIMEOUT})
        else:
            self.event("master-would-reconcile", step=info.label)

    # ---- starting a step
    def start_step(self, info: _StepInfo) -> None:
        run, v = self.run, self.v
        earlier = self.earlier_chains(info.label)
        if earlier:
            self.needs_user("earlier-chain", f"Step {info.label} already had a chain in this run ({earlier[0]}) and it is not"
                            " running. A step gets one chain per run; make chain-resume allows another.", True, info.label)
            return
        target, why = step_target(run, info, v)
        if target is None:
            self.needs_user("no-target", f"Step {info.label} cannot start: {why}.", True, info.label)
            return
        if not info.sub_plan and f"{target.bucket}/{target.plan}" in v.plan_exists:
            self.needs_user("name-taken", f"Step {info.label} would be planned as {target.bucket}/{target.plan}, but a plan of that"
                            " name already exists and is not linked to the step. Link it or rename the branch.", True, info.label)
            return
        stage = "plan-creator" if not info.sub_plan else ("run-plan" if info.sub_reviewed else "plan-reviewer")
        if not self.live:
            self.state("idle")
            self.event_once(f"would-start:{info.label}:{stage}", "master-would-start", step=info.label, repo=target.bucket,
                            plan=target.plan, from_stage=stage)
            return
        if self.start_blocked(info.label, info):
            return
        if v.new_chain_id is None:
            self.state("idle")
            return
        parent = {"master_id": run["master_id"], "master_repo": run["repo"], "master": run["plan"], "step": info.label}
        self.actions.append({"type": "create-chain", "kind": "step", "step": info.label, "repo": target.bucket, "plan": target.plan,
                             "repo_dir": target.repo_dir, "from_stage": stage, "review_only": False, "parent": parent,
                             "chain_id": v.new_chain_id})
        run["step"], run["chain_id"] = info.label, v.new_chain_id
        run["chains"].setdefault(info.label, []).append(v.new_chain_id)
        self.state("step")

    def earlier_chains(self, label: str) -> list[str]:
        """Chains of this run for the step that are not active and were not released by a resume (one chain per run)."""
        run = self.run
        ids = [i for i in run["chains"].get(label, []) if i not in run["released"]]
        for chain in self.release_filter(chains_for_run(self.v.chains, run["master_id"], label)):
            if chain["chain_id"] not in ids:
                ids.append(chain["chain_id"])
        return ids

    def start_blocked(self, key: str, info: _StepInfo | None) -> bool:
        """The preconditions `start_checks` would enforce, from the view. True when the start is held (state set)."""
        v = self.v
        label = info.label if info else None
        if v.bad_chains:
            self.needs_user("chains-unreadable", f"{v.bad_chains} chain file(s) cannot be read, so no chain is started. Run make chain-ls.",
                            True, label)
            return True
        if not v.alerts_proven:
            self.needs_user("NO_ALERTS", "No alert has been proven to reach you, so no chain is started. Run make chain-ping.", True,
                            label, refusal=True)
            return True
        refusal = v.refusals.get(key)
        return refusal is not None and self.refused(key, info, refusal)

    def refused(self, key: str, info: _StepInfo | None, refusal: dict) -> bool:
        run, code, text = self.run, refusal["code"], refusal.get("text") or ""
        label = info.label if info else None
        if code == "ACTIVE_CHAIN":
            chain = self.v.by_id.get(refusal.get("chain_id") or "")
            if chain is not None and chain["state"] in stage_chain.ACTIVE and info is not None:
                self.state("step")
                run["step"] = info.label
                self.adopt(info, chain, "name")
                return True
            if chain is not None and chain["state"] in stage_chain.ACTIVE and info is None:
                run["chain_id"] = chain["chain_id"]
                self.state("reviewing")
                return True
            self.needs_user(code, text or "A chain for this plan is active but cannot be found.", True, label, refusal=True)
            return True
        if code == "OFF_PRESENT":
            self.state("reviewing" if info is None else "idle")
            self.event_once(f"off-present:{key}", "master-start-held", step=label, reason="kill switch present")
            return True
        self.needs_user(code, f"Step {label or 'review'}: {text or code}", True, label, refusal=True)
        return True


# ----------------------------------------------------------------------------- resume

def resume_run(run: dict, now: int, step_started: bool | None = False, chain_states: dict[str, str] | None = None) -> dict:
    """The user's `chain-resume` on a run in `needs-user`. While the current step is not started (`step_started` False,
    or the run has no step: the master's own review), every chain of the run that is no longer wanted is released, so
    exactly one more chain may be created for it. For a started step (`True`) nothing is released: the run only stops
    waiting, the user starts the chain by hand and the pass adopts it by name. `None` (the step could not be read)
    releases nothing, so a resume never opens a second chain on a guess. Every cause starts over: the reconcile
    counters and both notice keys are cleared, so a cause that still holds comes back as one fresh notice. A finished
    or cancelled run is returned unchanged. `chain_states` maps chain id to its state: only a chain in a terminal state
    (finished or cancelled), or one that no longer exists, is released; a still ACTIVE chain (a review chain that is
    needs-user, say) stays, so the next pass re-reads it and creates nothing. When `chain_states` is None every
    candidate counts as terminal."""
    out = with_defaults(run)
    if out["state"] in TERMINAL:
        return out
    keep_chain = False
    if out["step"] is None or step_started is False:
        ids = {out["chain_id"]} if out["chain_id"] else set()
        if out["step"] is not None:
            ids.update(out["chains"].get(out["step"], []))
        if chain_states is not None:
            active = {i for i in ids if chain_states.get(i) is not None and chain_states[i] not in stage_chain.TERMINAL}
            keep_chain = out["chain_id"] in active
            ids -= active
        out["released"] = sorted(set(out["released"]) | ids)
    if not keep_chain:
        out["chain_id"] = None
    out["reconcile"] = {"next_at": 0, "attempts": 0, "last_error": None, "locked_since": None}
    out["waiting_logged"] = None
    if out["state"] != "idle":
        out["state_since"] = now
    out["state"] = "idle" if out["reviewed"] else "reviewing"
    out["reason"], out["notice_owed"], out["notified"], out["refusal_noticed"] = "", False, None, None
    out["updated_at"] = now
    return out


# ----------------------------------------------------------------------------- the store

def masters_dir() -> Path:
    return stage_chain_store.state_dir() / "masters"


def new_master_id(stamp: int) -> str:
    return f"m-{stamp}-{uuid.uuid4().hex[:8]}"


def master_path(master_id: str) -> Path:
    if not stage_chain.MASTER_ID.match(master_id):
        raise stage_chain_store.StoreError(f"bad master run id {master_id!r}")
    return masters_dir() / f"{master_id}.json"


def save_run(run: dict) -> None:
    problems = run_problems(run)
    if problems:
        raise stage_chain_store.StoreError("refusing to save an unusable master run: " + "; ".join(problems))
    stage_chain_store.ensure_state()
    stage_result.private_dir(masters_dir())
    stage_chain_store.write_atomic(master_path(run["master_id"]), dumps(run))


def load_runs() -> tuple[list[dict], list[tuple[str, str]]]:
    """(runs, unreadable) from every file in masters/. A directory that cannot be read raises StoreError; a file that
    cannot be read is listed in `unreadable` and never treated as "no runs"."""
    folder = masters_dir()
    try:
        names = sorted(entry.name for entry in folder.iterdir())
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        raise stage_chain_store.StoreError(f"cannot read {folder}: {exc}") from exc
    runs: list[dict] = []
    bad: list[tuple[str, str]] = []
    for name in names:
        if name.startswith(".tmp-"):
            continue
        match = MASTER_FILE.match(name)
        if not match:
            bad.append((name, "unexpected file name"))
            continue
        try:
            data = json.loads((folder / name).read_text())
        except (OSError, ValueError) as exc:
            bad.append((name, f"unreadable: {type(exc).__name__}"))
            continue
        problems = run_problems(data)
        if problems or data.get("master_id") != match.group(1):
            bad.append((name, "; ".join(problems) or "master id does not match the file name"))
        else:
            runs.append(with_defaults(data))
    return runs, bad


def load_run(master_id: str) -> dict:
    """One run as it is on disk now; StoreError when it is missing or unusable."""
    try:
        data = json.loads(master_path(master_id).read_text())
    except (OSError, ValueError) as exc:
        raise stage_chain_store.StoreError(f"cannot read master run {master_id}: {type(exc).__name__}") from exc
    problems = run_problems(data)
    if problems or data.get("master_id") != master_id:
        raise stage_chain_store.StoreError(f"master run {master_id} is unusable: " + "; ".join(problems or ["id does not match"]))
    return with_defaults(data)


def is_unfinished(run: dict) -> bool:
    return run.get("state") not in TERMINAL


def needs_visit(run: dict) -> bool:
    """A run the masters pass walks: unfinished, or finished with its last sync still owed (retry and report)."""
    return is_unfinished(run) or (run.get("state") == "finished" and bool(run.get("sync_pending")))


HEARTBEAT_FILE = "masters-heartbeat"
HEARTBEAT_STALE = 900  # an unfinished run and a heartbeat older than this: the masters pass is not running


def heartbeat_stale(runs: list[dict], beat: int | None, stamp: int) -> bool:
    """True when some run is unfinished and the masters pass has not completed for 15 minutes. A run made after the last
    heartbeat counts from its own creation, so a new run is not reported before the pass had a minute to see it."""
    created = [run["created_at"] for run in runs if is_unfinished(run) and stage_chain.is_int(run.get("created_at"))]
    if not created:
        return False
    reference = max(beat if stage_chain.is_int(beat) else 0, max(created))
    return stamp - reference > HEARTBEAT_STALE


def prune_runs(runs: list[dict], config: dict, stamp: int) -> int:
    """Finished or cancelled runs not touched for `retention_chains_days` (default 90, as for chains) move to `archive/`
    outside `masters/`. Returns how many moved."""
    days = config.get("retention_chains_days", stage_chain_store.RETENTION_DEFAULTS["retention_chains_days"])
    moved = 0
    for run in runs:
        if run.get("state") in TERMINAL and stage_chain.is_int(run.get("updated_at")) and stamp - run["updated_at"] > days * 86400:
            target = stage_chain_store.state_dir() / "archive"
            with contextlib.suppress(OSError):
                stage_result.private_dir(target)
                os.replace(master_path(run["master_id"]), target / f"{run['master_id']}.json")
                moved += 1
    return moved
