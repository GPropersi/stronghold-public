#!/usr/bin/env python3
"""The start queue as plain data: what each entry waits for, why it has not started, and what holds the whole queue.

Every reader of the queue (the tick, `chain-queue`, `plans-now`, the later dashboard tab) goes through `queue_view` and
`queue_hold`, so they all give the same answer for the same saved state. Nothing here writes a file, calls GitHub or
starts anything: proof of a merge is read from saved files only. This module imports neither `stage_chain_cli` nor
`stage_chain_overview`. The document's shape and validation live in `stage_chain_queue_doc`.
"""

from __future__ import annotations

import json
from pathlib import Path

import plan_deps
import plan_lifecycle
import plan_parse
import stage_chain
import stage_chain_queue_doc
import stage_chain_store as store
import stage_chain_text as text
import stage_chain_usage as stage_usage
import stage_chain_usage_hold as usage_hold
import stage_result
import stronghold_landed

FINISHED, WAITING, STOPPED, NOT_STARTED = "finished", "waiting", "stopped", "not-started"
STOPPED_CHAIN_STATES = ("cancelled", "needs-user", "blocked", "parked")
STOPPED_RUN_STATES = ("cancelled", "needs-user")
HOLD_CODES = ("unreadable", "kill_switch", "config_invalid", "not_live", "usage_limit", "daily_limit", "alerts_unproven",
              "starting", "release_owed", "no_slot", "bare_master")  # every code `queue_hold_reason` can return
HOLD_ALERTS = "no test alert was delivered in the last 30 days (make chain-ping)"


# ----------------------------------------------------------------------------- reading proof of a merge

class PlanReader:
    """What the dependency check needs from the plan files. Tests use a fake; the real one reads saved files only."""

    def is_completed(self, plan: str) -> bool:
        raise NotImplementedError

    def merge_proven(self, plan: str) -> bool:
        raise NotImplementedError


class RealPlanReader(PlanReader):
    """Reads the plans store: where a plan lives, its split manifest, the landing records and the master steps that
    name it. Any doubt (unreadable, ambiguous, missing) is "not proven" and "not completed"."""

    def __init__(self) -> None:
        self._no_pr: set[str] | None = None

    def find(self, plan: str) -> Path | None:
        try:
            bucket, name = stage_result.split_plan_arg(plan)
            return stage_result.find_plan(bucket, name)
        except (stage_result.Usage, stage_result.Ambiguous, OSError):
            return None

    def is_completed(self, plan: str) -> bool:
        path = self.find(plan)
        return path is not None and path.parent.parent.name == "completed"

    def merge_proven(self, plan: str) -> bool:
        path = self.find(plan)
        if path is None:
            return False
        try:
            return self._landed(path) or self._manifest_merged(path) or self._master_merged(path) \
                or self._named_by_merged_step(path)
        except Exception:  # noqa: BLE001 - an unreadable file is "not proven", never "proven"
            return False

    def no_pr_buckets(self) -> set[str]:
        if self._no_pr is None:
            plans = plan_lifecycle.Store(stage_result.stronghold_root())
            self._no_pr = set(plans.ctx.cfg["fixed_buckets"].values())
        return self._no_pr

    @staticmethod
    def _landed(path: Path) -> bool:
        bucket = path.parents[2].name
        branch = stage_result.plan_branch(path) or ""
        return bucket == "stronghold" and stronghold_landed.is_landing_branch(branch) \
            and stronghold_landed.is_plan_landed(path, branch, bucket, path.stem)

    @staticmethod
    def _manifest_merged(path: Path) -> bool:
        rows = stage_result.read_manifest(path)
        return rows is not None and stage_result.all_merged(rows)

    def _master_merged(self, path: Path) -> bool:
        return plan_lifecycle.master_phases_merged(path, path.parents[2].name in self.no_pr_buckets())

    def _named_by_merged_step(self, path: Path) -> bool:
        """A step of a master in the same topic folder whose Sub-plan is this plan and whose Status reads merged or higher
        (`moved` is not a merge)."""
        for master in sorted(path.parent.glob("*.md")):
            if master != path and self._step_merged(master, path):
                return True
        return False

    def _step_merged(self, master: Path, target: Path) -> bool:
        try:
            doc = plan_parse.parse_plan(master)
            if plan_parse.reconcile_skip_reason(doc, master) is not None:
                return False
            lines = master.read_text(encoding="utf-8").splitlines()
            no_pr = master.parents[2].name in self.no_pr_buckets()
            for step in [*doc.steps, *plan_deps.lettered_steps(lines)]:
                link = step.sub_plan_link
                found = plan_parse.resolve_link(master, link) if link and link.strip().lower() != "none" else None
                if found is None or found.path is None or found.path.stem != target.stem \
                        or found.path.parents[2].name != target.parents[2].name:
                    continue
                rank = plan_deps.status_rank(step.status, plan_deps.step_no_pr(no_pr, master, doc, step))
                if plan_deps.RANKS["merged"] <= rank < plan_deps.MOVED_RANK:
                    return True
        except (OSError, UnicodeDecodeError, ValueError):
            return False
        return False


class NoGitPlanReader(RealPlanReader):
    """`RealPlanReader` for a read-only page: the landing proof reads the records as files and never starts git.

    Every other path of the parent is subprocess-free (plans store reads, split manifest, master steps, frontmatter; the
    one `subprocess.run` in `plan_lifecycle` is `Store.run_gh`, which none of them calls), so overriding `_landed` is
    enough. It copies the rule of `stronghold_landed.is_plan_landed` (protected, not edited): the records of the git
    common dir of the checkout holding the plan file, schema 1, not reverted, exact `branch` and `<bucket>/<stem>` match.
    Anything unresolvable or unreadable is "not landed" (fail closed)."""

    @staticmethod
    def _landed(path: Path) -> bool:
        bucket = path.parents[2].name
        branch = stage_result.plan_branch(path) or ""
        if bucket != "stronghold" or not stronghold_landed.is_landing_branch(branch):
            return False
        try:
            root = stronghold_landed.plan_root(path)
        except IndexError:
            return False
        return NoGitPlanReader._has_record(NoGitPlanReader._common_dir(root), branch, f"{bucket}/{path.stem}")

    @staticmethod
    def _common_dir(root: Path) -> Path | None:
        """The git common dir of the checkout at `root`: `.git` itself, or the target of a `gitdir:` file (a linked
        worktree) redirected by its `commondir` file. None when any of it cannot be read."""
        try:
            dot_git = root / ".git"
            if dot_git.is_dir():
                return dot_git
            line = dot_git.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return None
            git_dir = (root / line[len("gitdir:"):].strip()).resolve()
            if not git_dir.is_dir():
                return None
            pointer = git_dir / "commondir"
            if not pointer.is_file():
                return git_dir
            common = (git_dir / pointer.read_text(encoding="utf-8").strip()).resolve()
            return common if common.is_dir() else None
        except (OSError, UnicodeDecodeError):
            return None

    @staticmethod
    def _has_record(common: Path | None, branch: str, plan: str) -> bool:
        if common is None:
            return False
        try:
            files = sorted((common / "stronghold-gate").glob("landed-*.json"))
        except OSError:
            return False
        for file in files:
            try:
                record = json.loads(file.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and record.get("schema") == stronghold_landed.SCHEMA \
                    and not record.get("reverted") and record.get("branch") == branch and record.get("plan") == plan:
                return True
        return False


# ----------------------------------------------------------------------------- one dependency

def _newest(items: list[dict], id_key: str) -> dict:
    return max(items, key=lambda item: (item["created_at"], item[id_key]))


def _not_yet(plan: str, proven: bool, reader: PlanReader) -> tuple[str, str]:
    if proven:
        return FINISHED, "its merge is proven"
    if reader.is_completed(plan):
        return WAITING, "it is under completed/ but nothing proves it merged yet"
    return NOT_STARTED, "it has not been started"


def dependency_state(dep: dict, chains: list[dict], runs: list[dict], plan_reader: PlanReader) -> tuple[str, str]:
    """(`finished` | `waiting` | `stopped` | `not-started`, plain reason) of one thing an entry waits for. Read from
    saved files only. A plan is judged by its newest chain and a master by its newest run; a stopped one counts as
    finished only when its merge is proven (a finished build moves to completed/ before push and merge, so that alone
    proves nothing). `review_only` and `shadow` chains are ignored: they finish without a merge."""
    bucket, name = stage_chain_queue_doc.split_ref(dep["plan"])
    if dep["kind"] == "master":
        found = [r for r in runs if (r.get("repo"), r.get("plan")) == (bucket, name)]
        return _judge(dep["plan"], found, "master_id", "run", STOPPED_RUN_STATES, plan_reader,
                      proof_states=())
    found = [c for c in chains if (c.get("repo"), c.get("plan")) == (bucket, name)
             and c.get("review_only") is not True and c.get("shadow") is not True]
    return _judge(dep["plan"], found, "chain_id", "chain", STOPPED_CHAIN_STATES, plan_reader,
                  proof_states=("finished",))


def _judge(plan: str, found: list[dict], id_key: str, noun: str, stopped: tuple[str, ...], reader: PlanReader,
           proof_states: tuple[str, ...]) -> tuple[str, str]:
    proven = any(item.get("state") in proof_states for item in found) or reader.merge_proven(plan)
    if not found:
        return _not_yet(plan, proven, reader)
    newest = _newest(found, id_key)
    state = newest["state"]
    if state == "finished":
        return FINISHED, f"{noun} {newest[id_key]} finished"
    if state in stopped:
        if proven:
            return FINISHED, f"its merge is proven ({noun} {newest[id_key]} is {state})"
        return STOPPED, f"{noun} {newest[id_key]} is {state} and nothing proves the plan merged"
    return WAITING, f"{noun} {newest[id_key]} is {state}"


# ----------------------------------------------------------------------------- the global hold

def _launchless_master(run: dict, chains: list[dict]) -> bool:
    """A queue-started master run that has never had a chain and can still start one by itself: it is `reviewing`, or it
    is `idle` and no masters pass has yet found it waiting. A run a pass found waiting, one in `step` with no chain (a
    step carried on by hand) and one in `needs-user` or over never hold the queue."""
    if "queue_entry" not in run or run.get("chain_id") or run.get("chains"):
        return False
    parents = (chain.get("parent") for chain in chains)
    if any(isinstance(item, dict) and item.get("master_id") == run.get("master_id") for item in parents):
        return False
    state = run.get("state")
    return state == "reviewing" or (state == "idle" and not run.get("waiting_seen"))


def _names(items: list[str]) -> str:
    return ", ".join(items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")


def _usage_times(when: str, unknown: bool, view: dict | None, stamp: int) -> str:
    """The inside of a queue usage reason: what the limit waits for, the next try (an unknown reset only) and when trying
    ends. A damaged record (no view) keeps the text without times."""
    if view is None:
        return when
    tries = f"tries until {text.usage_time(view['ends_at'], stamp)}"
    if unknown:
        return f"{when}; {text.try_clause(view['next_try'], stamp, view['off'])}; {tries}"
    return f"{when}; {tries}"


def _pending_reason(chain: dict, view: dict | None, stamp: int) -> str:
    """The queue's reason while this held chain's usage resume is owed or retried."""
    plan = f"{chain['repo']}/{chain['plan']}"
    end = text.usage_time(stage_chain.usage_week_end(chain, stamp), stamp)
    reset = chain.get("usage_reset_at")
    off = view["off"] if view is not None else store.read_off() is not False
    if chain.get("usage_refused") is not None and stage_chain.is_int(reset) and stamp >= reset + stage_chain.USAGE_HOLD:
        again = text.OFF_TEXT if off else "retried every minute"
        return f"a usage resume is waiting ({plan}; {again}; tries until {end})"
    tried = stage_chain.usage_next_try(chain, view["next_probe"] if view is not None else None, stamp)
    mid = "" if tried is None else f"; {text.try_clause(tried, stamp, off)}"
    return f"a usage resume is waiting ({plan}{mid}; tries until {end})"


def _held_by_model(chain: dict, stages: dict[str, int], stamp: int) -> bool:
    """Does a model usage limit hold the stage a `starting` or `waiting-capacity` chain wants (its `from_stage`, or the
    stage of its queued launch)? A `waiting-capacity` chain with no readable intent holds the queue."""
    if chain.get("state") == "starting":
        stage = chain.get("from_stage")
    else:
        intent = chain.get("intent")
        stage = intent.get("stage") if isinstance(intent, dict) else None
    until = stages.get(stage) if isinstance(stage, str) else None
    return stage_chain.is_int(until) and stamp < until


def queue_hold(chains: list[dict], runs: list[dict], unreadable: list[str], stamp: int) -> str | None:
    """Why the whole queue holds, in plain words, or None: the text of `queue_hold_reason`. The one function the tick,
    `chain-queue` and `plans-now` share."""
    found = queue_hold_reason(chains, runs, unreadable, stamp)
    return found[1] if found else None


def queue_hold_reason(chains: list[dict], runs: list[dict], unreadable: list[str],
                      stamp: int) -> tuple[str, str] | None:
    """Why the whole queue holds as `(code, plain words)`, or None. The code is one of `unreadable`, `kill_switch`,
    `config_invalid`, `not_live`, `usage_limit`, `daily_limit`, `alerts_unproven`, `starting`, `release_owed`, `no_slot`,
    `bare_master`; the website words its own text from it.
    `unreadable` names the chain and master-run files or folders that could not be read: any name holds everything,
    because the dependency check would otherwise fall back to an older chain or to none. The rest is saved state only;
    repo capacity is checked by the tick alone. A model-specific usage limit is per entry (`queue_view`), not here; a
    `starting` or `waiting-capacity` chain that one holds holds only that model's stages, not the queue."""
    if unreadable:
        return "unreadable", f"these chain or master run files cannot be read: {_names(sorted(unreadable))}"
    if store.read_off() is not False:
        return "kill_switch", "the kill switch is set (or cannot be checked)"
    config = store.load_config()
    if config.get("valid") is not True:
        return "config_invalid", f"config.json is not valid: {config.get('problem', 'unreadable')}"
    if store.read_mode() != "live":
        return "not_live", "the mode is not live (make chain-live turns it on)"
    until = usage_hold.usage_hold_until()
    if stage_chain.is_int(until) and stamp < until:
        when = "no reset time is known" if until >= usage_hold.HOLD_FOREVER else f"until {text.usage_time(until, stamp)}"
        return "usage_limit", f"a usage limit holds every launch ({_usage_times(when, until >= usage_hold.HOLD_FOREVER, stage_usage.hold_view(chains, stamp), stamp)})"
    launches, running = store.global_counts(chains, "", stamp)
    limit = stage_chain.LIMITS["max_launches_per_day"]
    if launches >= limit:
        return "daily_limit", f"the daily launch limit is reached ({launches} of {limit} in 24 hours)"
    if not store.alerts_proven(stamp):
        return "alerts_unproven", HOLD_ALERTS
    stages = usage_hold.usage_hold_stages()
    starting = sorted(c["chain_id"] for c in chains
                      if c.get("state") in ("starting", "waiting-capacity") and not _held_by_model(c, stages, stamp))
    if starting:
        return "starting", f"chain {starting[0]} is still starting or waiting for room"
    pending = sorted((c for c in chains if stage_chain.resume_pending(c, stamp)), key=lambda c: c["chain_id"])
    if pending:
        return "release_owed", _pending_reason(pending[0], stage_usage.hold_view(chains, stamp), stamp)
    slots = config.get("max_active") if stage_chain.is_int(config.get("max_active")) else stage_chain.LIMITS["max_active"]
    if running >= slots:
        return "no_slot", f"no free slot ({running} of {slots} chained sessions running)"
    bare = sorted(run["master_id"] for run in runs if _launchless_master(run, chains))
    if bare:
        return "bare_master", f"master run {bare[0]} has not started its first chain yet"
    return None


# ----------------------------------------------------------------------------- the view

def _stage_of(entry: dict) -> str:
    """The stage an entry starts at, for the per-stage usage hold: a request starts at plan-creator, a master with its
    review, and no stage at all at plan-reviewer."""
    return entry["from_stage"] or usage_hold.PLAN_REVIEWER


def _mark_text(label: str, mark: dict, stamp: int) -> str:
    return f"{label}: {mark['reason']} ({text.usage_time(mark['at'], stamp)})"


def _stage_usage_hold(stage: str, until: int | None, view: dict | None, stamp: int) -> str | None:
    """The reason a model-specific usage limit holds this entry's start stage, or None."""
    if not stage_chain.is_int(until) or stamp >= until:
        return None
    when = "no reset time is known" if until >= usage_hold.HOLD_FOREVER else f"until {text.usage_time(until, stamp)}"
    return f"{stage} is held by a usage limit ({_usage_times(when, until >= usage_hold.HOLD_FOREVER, view, stamp)})"


def entry_usage_hold(entry: dict, chains: list[dict], stamp: int) -> str | None:
    """The reason a model-specific usage limit holds the stage this entry starts at, or None. The tick asks this for the
    entry it is about to start, so it gives the same answer as the row `queue_view` builds."""
    stage = _stage_of(entry)
    view = stage_usage.hold_view(chains, stamp)
    return _stage_usage_hold(stage, usage_hold.usage_hold_stages().get(stage), view, stamp)


def _row(position: int, entry: dict, waits: list[dict], usage: str | None, stamp: int) -> tuple[dict, list[str], str]:
    """(row without a status, every reason that applies, the status by precedence)."""
    reasons: list[str] = []
    refused, user_hold = entry["refused"], entry["hold"]
    unmet = [w for w in waits if w["state"] != FINISHED]
    stopped = [w for w in unmet if w["state"] == STOPPED]
    if refused is not None:
        reasons.append(f"refused: {refused['reason']} (exit {refused['code']})")
    if user_hold:
        reasons.append(f"held by you: {user_hold}")
    reasons += [f"waits for {w['plan']}: {w['reason']}" for w in unmet]
    if usage is not None:
        reasons.append(usage)
    if entry["last_hold"] is not None:
        reasons.append(_mark_text("the watcher last held the queue here", entry["last_hold"], stamp))
    if refused is not None:
        status = "refused"
    elif user_hold or usage is not None:
        status = "held"
    elif stopped:
        status = "blocked-dependency"
    elif unmet:
        status = "waiting"
    else:
        status = "ready"
    row = {"position": position, "id": entry["id"], "kind": entry["kind"], "plan": entry["plan"],
           "from_stage": entry["from_stage"], "request": entry["request"], "waits_for": waits,
           "hold": user_hold, "refused": refused, "added_at": entry["added_at"]}
    return row, reasons, status


def saved_queue_view(chains: list[dict], runs: list[dict], unreadable: list[str], stamp: int) -> dict:
    """`queue_view` of the saved queue file with the queue hold: the one composition `chain-queue list` and `plans-now` share."""
    found, damaged = store.read_queue()
    hold = queue_hold(chains, runs, unreadable, stamp)
    return queue_view(found, damaged, chains, runs, RealPlanReader(), hold, stamp)


def is_tick_candidate(row: dict) -> bool:
    """Would the tick try to start this row? Only a `ready` row. An entry a model usage limit holds is `held`, so the tick
    passes over it to the next candidate; it keeps its place and becomes `ready` once its limit clears."""
    return row["status"] == "ready"


def queue_view(doc: dict | None, damaged: bool, chains: list[dict], runs: list[dict], plan_reader: PlanReader,
               hold: str | None, stamp: int) -> dict:
    """`{"damaged", "held", "rows"}`: one row per entry in queue order with a `status` (refused, held, blocked-dependency,
    waiting or ready, in that precedence) and a `why` naming every reason that applies, so a hold never hides a refusal.
    The first `ready` row is the one the tick would start; while `hold` is set it stays `ready` and says it is held by
    the queue. A damaged queue has no rows, so nothing is ready. The same queue and states always give the same rows."""
    if damaged or doc is None:
        return {"damaged": True, "held": hold, "rows": []}
    stage_holds = usage_hold.usage_hold_stages()
    view = stage_usage.hold_view(chains, stamp)
    rows: list[dict] = []
    first_ready = True
    for position, entry in enumerate(doc["entries"], start=1):
        waits = [{"plan": dep["plan"], "state": state, "reason": why}
                 for dep in entry["waits_for"] for state, why in [dependency_state(dep, chains, runs, plan_reader)]]
        stage = _stage_of(entry)
        usage = _stage_usage_hold(stage, stage_holds.get(stage), view, stamp)
        row, reasons, status = _row(position, entry, waits, usage, stamp)
        if status == "ready":
            if first_ready:
                first_ready = False
                reasons.append(f"held by the queue: {hold}" if hold else "ready to start")
            else:
                reasons.append("waits its turn")
        if status == "refused":
            reasons.append(f"make chain-queue-release ID={entry['id']} to retry, or make chain-queue-rm ID={entry['id']} "
                           "to drop the entry")
        rows.append({**row, "status": status, "why": "; ".join(reasons)})
    return {"damaged": False, "held": hold, "rows": rows}
