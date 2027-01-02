"""The web-safe queue payload and the Board's running-chain marks (read only).

`queue_payload` groups the plans the same way `make plans-now` does (needs you, running now, next) and words every row from
structured fields with fixed phrases, so no session id, chain or queue id, file path, command or free text written by a user or
an error can reach the website. `board_marks` says which Board steps and plans have an active chain. Nothing here writes a
file, takes a lock, calls GitHub or starts a program: the state is read through `ChainState` (and the store readers the
queue code uses), and landing proof is read from files (`NoGitPlanReader`). Never call `ensure_state`, `locked`,
`should_log`, `append_events`, any writer, `RealSource.load`, `saved_queue_view`, `read_state_named` or anything that reads
the webhook file. Imports no server code."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan_lifecycle  # noqa: E402
import plan_pr_link  # noqa: E402
import stage_chain  # noqa: E402
import stage_chain_master as masters  # noqa: E402
import stage_chain_overview as ov  # noqa: E402
import stage_chain_queue as squeue  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_chain_text as text  # noqa: E402
import stage_chain_usage as usage  # noqa: E402
import stage_chain_usage_hold as usage_hold  # noqa: E402
import stage_chain_windows as cw  # noqa: E402
import stage_result  # noqa: E402

GENERIC = "the terminal has the details"
STOPPED_NEEDS_YOU = f"stopped and needs you; {GENERIC}"
USAGE_HELD = "held by a usage limit"
# the states `text.next_action` checks for a usage hold: a chain in one of them may be held by a usage limit
USAGE_STATES = ("usage-limited", "starting", "running", "waiting-capacity", "waiting-retry", "waiting-merge",
                "waiting-ui-push", "main-watch")
STAGE_WORDS = {**text.CHAIN_WHERE, "pr-review-fixer": "fixing the PR", "after-merge": "after-merge checks"}
CHAIN_REASONS = {
    "waiting-user": "a session is asking you a question",
    "waiting-ui-push": "UI screenshots wait for your approval",
    "needs-user": STOPPED_NEEDS_YOU,
    "blocked": STOPPED_NEEDS_YOU,
    "parked": "parked; resume it from the terminal",
    "usage-limited": USAGE_HELD,
    "waiting-capacity": "waiting for host memory",
    "waiting-retry": "will retry shortly",
    "main-watch": "watching main after the merge",
    "running": "",
    "starting": "",
}
RUN_REASONS = {
    "reviewing": "the master's review runs by itself",
    "step": "waiting for the step's chain",
    "idle": "the next step starts by itself",
    "needs-user": STOPPED_NEEDS_YOU,
}
HOLD_WORDS = {  # queue hold code -> fixed phrase; None: normal operation, never shown as a hold
    "unreadable": "some chain or master files cannot be read",
    "kill_switch": "the kill switch is set",
    "config_invalid": "the chain config is not valid",
    "not_live": "chains are not in live mode",
    "usage_limit": "a usage limit holds every launch",
    "daily_limit": "the daily launch limit is reached",
    "alerts_unproven": "no test alert was delivered in the last 30 days",
    "starting": None,
    "release_owed": "a chain released from a usage limit is owed the next free slot",
    "no_slot": None,
    "bare_master": "a master run has not started its first chain yet",
}
REFUSED_WORDS = {3: "refused; the plan was not found", 10: "refused; the plan already has an active chain",
                 18: "refused; the start failed"}
REFUSED_GENERIC = f"refused; {GENERIC}"
DEPENDENCY_WORDS = {squeue.WAITING: "still in progress", squeue.NOT_STARTED: "not started"}
DEPENDENCY_GENERIC = "not done yet"


class ChainState(Protocol):
    """The read-only reads of the chain state this module needs. `queue_hold_reason`, `queue_view` and the title and
    dependency lookups read the store, the config and `stage_result.plans_dir()` directly, so a fake here does not isolate
    a test: every test sets the hermetic environment too."""

    def exists(self) -> bool: ...

    def chains(self) -> tuple[list[dict], list]: ...

    def runs(self) -> tuple[list[dict], list]: ...

    def queue(self) -> tuple[dict | None, bool]: ...

    def kill_switch(self) -> bool: ...

    def usage_hold_until(self) -> int | None: ...

    def hold_view(self, chains: list[dict], now: int) -> dict | None: ...


class FileChainState:
    """`ChainState` over the saved files. Every method is a pure read."""

    def exists(self) -> bool:
        return stage_result.state_dir().is_dir()

    def chains(self) -> tuple[list[dict], list]:
        return store.load_chains()

    def runs(self) -> tuple[list[dict], list]:
        return masters.load_runs()

    def queue(self) -> tuple[dict | None, bool]:
        return store.read_queue()

    def kill_switch(self) -> bool:
        return store.read_off() is not False

    def usage_hold_until(self) -> int | None:
        return usage_hold.usage_hold_until()

    def hold_view(self, chains: list[dict], now: int) -> dict | None:
        return usage.hold_view(chains, now)


# ----------------------------------------------------------------------------- reads

def read_named(state: ChainState) -> tuple[list[dict], list[dict], list[str]]:
    """(chains, runs, unreadable): the good chain and master-run files and the names of what could not be read
    (`chains/<file>`, `masters/<file>`, or `chains/` itself when the loader raises `StoreError`), as `read_state_named` but
    silent. Any other exception is a failure of the read itself and propagates."""
    chains: list[dict] = []
    runs: list[dict] = []
    unreadable: list[str] = []
    for label, loader, out in (("chains", state.chains, chains), ("masters", state.runs, runs)):
        try:
            good, bad = loader()
        except store.StoreError:  # an unreadable folder is reported as damaged, never as "no chains"
            unreadable.append(f"{label}/")
            continue
        out.extend(good)
        unreadable.extend(f"{label}/{name}" for name, _why in bad)
    return chains, runs, unreadable


class PlanLookup:
    """Plan titles and paths for one payload. A plan counts only when `find_plan` finds one file that lies inside the plans
    folder; a failed lookup (two plans with one name, a symlink leaving the folder) shows only the plan name."""

    def __init__(self, plans_dir: Path) -> None:
        self.plans_dir = plans_dir
        self.paths: dict[tuple[str, str], Path | None] = {}

    def path(self, repo: str, plan: str) -> Path | None:
        key = (repo, plan)
        if key not in self.paths:
            try:
                found = stage_result.find_plan(repo, plan)
            except Exception:  # noqa: BLE001 - Ambiguous, OSError: the plan shows as its name
                found = None
            self.paths[key] = found if found is not None and plan_lifecycle.inside(found, self.plans_dir) else None
        return self.paths[key]

    def title(self, repo: str, plan: str) -> str:
        return text.plan_title(repo, plan) if self.path(repo, plan) is not None else plan

    def title_of_ref(self, ref: str) -> str:
        repo, _, plan = ref.partition("/")
        return self.title(repo, plan)


def safe_facts(facts: list[dict], lookup: PlanLookup) -> list[dict]:
    return [f for f in facts if lookup.path(f["bucket"], f["stem"]) is not None]


# ----------------------------------------------------------------------------- words for one chain or run

def usage_held(chain: dict, hold: dict | None) -> bool:
    """The terminal's rule: the chain is in a state the hold covers, does not wait on the user, and the usage hold has
    something to say about it (`usage_hold_text`; its text is never copied). A damaged usage record gives no hold view."""
    return chain.get("state") in USAGE_STATES and not cw.waits_on_user(chain) \
        and text.usage_hold_text(hold, chain) is not None


def split_phrase(chain: dict) -> str | None:
    held = stage_chain.split_hold_of(chain)
    if held is None:
        return None
    return "a PR split needs you" if held["needs_user"] else "a merged part is done; the next part is waiting"


def chain_reason(chain: dict, hold: dict | None) -> str:
    if usage_held(chain, hold):
        return USAGE_HELD
    split = split_phrase(chain)
    if split is not None:
        return split
    state = chain.get("state")
    if state == "waiting-merge":
        return "PR ready to merge" if cw.waits_on_user(chain) else "PR open, checks running"
    return CHAIN_REASONS.get(state, GENERIC)


def chain_pill(chain: dict, hold: dict | None) -> str:
    """The word of a chain that does not wait on the user: held, waiting or running."""
    if chain.get("state") == "usage-limited" or usage_held(chain, hold):
        return "held"
    held = stage_chain.split_hold_of(chain)
    if chain.get("state") in ("waiting-capacity", "waiting-retry") or (held is not None and not held["needs_user"]):
        return "waiting"
    return "running"


def run_reason(run: dict, chain: dict | None, hold: dict | None) -> str:
    """A master run's reason: its newest live chain's split hold or usage hold first (unless the run needs you)."""
    if chain is not None and run.get("state") != "needs-user":
        if usage_held(chain, hold):
            return USAGE_HELD
        split = split_phrase(chain)
        if split is not None:
            return split
    return RUN_REASONS.get(run.get("state"), GENERIC)


def stage_word(chain: dict | None) -> str:
    return STAGE_WORDS.get(chain.get("link"), "working") if chain is not None else ""


def step_word(run: dict | None, lookup: PlanLookup) -> str:
    if run is None or lookup.path(run["repo"], run["plan"]) is None:
        return ""
    if run.get("step"):
        return f"step {run['step']} of {text.step_total(run)}"
    return "reviewing the master" if run.get("state") == "reviewing" else ""


def safe_link(chain: dict | None) -> str:
    link = (chain or {}).get("pr_url")
    return link if isinstance(link, str) and plan_pr_link.PR_URL_RE.fullmatch(link) else ""


def owner_row(key: str, group: dict, live: ov.LiveSelection, hold: dict | None, now: int, lookup: PlanLookup,
              needs: bool) -> dict:
    driver, chain, run = live.driver, live.chain, live.run
    if "master_id" in driver:
        reason = run_reason(driver, chain, hold)
        word = chain_pill(chain, hold) if chain is not None else "running"
    else:
        reason = chain_reason(driver, hold)
        word = chain_pill(chain if chain is not None else driver, hold)
    since = ov.since_of(driver, now)
    return {"title": lookup.title(group["repo"], group["plan"]), "plan": key, "repo": group["repo"], "stage": stage_word(chain),
            "step": step_word(run, lookup), "pill": "needs you" if needs else word, "reason": reason, "since": since,
            "age": text.age(now - since), "pr_url": safe_link(chain)}


# ----------------------------------------------------------------------------- the next rows

def next_reasons(row: dict, position: int, first_startable: int | None, hold_code: str | None, chains: list[dict], now: int,
                 lookup: PlanLookup) -> list[str]:
    if row["status"] == "ready":
        if position != first_startable:
            return ["waits its turn"]
        return ["waits for the queue hold to clear" if hold_code is not None else "starts when a slot is free"]
    reasons: list[str] = []
    if row["refused"] is not None:
        reasons.append(REFUSED_WORDS.get(row["refused"].get("code"), REFUSED_GENERIC))
    if row["hold"]:
        reasons.append("held by you")
    for wait in row["waits_for"]:
        if wait["state"] == squeue.FINISHED:
            continue
        title = lookup.title_of_ref(wait["plan"])
        if wait["state"] == squeue.STOPPED:
            reasons.append(f"a plan it waits for has stopped: {title}")
        else:
            reasons.append(f"waits for {title} ({DEPENDENCY_WORDS.get(wait['state'], DEPENDENCY_GENERIC)})")
    if squeue.entry_usage_hold(row, chains, now) is not None:
        reasons.append(USAGE_HELD)
    return reasons


def next_rows(view: dict, hold_code: str | None, chains: list[dict], now: int, lookup: PlanLookup) -> list[dict]:
    rows = view.get("rows") or []
    first_startable = next((r["position"] for r in rows if squeue.is_tick_candidate(r)), None)
    out: list[dict] = []
    for row in rows:
        repo = row["plan"].partition("/")[0]
        out.append({"position": row["position"], "title": lookup.title_of_ref(row["plan"]), "plan": row["plan"], "repo": repo,
                    "kind": row["kind"], "status": row["status"],
                    "reasons": next_reasons(row, row["position"], first_startable, hold_code, chains, now, lookup) or [GENERIC]})
    return out


# ----------------------------------------------------------------------------- the payload

def empty_payload(now: int) -> dict:
    return {"generated_at": now, "chain_state": "ok", "kill_switch": False, "usage_hold": None, "queue_held": None,
            "queue_damaged": False, "needs_you": [], "running": [], "next": []}


def usage_notice(state: ChainState, now: int) -> dict | None:
    until = state.usage_hold_until()
    if not stage_chain.is_int(until) or (until < usage_hold.HOLD_FOREVER and until <= now):
        return None
    return {"until": None if until >= usage_hold.HOLD_FOREVER else text.usage_time(until, now)}


def queue_payload(state: ChainState, plans_dir: Path, now: int) -> dict:
    """The Queue view's data. A missing state dir gives empty lists and reads nothing else; damaged files give
    `chain_state: "damaged"` with every readable row still returned."""
    out = empty_payload(now)
    if not state.exists():
        out["chain_state"] = "missing"
        return out
    chains, runs, unreadable = read_named(state)
    try:
        doc, queue_damaged = state.queue()
    except Exception:  # noqa: BLE001 - an unreadable queue is a damaged one, never an empty one
        doc, queue_damaged = None, True
    out["kill_switch"] = state.kill_switch()
    out["usage_hold"] = usage_notice(state, now)
    hold = squeue.queue_hold_reason(chains, runs, unreadable, now)
    hold_code, hold_text = hold if hold else (None, None)
    out["queue_held"] = HOLD_WORDS.get(hold_code, GENERIC) if hold_code is not None else None
    out["queue_damaged"] = bool(queue_damaged)
    if unreadable or queue_damaged:
        out["chain_state"] = "damaged"
    lookup = PlanLookup(plans_dir)
    facts, _bad = ov.scan_plans(plans_dir)
    view = squeue.queue_view(doc, bool(queue_damaged), chains, runs, squeue.NoGitPlanReader(), hold_text, now)
    hold_now = state.hold_view(chains, now)
    overview = ov.overview(chains, runs, None, safe_facts(facts, lookup), now, (), unreadable, {}, hold_now, view)
    groups = cw.owner_groups(chains, runs)
    needs, running = [], []
    for name, rows in (("needs_you", needs), ("running", running)):
        rows.extend(group_rows(overview[name], groups, hold_now, now, lookup, name == "needs_you"))
    needs.extend(r for r in group_rows(overview["recently_done"], groups, hold_now, now, lookup, True, waiting_only=True))
    needs.sort(key=lambda r: (r["since"], r["plan"]))
    out["needs_you"], out["running"] = needs, running
    out["next"] = next_rows(view, hold_code, chains, now, lookup)
    return out


def group_rows(rows: list[dict], groups: dict, hold: dict | None, now: int, lookup: PlanLookup, needs: bool,
               waiting_only: bool = False) -> list[dict]:
    """The web rows of the overview rows `rows`, found by their owner key. `waiting_only` keeps the rows whose driver waits
    on the user (a finished plan whose PR still waits for you)."""
    out: list[dict] = []
    for row in rows:
        group = groups.get(row["plan"])
        if group is None:
            continue
        live = ov.live_selection(group, now)
        if live.driver is None or (waiting_only and not cw.waits_on_user(live.driver)):
            continue
        out.append(owner_row(row["plan"], group, live, hold, now, lookup, needs))
    return out


# ----------------------------------------------------------------------------- the Board marks

def board_marks(state: ChainState, now: int) -> dict:
    """`{"status": "ok" | "missing" | "unavailable", "steps": {(bucket, stem, step): mark}, "plans": {(bucket, stem): mark}}`
    with `mark = {"stage", "waits_on_you", "pill"}`. Any failure is `unavailable` with empty marks, never an exception."""
    try:
        return marks_of(state, now)
    except Exception as exc:  # noqa: BLE001 - the Board never fails over its marks
        print(f"plans_queue: board marks unavailable ({type(exc).__name__})", file=sys.stderr)
        return {"status": "unavailable", "steps": {}, "plans": {}}


def mark_key(chain: dict) -> tuple | None:
    """The Board key a chain marks: its master's step, its own plan, or nothing (a master's review)."""
    parent = chain.get("parent")
    if isinstance(parent, dict):
        step = parent.get("step")
        if chain.get("review_only") is True or step is None:
            return None
        return (parent.get("master_repo"), parent.get("master"), str(step))
    return (chain["repo"], chain["plan"])


def marks_of(state: ChainState, now: int) -> dict:
    if not state.exists():
        return {"status": "missing", "steps": {}, "plans": {}}
    chains, runs, unreadable = read_named(state)
    hold = state.hold_view(chains, now)
    practice = {run["master_id"] for run in runs if run.get("practice")}
    best: dict[tuple, tuple[tuple, dict]] = {}
    for chain in chains:
        parent = chain.get("parent")
        if chain.get("state") in stage_chain.TERMINAL or chain.get("shadow") \
                or (isinstance(parent, dict) and parent.get("master_id") in practice):
            continue
        key = mark_key(chain)
        if key is None:
            continue
        waits = cw.waits_on_user(chain)
        mark = {"stage": stage_word(chain), "waits_on_you": waits, "pill": "needs you" if waits else chain_pill(chain, hold)}
        rank = (waits, *cw._age_order(chain, "chain_id"))
        if key not in best or rank > best[key][0]:
            best[key] = (rank, mark)
    steps = {k: v[1] for k, v in best.items() if len(k) == 3}
    plans = {k: v[1] for k, v in best.items() if len(k) == 2}
    return {"status": "unavailable" if unreadable else "ok", "steps": steps, "plans": plans}
