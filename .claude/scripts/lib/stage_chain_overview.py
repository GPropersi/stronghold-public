"""The overview: one list of every plan in progress, chained or not (`stage-chain.sh overview [--json] [--watch]`,
`make plans-now`, and the program of the `plans` tmux window, `stage-chain.sh window plans`).

Four groups, in this order: `needs_you` (longest waiting first), `running`, `not_moving` (started plans nothing is
continuing: the ones that get forgotten) and `recently_done` (finished within 24 hours). `overview()` is the pure
decision; `Watch` is the screen loop with every collaborator injected (the Windows adapter, a Source, a terminal and a
clock). The board scan happens here, in the overview process, never in the tick. Imports the windows module, the
window program (for its terminal), stage_chain_text, plan files and the standard library, never the CLI."""

from __future__ import annotations

import datetime
import json
import os
import sys
import textwrap
import zoneinfo
from pathlib import Path
from typing import NamedTuple, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan_deps  # noqa: E402
import plan_lifecycle  # noqa: E402
import plan_naming  # noqa: E402
import plan_parse  # noqa: E402
import stage_chain  # noqa: E402
import stage_chain_queue as squeue  # noqa: E402
import stage_chain_queue_doc as qdoc  # noqa: E402
import stage_chain_sessions  # noqa: E402
import stage_chain_text as text  # noqa: E402
import stage_chain_usage as stage_usage  # noqa: E402
import stage_chain_window as win_mod  # noqa: E402
import stage_chain_windows as cw  # noqa: E402
import stage_result  # noqa: E402

GROUPS = ("needs_you", "running", "next", "not_moving", "recently_done")
HEADINGS = {"needs_you": "NEEDS YOU", "running": "RUNNING", "next": "NEXT", "not_moving": "NOT MOVING", "recently_done": "RECENTLY DONE"}
DONE_WITHIN = 86400
REFRESH_EVERY = 30.0
TICK_EVERY = 1.0
STOPPED_REMARK = "window stopped - kill it, then make plan-window"
HINT_ITEMS = ("Up/Down: move", "Enter: open", "q: close window", "make plan-window reopens")
HINT = "  ".join(HINT_ITEMS)
NOTICE = "list changed"
EMPTY_LINE = "nothing in progress"
QUEUE_PREFIX = "queue:"
WHY_CAP = 200
DAMAGED_LINE = qdoc.DAMAGED_TEXT  # the one text of a damaged queue, shared with the commands and the alert
PROMPT_LINE = win_mod.PROMPT_LINE
PROMPT_TIMEOUT = win_mod.PROMPT_TIMEOUT
EXIT_ERROR, EXIT_NO_TERMINAL, EXIT_SIGNAL = 1, 5, 143
UP, DOWN = ("\x1b[A", "\x1bOA"), ("\x1b[B", "\x1bOB")


# ----------------------------------------------------------------------------- plan-file facts

def scan_plans(plans_dir: Path) -> tuple[list[dict], list[str]]:
    """(facts, unreadable): one fact per plan file under `<bucket>/open/<topic>/` (parsed leniently) and one bare fact per
    completed plan (name only: the screen needs to know it is done, not its steps). A plan file that cannot be parsed is
    named in `unreadable` and hides nothing else."""
    facts: list[dict] = []
    bad: list[str] = []
    try:
        for path in sorted(plans_dir.glob("*/completed/*/*.md")):
            facts.append({"bucket": path.parts[-4], "stem": path.stem, "state": "completed"})
        opened = sorted(plans_dir.glob("*/open/*/*.md"))
    except OSError as exc:
        return facts, [f"plans/ ({type(exc).__name__})"]
    for path in opened:
        try:
            facts.append(open_fact(path))
        except Exception:  # noqa: BLE001 - one bad plan file is named, never fatal
            bad.append(f"plans/{path.parts[-4]}/open/{path.parts[-2]}/{path.name}")
    return facts, bad


def open_fact(path: Path) -> dict:
    doc = plan_parse.parse_plan(path)
    links = [step.sub_plan_link for step in doc.steps if step.sub_plan_link not in (None, "none")]
    master = bool(links)
    steps = []
    for step in doc.steps:
        rank = plan_deps.status_rank(step.status, False) if master else 0
        boxes_done = any(box.state == "done" for box in step.boxes)
        started = rank >= plan_deps.RANKS["in-progress"] if master else (step.started is not None or boxes_done)
        done = rank >= plan_deps.RANKS["done"] if master else (bool(step.boxes) and not any(b.state == "open" for b in step.boxes))
        steps.append({"n": step.n, "title": step.title, "started": started, "done": done})
    try:
        mtime = int(path.stat().st_mtime)
    except OSError:
        mtime = 0
    return {"bucket": path.parts[-4], "stem": path.stem, "state": "open", "title": plan_naming.short_title(doc) or path.stem,
            "finished": bool(doc.finished), "master": master, "steps": steps, "mtime": mtime,
            "subs": [Path(link.split("#")[0]).stem for link in links], "started": any(s["started"] for s in steps)}


# ----------------------------------------------------------------------------- the pure decision

def overview(chains: list[dict], runs: list[dict], board: dict | None, plans: list[dict], now: int,
             stopped: tuple[str, ...] | list[str] | set[str] = (), unreadable: tuple[str, ...] | list[str] = (),
             gone: dict[str, bool | None] | None = None, hold: dict | None = None, queue: dict | None = None) -> dict:
    """The five groups of rows plus `not_started` (how many open plans nobody has started) and `unreadable` (names).
    `queue` is `stage_chain_queue.queue_view`'s dict: its rows are the `next` group. `hold` is the usage hold (`stage_chain_usage.hold_view`): a held chain's row says until when it waits. `gone` maps a chain id to "its waiting session was closed" (True), live (False) or unknown (None / absent)."""
    stopped = set(stopped)
    gone = gone or {}
    open_facts = {(f["bucket"], f["stem"]): f for f in plans if f.get("state") == "open"}
    completed = {(f["bucket"], f["stem"]) for f in plans if f.get("state") == "completed"}
    out: dict = {"now": now, **{name: [] for name in GROUPS}}
    taken: set[tuple[str, str]] = set()  # plans a row already shows (chained, or a sub-plan of a master that has a run)
    live_plans: set[tuple[str, str]] = set()
    for chain in chains:
        if chain.get("state") not in stage_chain.TERMINAL and not chain.get("shadow"):
            live_plans.add((chain["repo"], chain["plan"]))
    for key, group in cw.owner_groups(chains, runs).items():
        row_group, row = chained_row(key, group, open_facts, completed, now, stopped, gone, hold)
        if row is None:
            continue
        out[row_group].append(row)
        pkey = (group["repo"], group["plan"])
        fact = open_facts.get(pkey)
        live = any(c.get("state") not in stage_chain.TERMINAL for c in group["chains"]) or \
            any(cw.masters.is_unfinished(r) for r in group["runs"])
        taken.add(pkey)  # one plan appears once: a plan with a chained row is never also listed as not moving
        if live:
            taken.update((pkey[0], sub) for sub in (fact or {}).get("subs", []))
    out["next"] = next_rows(queue, open_facts, taken)
    out["queue"] = queue
    out["needs_you"].sort(key=lambda r: (r["since"], r["plan"]))
    out["running"].sort(key=lambda r: (r["since"], r["plan"]))
    out["recently_done"].sort(key=lambda r: (-r["since"], r["plan"]))
    out["not_moving"], out["not_started"] = idle_rows(open_facts, taken, live_plans, board, now)
    out["unreadable"] = list(unreadable)
    return out


def next_rows(queue: dict | None, open_facts: dict, taken: set[tuple[str, str]]) -> list[dict]:
    """The NEXT rows, in queue order, from the same view `chain-queue` prints. A queued plan, and the sub-plans of a queued
    master, are added to `taken` so `not moving` and `not started` never list or count them."""
    rows: list[dict] = []
    for item in (queue or {}).get("rows") or []:
        repo, _, stem = str(item["plan"]).partition("/")
        pkey = (repo, stem)
        taken.add(pkey)
        taken.update((repo, sub) for sub in (open_facts.get(pkey) or {}).get("subs", []))
        rows.append({"title": text.plan_title(repo, stem), "plan": f"{QUEUE_PREFIX}{item['id']}",
                     "where": f"#{item['position']} {item['status']}", "since": item["added_at"], "next": item["why"],
                     "link": "", "owner": None, "remark": ""})
    return rows


class LiveSelection(NamedTuple):
    """What one owner group shows while something in it is live: the waiting items, the `driver` (the row's own state,
    reason and time), the newest live `chain` and the newest live master `run`. `driver` is None when nothing is live."""
    waiting: list[dict]
    driver: dict | None
    chain: dict | None
    run: dict | None


def live_selection(group: dict, now: int) -> LiveSelection:
    """The selection `chained_row` and the web queue share. The driver is the item that has waited longest on the user,
    else the newest live master run, else the newest live chain."""
    live_chains = [c for c in group["chains"] if c.get("state") not in stage_chain.TERMINAL]
    live_runs = [r for r in group["runs"] if cw.masters.is_unfinished(r)]
    if not (live_chains or live_runs):
        return LiveSelection([], None, None, None)
    waiting = [x for x in live_chains + live_runs if cw.waits_on_user(x)]
    driver = min(waiting, key=lambda x: (since_of(x, now), str(x.get("chain_id") or x.get("master_id")))) if waiting else (
        cw._newest(live_runs, "master_id") if live_runs else cw._newest(live_chains, "chain_id"))
    chain = cw._newest(live_chains, "chain_id") if live_chains else None
    run = cw._newest(live_runs, "master_id") if live_runs else None
    return LiveSelection(waiting, driver, chain, run)


def chained_row(key: str, group: dict, open_facts: dict, completed: set, now: int, stopped: set,
                gone: dict[str, bool | None] | None = None, hold: dict | None = None) -> tuple[str, dict | None]:
    repo, plan = group["repo"], group["plan"]
    live = live_selection(group, now)
    fact = open_facts.get((repo, plan))
    plan_done = (repo, plan) in completed or bool(fact and fact["finished"])
    if live.driver is not None:
        waiting, driver, chain, run = live.waiting, live.driver, live.chain, live.run
        if waiting and plan_done and now - since_of(driver, now) < DONE_WITHIN:
            name = "recently_done"  # past 24 h a still-waiting chain on a done plan goes back to needs_you
        else:
            name = "needs_you" if waiting else "running"
        return name, build_row(key, repo, plan, driver, run, chain, now, stopped, gone, hold)
    finished = [x for x in group["chains"] + group["runs"] if x.get("state") == "finished" and stage_chain.is_int(x.get("state_since"))
                and now - x["state_since"] < DONE_WITHIN]
    if not finished:
        return "recently_done", None
    newest = max(finished, key=lambda x: x["state_since"])
    row = build_row(key, repo, plan, newest, None, newest if "chain_id" in newest else None, now, stopped)
    row["where"], row["next"] = "finished", ""
    return "recently_done", row


def since_of(item: dict, now: int) -> int:
    return item["state_since"] if stage_chain.is_int(item.get("state_since")) else now


def build_row(key: str, repo: str, plan: str, driver: dict, run: dict | None, chain: dict | None, now: int, stopped: set,
              gone: dict[str, bool | None] | None = None, hold: dict | None = None) -> dict:
    if run is not None:
        where = text.master_where(run) + (f" - {text.chain_where(chain)}" if chain is not None else "")
    else:
        where = text.chain_where(chain) if chain is not None else "-"
    nxt = text.master_next_action(driver, chain) if "master_id" in driver else \
        text.next_action(driver, (gone or {}).get(driver.get("chain_id")), None, hold)
    pr = (chain or {}).get("pr_url") or ""
    return {"title": text.plan_title(repo, plan), "plan": key, "where": where, "since": since_of(driver, now), "next": nxt,
            "link": pr if isinstance(pr, str) else "", "owner": key, "remark": STOPPED_REMARK if key in stopped else ""}


def idle_rows(open_facts: dict, taken: set, live_plans: set, board: dict | None, now: int) -> tuple[list[dict], int]:
    """(`not_moving` rows, how many open plans nobody has started). A started plan nothing continues is one of: a plan
    with a step started and not finished, a finished plan still under open/, a master with a step done or in progress and
    no master run (with the step that could start next)."""
    masters = {k: f for k, f in open_facts.items() if f["master"]}
    sub_of: dict[tuple[str, str], tuple[str, str]] = {}
    for mkey, fact in masters.items():
        for sub in fact["subs"]:
            sub_of.setdefault((mkey[0], sub), mkey)
    rows: list[dict] = []
    not_started = 0
    covered: set[tuple[str, str]] = set()
    for mkey, fact in sorted(masters.items()):
        if mkey in taken or mkey in live_plans:
            continue
        subs_live = [(mkey[0], s) for s in fact["subs"] if (mkey[0], s) in live_plans]
        subs_started = [(mkey[0], s) for s in fact["subs"] if open_facts.get((mkey[0], s), {}).get("started")]
        if not (fact["started"] or subs_started):
            not_started += 1
            continue
        covered.update((mkey[0], s) for s in fact["subs"])
        if subs_live:
            continue  # the sub-plan runs in a chain of its own and shows as itself
        rows.append(master_idle_row(mkey, fact, subs_started, open_facts, board))
    for pkey, fact in sorted(open_facts.items()):
        if fact["master"] or pkey in taken or pkey in live_plans or pkey in covered:
            continue
        if pkey in sub_of:
            if not fact["started"] and not fact["finished"]:
                continue  # an unstarted sub-plan belongs to its master
        if fact["finished"]:
            rows.append(plain_row(pkey, fact, "built, not merged or closed", "merge or close it, then move it to completed"))
        elif fact["started"]:
            step = next((s for s in fact["steps"] if not s["done"]), None)
            where = f"step {step['n']} of {len(fact['steps'])}" if step else "all steps ticked"
            rows.append(plain_row(pkey, fact, where, f"/next-step-taker {pkey[0]}/{pkey[1]}"))
        elif pkey not in sub_of:
            not_started += 1
    rows.sort(key=lambda r: (r["since"], r["plan"]))
    return rows, not_started


def plain_row(pkey: tuple[str, str], fact: dict, where: str, nxt: str) -> dict:
    return {"title": text.plan_title(pkey[0], pkey[1]), "plan": f"{pkey[0]}/{pkey[1]}", "where": where, "since": fact["mtime"],
            "next": nxt, "link": "", "owner": None, "remark": ""}


def master_idle_row(mkey: tuple[str, str], fact: dict, subs_started: list, open_facts: dict, board: dict | None) -> dict:
    done = sum(1 for s in fact["steps"] if s["done"])
    where = f"{done} of {len(fact['steps'])} steps done"
    ready = [e for e in ((board or {}).get("lanes") or {}).get("ready", []) if (e.get("bucket"), e.get("stem")) == mkey]
    pending = [s for s in subs_started if not open_facts[s]["finished"]]
    if pending:
        nxt = f"/next-step-taker {pending[0][0]}/{pending[0][1]}"
    elif ready:
        first = ready[0]
        nxt = first.get("command") or f"start step {first.get('step')}: {first.get('step_title')}"
    elif done == len(fact["steps"]):
        nxt = "every step is done: close the master (make plan-board)"
    else:
        nxt = "no step can start yet: make plan-board"
    return plain_row(mkey, fact, where, nxt)


def stopped_owners(saved: dict, now: int) -> list[str]:
    """Owners whose window is left dead: the cap of repairs inside the last hour."""
    return sorted(key for key, entry in (saved.get("windows") or {}).items()
                  if sum(1 for t in entry.get("respawns", []) if stage_chain.is_int(t) and now - t < cw.RESPAWN_WINDOW) >= cw.RESPAWN_MAX)


# ----------------------------------------------------------------------------- the screen text (pure)

def wrap_keys(items: tuple[str, ...] | list[str], width: int) -> list[str]:
    """Key items joined by two spaces, broken only between items (an item wider than the width wraps at its spaces)."""
    width = max(1, width)
    rows: list[str] = []
    current = ""
    for item in items:
        pieces = [item] if len(item) <= width else textwrap.wrap(item, width, break_long_words=True) or [""]
        for piece in pieces:
            if not current:
                current = piece
            elif len(current) + 2 + len(piece) <= width:
                current += "  " + piece
            else:
                rows.append(current)
                current = piece
    if current or not rows:
        rows.append(current)
    return rows


def wrap_line(line: str, width: int, indent: str = "", rest: str = "    ") -> list[str]:
    return textwrap.wrap(line, max(1, width), initial_indent=indent, subsequent_indent=rest, break_long_words=True) or [indent.rstrip()]


def all_rows(data: dict) -> list[dict]:
    return [dict(row, group=name) for name in GROUPS for row in data.get(name, [])]


def body_lines(data: dict, selected: str | None, width: int) -> tuple[list[str], dict[str, tuple[int, int]]]:
    """(lines, spans): the whole list at `width` and the (first, last) line of each row's plan (first of a group's first
    row includes its heading)."""
    lines: list[str] = []
    spans: dict[str, tuple[int, int]] = {}
    now = data.get("now", 0)
    for name in GROUPS:
        rows = data.get(name, [])
        if not rows:
            continue
        top = len(lines)
        lines += wrap_line(f"{HEADINGS[name]} ({len(rows)})", width, rest="  ")
        if name == "next" and (data.get("queue") or {}).get("held"):
            lines += wrap_line(f"queue held: {data['queue']['held']}", width, indent="  ", rest="    ")
        for index, row in enumerate(rows):
            start = len(lines)
            mark = "> " if row["plan"] == selected else "  "
            age = text.age(now - row["since"])
            tail = f"finished {age} ago" if name == "recently_done" else f"{row['where']}, {age}"
            lines += wrap_line(f"{mark}{row['title']}  ({tail})", width)
            label = {"not_moving": "to continue: ", "next": "why: "}.get(name, "next: ")
            if row["next"] and name != "recently_done":
                lines += wrap_line(f"{label}{row['next']}", width, indent="    ", rest="      ")
            for extra in (row["link"], row["remark"]):
                if extra:
                    lines += wrap_line(extra, width, indent="    ", rest="      ")
            spans[row["plan"]] = (top if index == 0 else start, len(lines) - 1)
    if not spans:
        lines += wrap_line(EMPTY_LINE, width)
    if (data.get("queue") or {}).get("damaged"):
        lines += wrap_line(DAMAGED_LINE, width)
    if data.get("not_started"):
        lines += wrap_line(f"{data['not_started']} plan{'s' if data['not_started'] != 1 else ''} not started: make plan-board", width)
    if data.get("unreadable"):
        lines += wrap_line("unreadable: " + ", ".join(data["unreadable"]), width)
    return lines, spans


def keep_in_view(offset: int, span: tuple[int, int] | None, room: int, total: int) -> int:
    """The scroll offset that keeps the selected span in view with the least movement (a span taller than the room shows
    its first line)."""
    room = max(1, room)
    if span is not None:
        first, last = span
        if first < offset:
            offset = first
        elif last >= offset + room:
            offset = first if last - first + 1 > room else last - room + 1
    return max(0, min(offset, max(0, total - room)))


def screen_lines(data: dict, selected: str | None, offset: int, width: int, height: int, notice: bool = False,
                 message: str = "", prompt: bool = False) -> tuple[list[str], int]:
    """(screen, offset): at most `height` lines of at most `width` characters. The hint line and the fixed lines sit at
    the bottom (wrapped between key items, never cutting a key name); the list scrolls above them."""
    width, height = max(1, width), max(1, height)
    hint = wrap_keys(HINT_ITEMS, width)
    if prompt:
        reserved = (win_mod.wrap_items(PROMPT_LINE, width) + hint)[-height:]
    else:
        fixed: list[str] = []
        if message:
            fixed += wrap_line(message, width)
        if notice:
            fixed += win_mod.wrap_items(NOTICE, width)
        limit = max(len(hint), height // 2, 2 if width >= win_mod.MIN_WIDTH else 1)
        if len(fixed) + len(hint) > limit:
            fixed = fixed[len(fixed) - max(0, limit - len(hint)):]  # keep the last lines: the notice comes after the message
        reserved = (fixed + hint)[-height:]
    room = height - len(reserved)
    lines, spans = body_lines(data, selected, width)
    if room <= 0:
        return reserved[-height:], 0
    span = spans.get(selected) if selected else None
    if span is not None and span[1] - span[0] + 1 > room:
        # taller than the room: show the row's own marked line, not the group heading above it
        span = (next((i for i in range(span[0], span[1] + 1) if lines[i].startswith("> ")), span[0]), span[1])
    offset = keep_in_view(offset, span, room, len(lines))
    return lines[offset:offset + room] + [""] * max(0, room - len(lines[offset:offset + room])) + reserved, offset


# ----------------------------------------------------------------------------- sources

class Source(Protocol):
    def load(self, now: int) -> dict: ...


class AgentsListing:
    """The default listing source: `claude agents` through one adapter kept for the source's lifetime (the login environment
    is built once, not per reload). Called with no argument; None on any error or timeout (today's text everywhere)."""

    def __init__(self) -> None:
        self.sessions = stage_chain_sessions.RealSessions()

    def __call__(self) -> list[dict] | None:
        try:
            rows = self.sessions.list(timeout=win_mod.LIST_TIMEOUT)
        except Exception:  # noqa: BLE001 - an unreadable listing is "unknown"
            return None
        return rows if isinstance(rows, list) else None


def gone_map(chains: list[dict], listing_source) -> dict[str, bool | None]:
    """`chain_id -> waiting_session_gone` for the chains stopped on their stage's question, from one call of the listing
    source. No such chain: the source is not called. A source that raises gives None for each."""
    waiting = [c for c in chains if stage_chain.waiting_session(c) is not None]
    if not waiting:
        return {}
    try:
        listing = listing_source()
    except Exception:  # noqa: BLE001
        listing = None
    return {c["chain_id"]: stage_chain_sessions.waiting_session_gone(c, listing) for c in waiting}


class RealSource:
    """Reads the chains, the master runs and the plan files, and runs the board scan (here, never in the tick)."""

    def __init__(self, listing=None) -> None:
        self.listing = listing  # built on first need: no `claude` adapter for a screen with nothing to ask

    def listing_now(self) -> list[dict] | None:
        if self.listing is None:
            self.listing = AgentsListing()
        return self.listing()

    def load(self, now: int) -> dict:
        chains, runs, bad = cw.read_state_named()
        gone = gone_map(chains, self.listing_now)
        plans, bad_plans = scan_plans(stage_result.plans_dir())
        board: dict | None = None
        try:
            board = plan_lifecycle.board_data(stage_result.plans_dir(), datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date())
        except Exception as exc:  # noqa: BLE001 - the board only adds "what starts next"
            bad_plans.append(f"plan board ({type(exc).__name__})")
        queue = self.queue_now(chains, runs, bad, now, bad_plans)
        return overview(chains, runs, board, plans, now, stopped_owners(cw.load_saved(), now), bad + bad_plans, gone,
                        stage_usage.hold_view(chains, now), queue)

    @staticmethod
    def queue_now(chains: list[dict], runs: list[dict], bad: list[str], now: int, notes: list[str]) -> dict | None:
        """The `chain-queue` view for the same saved state. A queue that cannot be read is named in `notes` and hides
        nothing else; a damaged file is a normal answer (`damaged: True`), never an error."""
        try:
            return squeue.saved_queue_view(chains, runs, bad, now)
        except Exception as exc:  # noqa: BLE001 - the queue only adds the NEXT part
            notes.append(f"queue ({type(exc).__name__})")
            return None


# ----------------------------------------------------------------------------- the watch loop

class Watch:
    """The `plans` window's program. `tick()` is one round, `on_key()` one read of keys; `run()` drives both. Only a
    confirmed `q` then `y` exits 0; every other way out is non-zero. The window is never switched except by Enter."""

    def __init__(self, win, source, term, clock=None) -> None:
        self.win, self.source, self.term = win, source, term
        self.clock = clock or win_mod.Clock()
        self.data: dict = {"now": 0, **{name: [] for name in GROUPS}}
        self.rows: list[dict] = []
        self.selected: str | None = None
        self.offset = 0
        self.notice = False
        self.message = ""
        self.prompt_since: float | None = None
        self.exit_code: int | None = None
        self.window_id: str | None = None
        self.loaded_at: float | None = None
        self.failures = 0
        self.stopping = False
        self.last: tuple | None = None

    # ---- start and facts
    def start(self) -> None:
        try:
            self.window_id = self.win.own_window()
            if self.window_id is not None and not self.win.mark(self.window_id, cw.PLANS_KEY):
                win_mod.log(f"overview: mark refused for {self.window_id}")
        except Exception as exc:  # noqa: BLE001
            win_mod.log(f"overview: own window / mark failed: {type(exc).__name__}: {exc}")
        self.term.to_screen()
        self.reload()

    def viewed(self) -> bool:
        if self.window_id is None:
            return False
        try:
            return bool(self.win.viewed(self.window_id))
        except Exception:  # noqa: BLE001 - a tmux error is "not viewed"
            return False

    def reload(self) -> None:
        """Read the world and keep the selection on its plan; a vanished plan moves it to the nearest row and raises the
        `list changed` notice (the first key after it only clears it)."""
        self.loaded_at = self.clock.monotonic()
        try:
            data = self.source.load(self.clock.now())
        except Exception as exc:  # noqa: BLE001 - keep what is shown, say so in one line
            win_mod.log(f"overview: load failed: {type(exc).__name__}: {exc}")
            self.message = f"cannot read the plans ({type(exc).__name__}): showing the last list"
            return
        old_keys = [r["plan"] for r in self.rows]
        self.data, self.rows = data, all_rows(data)
        keys = [r["plan"] for r in self.rows]
        if self.selected in keys:
            return
        if self.selected is not None and self.selected in old_keys and keys:
            index = min(old_keys.index(self.selected), len(keys) - 1)
            self.selected = keys[index]
            self.notice = True
            self.prompt_since = None  # a question asked of a list that moved is no longer the user's to answer
        elif self.selected is not None and not keys:
            self.selected, self.notice = None, False
        else:
            self.selected = keys[0] if keys else None

    # ---- one round
    def tick(self) -> None:
        now = self.clock.monotonic()
        viewed = self.viewed()
        if viewed and (self.loaded_at is None or now - self.loaded_at >= REFRESH_EVERY):
            self.reload()
        if self.prompt_since is not None and now - self.prompt_since >= PROMPT_TIMEOUT:
            self.prompt_since = None
        if viewed or self.last is None:
            self.paint()

    def paint(self) -> None:
        cols, rows = self.term.size()
        lines, self.offset = screen_lines(self.data, self.selected, self.offset, cols, rows, self.notice, self.message,
                                          self.prompt_since is not None)
        shown = (tuple(lines), cols, rows)
        if shown == self.last:
            return
        full = self.last is None or self.last[1:] != (cols, rows)
        self.last = shown
        if full:
            self.term.write("\x1b[H\x1b[2J" + "\r\n".join(lines))
        else:
            self.term.write("\x1b[H" + "".join(f"{line}\x1b[K\r\n" for line in lines[:-1]) + f"{lines[-1]}\x1b[K\x1b[J")

    # ---- keys
    def on_key(self, chunk: str) -> None:
        """One read of keys. A `q` and its `y` are never taken from the same read; the first key after a `list changed`
        notice (Enter included) only clears it."""
        if not chunk or self.exit_code is not None:
            return
        if self.prompt_since is not None and self.clock.monotonic() - self.prompt_since >= PROMPT_TIMEOUT:
            self.prompt_since = None
        if self.notice:
            self.notice = False
            self.paint()
            return
        if self.prompt_since is not None:
            self.prompt_since = None
            if chunk[0] in ("y", "Y"):
                self.exit_code = 0
            else:
                self.paint()
            return
        self.message = ""
        if chunk.startswith(UP):
            self.move(-1)
        elif chunk.startswith(DOWN):
            self.move(1)
        elif chunk[0] in ("\r", "\n"):
            self.enter()
        elif chunk[0] in ("q", "Q"):
            self.prompt_since = self.clock.monotonic()
        self.paint()

    def move(self, step: int) -> None:
        keys = [r["plan"] for r in self.rows]
        if not keys:
            return
        index = keys.index(self.selected) if self.selected in keys else -1
        self.selected = keys[max(0, min(len(keys) - 1, index + step))] if index >= 0 else keys[0]

    def current(self) -> dict | None:
        return next((r for r in self.rows if r["plan"] == self.selected), None)

    def enter(self) -> None:
        """Enter on the selected row. A `not_moving` row shows the command and starts nothing; a `recently_done` row only
        selects an existing window; any other row selects its window, opening it first when there is none. Any tmux
        problem is one plain line and changes nothing."""
        row = self.current()
        if row is None:
            return
        if row["group"] == "next":
            self.message = next_message(row)
            return
        if row["group"] == "not_moving" or not row["owner"]:
            self.message = f"to continue: {row['next']}" if row["next"] else "nothing to open for this plan"
            return
        try:
            window_id = self.window_of(row["owner"])
            if window_id is None and row["group"] == "recently_done":
                self.message = f"finished {pacific_clock(row['since'])}; no window"
                return
            if window_id is None:
                ok, why = cw.open_now(row["owner"], self.win)
                if not ok:
                    self.message = why
                    return
                window_id = self.window_of(row["owner"])
            if window_id is None:
                self.message = "the window is not there: try again in a moment"
            elif not self.win.select(window_id):
                self.message = "could not switch to the window"
        except Exception as exc:  # noqa: BLE001 - WindowsError or anything else: one plain line
            win_mod.log(f"overview: enter failed: {type(exc).__name__}: {exc}")
            self.message = f"tmux is not reachable: {stage_result.mask(str(exc))[:100]}"

    def window_of(self, owner: str) -> str | None:
        found = [r for r in self.win.list() if r.get("key") == owner]
        return min(found, key=lambda r: cw._id_order(r["window_id"]))["window_id"] if found else None

    # ---- the loop
    def run(self) -> int:
        try:
            self.start()
            while self.exit_code is None:
                self.guarded(self.tick)
                if self.exit_code is not None:
                    break
                chunk = self.term.read_key(TICK_EVERY)
                if chunk:
                    self.guarded(self.on_key, chunk)
        except Exception as exc:  # noqa: BLE001 - too many failures in a row: leave non-zero, never as a confirmed close
            win_mod.log(f"overview: giving up: {type(exc).__name__}: {exc}")
            self.exit_code = EXIT_ERROR
        finally:
            self.stopping = True
            self.term.close()
            win_mod.log(f"overview ended exit_code={self.exit_code}")
        return self.exit_code if self.exit_code is not None else EXIT_ERROR

    def guarded(self, step, *args) -> None:
        try:
            step(*args)
            self.failures = 0
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            win_mod.log(f"overview: {getattr(step, '__name__', 'step')} failed ({self.failures}): {type(exc).__name__}: {exc}")
            if self.failures >= win_mod.MAX_FAILURES:
                raise
            if self.prompt_since is None:
                self.term.write("\x1b[H\x1b[2Jstatus not available")
                self.last = None


# ----------------------------------------------------------------------------- entry

def next_message(row: dict) -> str:
    """Enter on a NEXT row: the reason first, cut to WHY_CAP characters, then the position, the id and `make chain-queue`
    last, because a small window keeps the last lines of a message."""
    position = str(row["where"]).split(" ")[0]
    return f"{str(row['next'])[:WHY_CAP]} | {position} {row['plan'][len(QUEUE_PREFIX):]} | make chain-queue"


def pacific_clock(stamp: object) -> str:
    """`HH:MM PT (HH:MM UTC)` for an epoch time: the user reads Pacific time, whatever zone the server is in. Falls back
    to UTC alone when the zone data is missing, and to `unknown time` for a stamp that is not a number."""
    if not stage_chain.is_int(stamp):
        return "at an unknown time"
    try:
        moment = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc)
    except (OverflowError, ValueError, OSError):
        return "at an unknown time"
    utc = moment.strftime("%H:%M UTC")
    try:
        local = moment.astimezone(zoneinfo.ZoneInfo("America/Los_Angeles"))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError, OverflowError):
        return utc
    return f"{local.strftime('%H:%M')} PT ({utc})"


def plain_text(data: dict, width: int = 100) -> list[str]:
    return body_lines(data, None, width)[0]


def main(argv: list[str], win=None, source=None, term=None, clock=None, out=None) -> int:
    """`overview [--json] [--watch]`. Plain and `--json` print and exit 0; `--watch` is the `plans` window's program."""
    out = out or sys.stdout
    args = [a for a in argv if a != "overview"]
    unknown = [a for a in args if a not in ("--json", "--watch")]
    if unknown or ("--json" in args and "--watch" in args):
        print("usage: stage-chain.sh overview [--json] [--watch]", file=sys.stderr)
        return 2
    source = source or RealSource()
    if "--watch" not in args:
        try:
            data = source.load(stage_result.now())
            text_out = json.dumps(data, indent=1, sort_keys=True) if "--json" in args else "\n".join(plain_text(data))
        except Exception as exc:  # noqa: BLE001 - one plain line, never a traceback, for a list that cannot be read
            print(f"stage-chain overview: could not read the plans ({type(exc).__name__}: {' '.join(stage_result.mask(str(exc)).split())[:120]})",
                  file=sys.stderr)
            return EXIT_ERROR
        print(text_out, file=out)
        return 0
    return watch_main(win, source, term, clock)


def watch_main(win, source, term, clock) -> int:
    if term is None and not (os.isatty(0) and os.isatty(1)):
        print("stage-chain overview --watch needs a terminal", file=sys.stderr)
        return EXIT_NO_TERMINAL
    watch = Watch(win or cw.RealWindows(), source, term or win_mod.RealTerm(), clock)

    guard = win_mod.SignalGuard(watch, "overview: ")
    try:
        guard.install()
        try:
            return watch.run()
        finally:
            guard.restore()
    except SystemExit as exc:
        return win_mod.exit_code_of(exc)
    except BaseException as exc:  # noqa: BLE001 - anything that escaped is a non-zero exit
        win_mod.log(f"overview: uncaught {type(exc).__name__}: {exc}")
        print(f"stage-chain overview: {type(exc).__name__}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
