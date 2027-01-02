"""One tmux window per plan in progress: who owns a window, when it opens, is renamed and closes, and the only code that
talks to tmux (`RealWindows`).

The windows only look. Every function here is either pure (`owners_of`, `plan_windows`, `build_names`, `waits_on_user`)
or goes through the `Windows` protocol; a tmux error is a `WindowsError`, never an answer, and callers carry on without
windows. Imports only the store, stage_chain, stage_chain_master, stage_chain_text, stage_result and the standard
library (never the CLI)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stage_chain  # noqa: E402
import stage_chain_master as masters  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_chain_text  # noqa: E402
import stage_result  # noqa: E402

SESSION = "claude-tmux"
EXACT_SESSION = f"={SESSION}"  # tmux matches a name exactly, then by prefix: `=` forbids a sibling like claude-tmux2
SCRIPT = str(Path(__file__).resolve().parent.parent / "stage-chain.sh")
SCHEMA = 1
NAME_CAP = 20
CLOSE_AFTER = 600  # an owner that is over keeps its window this long
RESPAWN_MAX = 3  # dead-pane repairs per owner per hour
RESPAWN_WINDOW = 3600
DROP_AFTER = 86400  # a saved entry of an over owner with no window is dropped after this long
TMUX_TIMEOUT = 5.0
PLANS_KEY = "plans"
USER_NAMES = re.compile(r"^(c[1-9]|t[1-9]|maint|claude|plans)$", re.IGNORECASE)
NAME_CHARS = re.compile(r"[^A-Za-z0-9 ._-]")
ATTENTION_PREFIX = "! "
LIST_FORMAT = "\t".join(("#{window_id}", "#{@chain_plan}", "#{window_active_clients}", "#{window_panes}",
                         "#{pane_dead}", "#{pane_dead_status}", "#{pane_dead_signal}", "#{pane_start_command}", "#{window_name}"))
QUOTED = re.compile(r'^"((?:[^"\\]|\\.)*)"$')  # a command string tmux shows in one pair of double quotes
LOGGED_ONCE: set[str] = set()


def _plain_name(name: str) -> bool:
    """A window name tmux can take literally: rename-window expands formats (`#{...}`) and the name is placed in a
    command string, so only the builder's NAME_CHARS set (and no leading `-`) is accepted, after the one prefix the builder
    adds on its own: `! ` in front of a plan that waits on the user (found on the first real run, 2026-12-28: without
    this every window that needed the user failed to open with "not a plain name")."""
    if not isinstance(name, str):
        return False
    rest = name.removeprefix(ATTENTION_PREFIX)
    return bool(rest) and not rest.startswith("-") and not NAME_CHARS.search(rest)


class WindowsError(Exception):
    """tmux failed, timed out, is missing, or the `claude-tmux` session is not there. Never read as "no windows"."""


# ----------------------------------------------------------------------------- who waits on the user

STATES_WAITING_ON_USER = ("waiting-user", "waiting-ui-push", "needs-user", "blocked", "parked")


def waits_on_user(item: dict) -> bool:
    """One predicate for the `! ` window prefix and the overview's `needs_you` group. Usage-limited and waiting-capacity
    are not waiting on the user. A master run waits only in `needs-user`; a chain in `waiting-merge` once the PR is ready
    (the ready notice was told for the head the chain holds)."""
    if not isinstance(item, dict):
        return False
    state = item.get("state")
    if "master_id" in item:
        return state == "needs-user"
    if state in STATES_WAITING_ON_USER:
        return True
    held = stage_chain.split_hold_of(item)
    if held is not None:  # the next part of a merged split waits: the user is needed only when the hold says so
        return held["needs_user"]
    head = item.get("pr_head")
    return state == "waiting-merge" and isinstance(head, str) and bool(head) and item.get("ready_told_head") == head


# ----------------------------------------------------------------------------- state reads

def read_state() -> tuple[list[dict], list[dict], bool]:
    """(chains, runs, unreadable): the good chain and master-run files; `unreadable` is true when any file or folder could
    not be read. Prints nothing, never raises; bad files are logged once per process."""
    chains, runs, names = read_state_named()
    return chains, runs, bool(names)


def read_state_named() -> tuple[list[dict], list[dict], list[str]]:
    """(chains, runs, unreadable): like `read_state`, but `unreadable` names what could not be read (`chains/<file>`,
    `masters/<file>`, or `chains/` itself for a folder). Prints nothing, never raises."""
    chains: list[dict] = []
    runs: list[dict] = []
    unreadable: list[str] = []
    for label, loader, out in (("chains", store.load_chains, chains), ("masters", masters.load_runs, runs)):
        try:
            good, bad = loader()
        except Exception as exc:  # noqa: BLE001 - the pass must never raise
            unreadable.append(f"{label}/")
            log_once(f"{label}-dir", f"cannot read {label}: {type(exc).__name__}")
            continue
        out.extend(good)
        if bad:
            unreadable.extend(f"{label}/{name}" for name, _why in bad)
            log_once(label + ":" + ",".join(name for name, _why in bad[:5]),
                     f"unreadable {label} file(s): " + ", ".join(f"{name} ({why})" for name, why in bad[:5]))
    return chains, runs, unreadable


def log_once(key: str, why: str) -> None:
    """One `window-state` event per process and, across the one-minute ticks (each a new process), at most hourly."""
    if key in LOGGED_ONCE:
        return
    LOGGED_ONCE.add(key)
    if quiet_ok(f"window-state:{key}", why, store.now()):
        log_event("window-state", why)


def quiet_ok(key: str, text: str, stamp: int) -> bool:
    """`store.should_log` that cannot raise: True (log it) when the throttle itself fails."""
    try:
        return store.should_log(key, text, stamp)
    except Exception:  # noqa: BLE001
        return True


def log_event(event: str, why: str, key: str | None = None) -> None:
    """One event line, never raising. `why` is masked by the event writer."""
    record = {"event": event, "why": why, "at": store.now()}
    if key is not None:
        record["key"] = key
    store.append_events_quietly([record], rotate=False)


# ----------------------------------------------------------------------------- owners

def _age_order(item: dict, id_key: str) -> tuple:
    created, ident = item.get("created_at"), item.get(id_key)
    return (created if isinstance(created, (int, float)) and not isinstance(created, bool) else 0,
            ident if isinstance(ident, str) else "")


def _newest(items: list[dict], id_key: str) -> dict:
    return max(items, key=lambda item: _age_order(item, id_key))


def owner_groups(chains: list[dict], runs: list[dict]) -> dict[str, dict]:
    """Owner key -> `{repo, plan, chains, runs}`: the chains and master runs one window shows. Practice runs, shadow chains
    and the chains of a practice run are left out."""
    practice_runs = {run["master_id"] for run in runs if run.get("practice")}
    groups: dict[str, dict] = {}

    def group(key: str, repo: str, plan: str) -> dict:
        return groups.setdefault(key, {"repo": repo, "plan": plan, "chains": [], "runs": []})

    for run in runs:
        if run.get("practice"):
            continue
        group(f"{run['repo']}/{run['plan']}", run["repo"], run["plan"])["runs"].append(run)
    for chain in chains:
        if chain.get("shadow"):
            continue
        parent = chain.get("parent")
        if isinstance(parent, dict) and isinstance(parent.get("master_id"), str):
            if parent["master_id"] in practice_runs:
                continue
            repo, plan = parent.get("master_repo"), parent.get("master")
            if not isinstance(repo, str) or not isinstance(plan, str):
                continue
        else:
            repo, plan = chain["repo"], chain["plan"]
        group(f"{repo}/{plan}", repo, plan)["chains"].append(chain)
    return groups


def owners_of(chains: list[dict], runs: list[dict], titles: dict[str, str] | None = None) -> list[dict]:
    """Every owner of a window: `{key, subject, name, over, attention}` (name is the title cut to 20, not the final name).

    A chain whose `parent.master_id` names a master run belongs to that run's owner (`<repo>/<master>`); any other chain
    owns itself (`<repo>/<plan>`). Practice runs, shadow chains and the chains of a practice run never get a window.
    A chain-keyed owner is over when its chain is terminal and no unfinished run names it; a master-keyed owner when the
    run is terminal and no non-terminal chain names it (a cancelled run leaves a `waiting-merge` chain alone, so the
    owner stays live until that chain ends). The `plans` owner is always there, never over, never needing attention."""
    titles = titles or {}
    groups = owner_groups(chains, runs)
    owners: list[dict] = []
    for key in sorted(groups):
        item = groups[key]
        live_chains = [c for c in item["chains"] if c.get("state") not in stage_chain.TERMINAL]
        live_runs = [r for r in item["runs"] if masters.is_unfinished(r)]
        subject = _newest(item["runs"], "master_id")["master_id"] if item["runs"] else _newest(item["chains"], "chain_id")["chain_id"]
        title = titles.get(key) or item["plan"]
        owners.append({
            "key": key, "subject": subject, "name": title[:NAME_CAP], "over": not (live_chains or live_runs),
            "attention": any(waits_on_user(x) for x in live_chains + live_runs),
        })
    owners.append({"key": PLANS_KEY, "subject": PLANS_KEY, "name": PLANS_KEY, "over": False, "attention": False})
    return owners


def resolve_owner(ref: str, chains: list[dict], runs: list[dict]) -> str | None:
    """The owner key a user-typed ref names: an owner key itself, a master run id, a chain id, or a plan name (a step's
    plan maps to its master's key). None when nothing matches."""
    if ref == PLANS_KEY:
        return PLANS_KEY
    keys = {f"{r['repo']}/{r['plan']}" for r in runs} | {f"{c['repo']}/{c['plan']}" for c in chains}
    for run in runs:
        if ref == run.get("master_id"):
            return f"{run['repo']}/{run['plan']}"
    ordered = sorted(chains, key=lambda c: (c.get("created_at", 0), c.get("chain_id", "")), reverse=True)
    for chain in ordered:
        if ref in (chain.get("chain_id"), f"{chain['repo']}/{chain['plan']}"):
            parent = chain.get("parent")
            if isinstance(parent, dict) and isinstance(parent.get("master_repo"), str) and isinstance(parent.get("master"), str):
                return f"{parent['master_repo']}/{parent['master']}"
            return f"{chain['repo']}/{chain['plan']}"
    return ref if ref in keys else None


# ----------------------------------------------------------------------------- names

def reduce_title(title: str) -> str:
    return NAME_CHARS.sub("", title).lstrip("- ").strip()


def _plain_body(owner: dict) -> tuple[str, bool]:
    """(reduced title, needs the `p-` prefix). An empty result falls back to the plan name from the key."""
    body = reduce_title(owner["name"])
    if not body:
        body = reduce_title(owner["key"].partition("/")[2] or owner["key"])
    if not body:
        body = "plan"
    return body, bool(USER_NAMES.match(body) or body.isdigit())


def build_names(owners: list[dict], saved_windows: dict, dead: set[str] | None = None) -> dict[str, str]:
    """The final window name of every owner: at most 20 characters, prefixes included (the title is cut, never the
    prefixes), never starting with `-`, never a user window name, and distinct: two owners with the same name (compared
    without the `! `, case-insensitive) are numbered ` 2`, ` 3` by saved `opened_at` (no window yet counts as newest),
    then owner key, so the oldest window keeps the plain name. `dead` holds owners whose pane stayed dead after the
    respawn cap: they count as attention."""
    dead = dead or set()
    names: dict[str, str] = {}
    parts: dict[str, tuple[str, str]] = {}  # key -> (prefix, body)
    for owner in owners:
        if owner["key"] == PLANS_KEY:
            names[PLANS_KEY] = owner["name"]
            continue
        body, protect = _plain_body(owner)
        prefix = (ATTENTION_PREFIX if owner["attention"] or owner["key"] in dead else "") + ("p-" if protect else "")
        parts[owner["key"]] = (prefix, body)

    def plain(key: str) -> str:
        prefix, body = parts[key]
        return body[:max(0, NAME_CAP - len(prefix))]

    def plain_cmp(key: str) -> str:
        return (parts[key][0].removeprefix(ATTENTION_PREFIX) + plain(key)).casefold()

    def opened(key: str) -> float:
        entry = saved_windows.get(key)
        value = entry.get("opened_at") if isinstance(entry, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) else float("inf")

    taken = {plain_cmp(key) for key in parts} | {PLANS_KEY.casefold()}
    by_name: dict[str, list[str]] = {}
    for key in parts:
        by_name.setdefault(plain_cmp(key), []).append(key)
    for _name, keys in by_name.items():
        keys.sort(key=lambda k: (opened(k), k))
        for index, key in enumerate(keys):
            prefix, body = parts[key]
            if index == 0:
                names[key] = prefix + plain(key)
                continue
            number = index + 1
            while True:
                suffix = f" {number}"
                candidate = prefix + body[:max(0, NAME_CAP - len(prefix) - len(suffix))].rstrip() + suffix
                if candidate.removeprefix(ATTENTION_PREFIX).casefold() not in taken:
                    taken.add(candidate.removeprefix(ATTENTION_PREFIX).casefold())
                    names[key] = candidate
                    break
                number += 1
    return names


# ----------------------------------------------------------------------------- the pure decision

def empty_saved() -> dict:
    return {"schema": SCHEMA, "server": None, "windows": {}}


def window_command(key: str) -> str:
    """The pane start command of a window the chain opens (tmux's quotes stripped)."""
    return f"{SCRIPT} window {key}"


def _id_order(window_id: str) -> int:
    digits = re.sub(r"\D", "", window_id)
    return int(digits) if digits else 0


def _fresh_entry(subject: str, now: int, window_id: str | None = None) -> dict:
    return {"window_id": window_id, "opened_at": now, "closed_by_user": False, "over_since": None, "subject": subject,
            "respawns": []}


def plan_windows(owners: list[dict], saved: dict, actual: list[dict], now: int, only: str | None = None,
                 server: str | None = None) -> tuple[list[dict], dict]:
    """(actions, new_saved) from the owners, the saved file and tmux's windows. No I/O. Actions are dicts with an
    `action` of open, mark, rename, close, respawn or log. `only=<owner key>` restricts the decision to that owner: no
    other owner or window appears in `actions` and every other saved entry stays byte-identical (a changed `server` is
    first applied to the whole saved map). `server` is tmux's current fingerprint (None: unchanged, not checked)."""
    new_saved = json.loads(json.dumps(saved if isinstance(saved, dict) else empty_saved()))
    new_saved.setdefault("schema", SCHEMA)
    windows = new_saved.setdefault("windows", {})
    if server is not None and new_saved.get("server") != server:
        for entry in windows.values():
            entry["window_id"] = None
            entry["closed_by_user"] = False
        new_saved["server"] = server
    marked: dict[str, list[dict]] = {}
    for row in actual:
        if row.get("key"):
            marked.setdefault(row["key"], []).append(row)
    for rows in marked.values():
        rows.sort(key=lambda r: _id_order(r["window_id"]))
    adoptable: dict[str, list[dict]] = {}
    for row in actual:
        if not row.get("key"):
            for owner_key in {o["key"] for o in owners} | set(windows):
                if row.get("start_command") == window_command(owner_key):
                    adoptable.setdefault(owner_key, []).append(row)
    by_key = {owner["key"]: owner for owner in owners}
    dead_after_cap: set[str] = set()
    actions: list[dict] = []
    scope = [only] if only is not None else None

    def in_scope(key: str) -> bool:
        return scope is None or key in scope

    # ---- per owner
    work: dict[str, dict] = {}  # key -> {"entry", "rows", "mark_rows"}
    for owner in owners:
        key = owner["key"]
        if not in_scope(key):
            continue
        rows = list(marked.get(key, []))
        extra = [r for r in adoptable.get(key, []) if r not in rows]
        entry = windows.get(key)
        ids = {r["window_id"] for r in rows + extra}
        if entry is not None and entry.get("window_id") and entry["window_id"] not in ids:
            if not rows and not extra:  # the user's own close, same server
                entry["closed_by_user"] = True
            entry["window_id"] = None
        if entry is not None and entry.get("subject") != owner["subject"]:
            entry["closed_by_user"] = False
            entry["subject"] = owner["subject"]
            entry["over_since"] = None
        work[key] = {"entry": entry, "rows": rows, "extra": extra, "owner": owner}

    other_has_window = any(
        (windows.get(k, {}) or {}).get("window_id") or marked.get(k) for k in set(windows) | set(marked) if k != PLANS_KEY)

    for key, item in work.items():
        owner, entry, rows, extra = item["owner"], item["entry"], item["rows"], item["extra"]
        subject = owner["subject"]
        keep: dict | None = None
        candidates = rows + extra
        if candidates:
            candidates.sort(key=lambda r: _id_order(r["window_id"]))
            keep = candidates[0]
            if entry is None:
                entry = _fresh_entry(subject, now)
                windows[key] = entry
            entry["window_id"] = keep["window_id"]
            if not keep.get("key"):
                actions.append({"action": "mark", "window_id": keep["window_id"], "key": key})
            for dup in candidates[1:]:
                if dup.get("key") == key and not dup.get("viewed") and dup.get("panes", 1) == 1:
                    actions.append({"action": "close", "window_id": dup["window_id"], "key": key})
        is_plans = key == PLANS_KEY
        forced = bool(owner.get("force"))
        live = forced or not owner["over"]
        if is_plans:
            live = forced or other_has_window or any(not o["over"] for o in owners if o["key"] != PLANS_KEY)
        if live:
            if entry is not None:
                entry["over_since"] = None
            if keep is not None:
                _repair(actions, entry, keep, key, now, dead_after_cap)
            elif entry is None or not entry.get("closed_by_user") or forced:
                if entry is None:
                    entry = _fresh_entry(subject, now)
                    windows[key] = entry
                if forced:
                    entry["closed_by_user"] = False
                actions.append({"action": "open", "key": key})
        elif not is_plans:
            _wind_down(actions, windows, entry, keep, key, now)
    # names after the state is settled
    names = build_names(owners, windows, dead_after_cap)
    for action in actions:
        if action["action"] == "open":
            action["name"] = names.get(action["key"], action["key"][:NAME_CAP])
    for key, item in work.items():
        entry, owner = windows.get(key), item["owner"]
        if entry and entry.get("window_id") and key in names:
            current = next((r for r in actual if r["window_id"] == entry["window_id"]), None)
            if current is not None and current.get("key") == key and current.get("name") != names[key] \
                    and not any(a["action"] == "close" and a["window_id"] == entry["window_id"] for a in actions):
                actions.append({"action": "rename", "window_id": entry["window_id"], "key": key, "name": names[key]})
    # ---- owners that are not in the list (only on a full pass)
    if only is None:
        known = set(by_key)
        unknown = (set(marked) | set(windows)) - known
        for key in sorted(unknown):
            entry = windows.get(key)
            rows = marked.get(key, [])
            if rows:
                if entry is None:
                    entry = _fresh_entry("", now, rows[0]["window_id"])
                    windows[key] = entry
                entry["window_id"] = rows[0]["window_id"]
                if entry.get("over_since") is None:
                    entry["over_since"] = now
                _close_if_due(actions, entry, rows[0], key, now)
            elif entry is not None:
                if entry.get("over_since") is None:
                    entry["over_since"] = now
                if now - entry["over_since"] > DROP_AFTER:
                    del windows[key]
    return actions, new_saved


def _repair(actions: list[dict], entry: dict, row: dict, key: str, now: int, dead_after_cap: set[str]) -> None:
    """A live owner's window: respawn a dead single pane (3 an hour), else leave it and flag the owner."""
    if not (row.get("pane_dead") and row.get("panes", 1) == 1 and row.get("key") == key):
        return
    recent = [t for t in entry.get("respawns", []) if isinstance(t, int) and 0 <= now - t < RESPAWN_WINDOW]
    cause = (f"signal {row.get('pane_dead_signal')}" if row.get("pane_dead_status") is None
             else f"exit status {row.get('pane_dead_status')}")
    if len(recent) < RESPAWN_MAX:
        recent.append(now)
        entry["respawns"] = recent
        actions.append({"action": "respawn", "window_id": row["window_id"], "key": key, "why": cause})
        return
    entry["respawns"] = recent
    dead_after_cap.add(key)
    if now - max(recent) <= 120:  # log on the pass that sees the cap hit, not every minute for an hour
        actions.append({"action": "log", "event": "window-error", "key": key,
                        "why": f"window stayed dead after {RESPAWN_MAX} respawns in an hour ({cause})"})


def _close_if_due(actions: list[dict], entry: dict, row: dict, key: str, now: int) -> None:
    if now - entry["over_since"] < CLOSE_AFTER:
        return
    if row.get("viewed") or row.get("panes", 1) != 1 or row.get("key") != key:
        return
    # the entry stays until the close succeeds (`apply_action` removes it): a refused close keeps it and its 600 s clock
    actions.append({"action": "close", "window_id": row["window_id"], "key": key, "forget": True})


def _wind_down(actions: list[dict], windows: dict, entry: dict | None, keep: dict | None, key: str,
               now: int) -> None:
    """An owner that is over: keep its window 600 s, then close it when nobody looks and it has one pane."""
    if entry is None:
        return  # never had a window: nothing opens
    if entry.get("over_since") is None:
        entry["over_since"] = now
    if keep is None:
        if now - entry["over_since"] > DROP_AFTER:
            windows.pop(key, None)
        return
    _close_if_due(actions, entry, keep, key, now)


# ----------------------------------------------------------------------------- tmux

class Windows(Protocol):
    def server(self) -> str: ...
    def list(self) -> list[dict]: ...
    def open(self, key: str, name: str, command: list[str]) -> str: ...
    def own_window(self) -> str | None: ...
    def mark(self, window_id: str, key: str) -> bool: ...
    def rename(self, window_id: str, key: str, name: str) -> bool: ...
    def close(self, window_id: str, key: str) -> bool: ...
    def respawn(self, window_id: str, key: str) -> bool: ...
    def viewed(self, window_id: str) -> bool: ...
    def client_activity(self, window_id: str) -> int: ...
    def select(self, window_id: str) -> bool: ...
    def alive(self) -> bool: ...
    def limit(self, seconds: float | None) -> None: ...


def _timeout() -> float:
    value = stage_result.seam_env("STAGE_CHAIN_TIMEOUT_TENTHS")
    return int(value) / 10 if value and value.isdigit() and int(value) > 0 else TMUX_TIMEOUT


def _bare(command: str) -> str:
    """tmux shows a command string in double quotes; the bare command is what the chain started."""
    match = QUOTED.match(command)
    return match.group(1).replace('\\"', '"').replace("\\\\", "\\") if match else command


def _int_or_none(text: str) -> int | None:
    return int(text) if re.fullmatch(r"-?\d+", text or "") else None


class RealWindows:
    """The only code that runs tmux. Arguments are lists (never a shell string built from plan text), every call has a
    timeout, and the stderr text (masked) is kept in the error."""

    def __init__(self) -> None:
        self.stderr = ""
        self.stop_at: float | None = None

    def limit(self, seconds: float | None) -> None:
        """From now on every call ends by `seconds` from now at the latest (None: no overall limit): the scheduled pass
        uses it to stay inside its 10 s."""
        self.stop_at = None if seconds is None else time.monotonic() + seconds

    def call_timeout(self) -> float:
        timeout = _timeout()
        if self.stop_at is None:
            return timeout
        return max(0.2, min(timeout, self.stop_at - time.monotonic()))

    # ------------------------------------------------------------ plumbing
    def binary(self) -> str:
        if stage_result.test_mode():
            seam = stage_result.seam_env("STAGE_CHAIN_TMUX")
            if not seam:
                raise WindowsError("tmux is not reachable in test mode without STAGE_CHAIN_TMUX")
            return seam
        found = shutil.which("tmux")
        if not found:
            raise WindowsError("tmux is not installed")
        return found

    def run(self, *args: str) -> str:
        """stdout of one tmux call; WindowsError on a missing binary, a timeout or a non-zero exit."""
        rc, out = self.call(*args)
        if rc != 0:
            raise WindowsError(f"tmux {args[0]} failed (rc {rc}): {self.stderr}")
        return out

    def call(self, *args: str) -> tuple[int, str]:
        """(exit code, stdout) of one tmux call; WindowsError on a missing binary or a timeout."""
        self.stderr = ""
        argv = [self.binary(), *args]
        started = time.monotonic()
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=self.call_timeout(),
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise WindowsError(f"tmux {args[0]} timed out after {time.monotonic() - started:.1f}s") from exc
        except OSError as exc:
            raise WindowsError(f"tmux {args[0]} could not run: {type(exc).__name__}") from exc
        self.stderr = stage_result.mask(done.stderr.strip())[:300]
        return done.returncode, done.stdout

    def has_session(self) -> bool:
        try:
            self.run("has-session", "-t", EXACT_SESSION)
        except WindowsError:
            return False
        return True

    # ------------------------------------------------------------ reads
    def server(self) -> str:
        # list-sessions, not display-message: a target that names no session falls back to another one there
        out = self.run("list-sessions", "-F", "#{session_name}\t#{pid}:#{start_time}:#{session_id}:#{session_created}")
        for line in out.splitlines():
            name, _, fingerprint = line.partition("\t")
            if name == SESSION and fingerprint.strip():
                return fingerprint.strip()
        raise WindowsError(f"tmux has no {SESSION} session")

    def list(self) -> list[dict]:
        out = self.run("list-panes", "-s", "-t", f"{EXACT_SESSION}:", "-F", LIST_FORMAT)
        rows: dict[str, dict] = {}
        for line in out.splitlines():
            fields = line.split("\t", 8)  # the window name (free text, may hold a tab) is the last field
            if len(fields) < 9:
                raise WindowsError("tmux listing has an unexpected shape")
            window_id, key, clients, panes, dead, status, signal_no, command, name = fields
            if window_id in rows:
                continue
            alive = dead != "1"
            rows[window_id] = {
                "window_id": window_id, "key": key or None, "viewed": (_int_or_none(clients) or 0) > 0,
                "panes": _int_or_none(panes) or 1, "name": name, "pane_dead": not alive,
                "pane_dead_status": None if alive else _int_or_none(status),
                "pane_dead_signal": None if alive else _int_or_none(signal_no),
                "start_command": _bare(command),
            }
        return list(rows.values())

    def own_window(self) -> str | None:
        pane = os.environ.get("TMUX_PANE")
        if not pane:
            return None
        try:
            out = self.run("display-message", "-p", "-t", pane, "#{window_id}").strip()
        except WindowsError:
            return None
        return out or None

    def _fact(self, window_id: str, fmt: str) -> str:
        return self.run("display-message", "-p", "-t", window_id, fmt).strip()

    def viewed(self, window_id: str) -> bool:
        return (_int_or_none(self._fact(window_id, "#{window_active_clients}")) or 0) > 0

    def client_activity(self, window_id: str) -> int:
        out = self.run("list-clients", "-t", EXACT_SESSION, "-F", "#{client_activity} #{window_id}")
        newest = 0
        for line in out.splitlines():
            stamp, _, wid = line.partition(" ")
            if wid.strip() == window_id and _int_or_none(stamp):
                newest = max(newest, int(stamp))
        return max(0, int(time.time()) - newest) if newest else 10 ** 9

    def alive(self) -> bool:
        return self.has_session()

    # ------------------------------------------------------------ writes
    def open(self, key: str, name: str, command: list[str]) -> str:
        if not stage_chain.SAFE_ARG.fullmatch(key):  # fullmatch: `$` alone would let a trailing newline through
            raise WindowsError("owner key is not a plain name")
        if not _plain_name(name):
            raise WindowsError("window name is not a plain name")
        # One tmux call creates the window and sets its options, so a program that dies at once still leaves a dead pane
        # (remain-on-exit failed) and carries its mark. The later commands name the window by a unique temporary name
        # (never `{end}`, which could be another window), and the last one gives it its real name.
        temp = f"cw-{uuid.uuid4().hex[:10]}"
        target = f"{EXACT_SESSION}:={temp}"
        rc, out = self.call("new-window", "-d", "-a", "-P", "-F", "#{window_id}", "-t", f"{EXACT_SESSION}:{{end}}", "-n", temp,
                            "-c", str(stage_result.stronghold_root()), "--", *command,
                            ";", "set-option", "-w", "-t", target, "remain-on-exit", "failed",
                            ";", "set-option", "-w", "-t", target, "@chain_plan", key,
                            ";", "rename-window", "-t", target, name)
        window_id = out.strip()
        if not re.fullmatch(r"@\d+", window_id):
            raise WindowsError(f"tmux new-window failed (rc {rc}): {self.stderr}")
        if self._marked_or_gone(window_id, key):
            return window_id
        with contextlib.suppress(WindowsError):
            self.run("kill-window", "-t", window_id)
        raise WindowsError(f"the new window could not be marked; it was closed ({self.stderr})")

    def _marked_or_gone(self, window_id: str, key: str) -> bool:
        """True when the new window carries its mark, or is already gone: a program that exited 0 at once takes its window
        with it (tmux then answers a display-message for it with another window, or fails), the id is real and the pass
        reads the vanished window as the user's close."""
        try:
            if not self.window_exists(window_id):
                return True
            return self._fact(window_id, "#{@chain_plan}") == key or not self.window_exists(window_id)
        except WindowsError:
            return not self.window_exists(window_id)

    def window_exists(self, window_id: str) -> bool:
        try:
            return self._fact(window_id, "#{window_id}") == window_id
        except WindowsError:
            return False

    def _guarded(self, window_id: str, key: str, condition: str, command: str) -> None:
        if not re.fullmatch(r"@\d+", window_id) or not stage_chain.SAFE_ARG.fullmatch(key):
            raise WindowsError("bad window id or owner key")
        marked = f"#{{==:#{{@chain_plan}},{key}}}"
        test = marked if not condition else f"#{{&&:{marked},{condition}}}"
        self.run("if-shell", "-F", "-t", window_id, test, command)

    def mark(self, window_id: str, key: str) -> bool:
        if not re.fullmatch(r"@\d+", window_id) or not stage_chain.SAFE_ARG.fullmatch(key):
            return False
        free = "#{||:#{==:#{@chain_plan},},#{==:#{@chain_plan}," + key + "}}"
        command = f"set-option -w -t {window_id} @chain_plan {key} ; set-option -w -t {window_id} remain-on-exit failed"
        self.run("if-shell", "-F", "-t", window_id, free, command)
        return self._fact(window_id, "#{@chain_plan}") == key

    def rename(self, window_id: str, key: str, name: str) -> bool:
        if not _plain_name(name):
            return False
        self._guarded(window_id, key, "", f"rename-window -t {window_id} '{name}'")
        return self._fact(window_id, "#{window_name}") == name

    def close(self, window_id: str, key: str) -> bool:
        self._guarded(window_id, key, "#{&&:#{==:#{window_active_clients},0},#{==:#{window_panes},1}}",
                      f"kill-window -t {window_id}")
        return not self.window_exists(window_id)

    def respawn(self, window_id: str, key: str) -> bool:
        if self._fact(window_id, "#{pane_dead}") != "1":
            return False
        self._guarded(window_id, key, "#{&&:#{==:#{window_panes},1},#{==:#{pane_dead},1}}",
                      f"respawn-pane -k -t {window_id}")
        return self._fact(window_id, "#{pane_dead}") == "0"

    def select(self, window_id: str) -> bool:
        if not re.fullmatch(r"@\d+", window_id):
            return False
        self.run("select-window", "-t", window_id)
        return True


class FakeWindows:
    """In-memory stand-in with the same rules as RealWindows. `calls` records every call; `fail` maps a method name to
    "error" (WindowsError), "timeout" (WindowsError that says so) or "raise" (an unexpected exception)."""

    def __init__(self, server: str = "1:1:$0:1", alive: bool = True) -> None:
        self.calls: list[tuple] = []
        self.fail: dict[str, str] = {}
        self.server_id = server
        self.session_alive = alive
        self.rows: dict[str, dict] = {}
        self.order: list[str] = []
        self.active: str | None = None
        self.next_id = 1
        self.own: str | None = None
        self.activity: dict[str, int] = {}
        self.delays: dict[str, float] = {}  # method name -> seconds `clock` is advanced by on each call
        self.clock = None  # anything with `advance(seconds)`: a test's manual clock
        self.limits: list[float | None] = []

    def limit(self, seconds: float | None) -> None:
        self.limits.append(seconds)

    def _enter(self, name: str, *args) -> None:
        self.calls.append((name, *args))
        if self.clock is not None and name in self.delays:
            self.clock.advance(self.delays[name])
        mode = self.fail.get(name)
        if mode == "error":
            raise WindowsError(f"{name} failed")
        if mode == "timeout":
            raise WindowsError(f"{name} timed out")
        if mode == "raise":
            raise RuntimeError(f"{name} blew up")
        if name in ("server", "list", "open") and not self.session_alive:
            raise WindowsError("no claude-tmux session")

    def add(self, key: str | None = None, name: str = "x", viewed: bool = False, panes: int = 1, pane_dead: bool = False,
            status: int | None = None, signal: int | None = None, start_command: str = "") -> str:
        window_id = f"@{self.next_id}"
        self.next_id += 1
        self.rows[window_id] = {"window_id": window_id, "key": key, "viewed": viewed, "panes": panes, "name": name,
                                "pane_dead": pane_dead, "pane_dead_status": status, "pane_dead_signal": signal,
                                "start_command": start_command}
        self.order.append(window_id)
        if self.active is None:
            self.active = window_id
        return window_id

    def server(self) -> str:
        self._enter("server")
        return self.server_id

    def list(self) -> list[dict]:
        self._enter("list")
        return [dict(self.rows[i]) for i in self.order]

    def open(self, key: str, name: str, command: list[str]) -> str:
        self._enter("open", key, name)
        return self.add(key=key, name=name, start_command=" ".join(command))

    def own_window(self) -> str | None:
        self._enter("own_window")
        return self.own

    def mark(self, window_id: str, key: str) -> bool:
        self._enter("mark", window_id, key)
        row = self.rows.get(window_id)
        if row is None or row["key"] not in (None, key):
            return False
        row["key"] = key
        return True

    def _guard(self, window_id: str, key: str) -> dict | None:
        row = self.rows.get(window_id)
        return row if row is not None and row["key"] == key else None

    def rename(self, window_id: str, key: str, name: str) -> bool:
        self._enter("rename", window_id, key, name)
        row = self._guard(window_id, key)
        if row is None:
            return False
        row["name"] = name
        return True

    def close(self, window_id: str, key: str) -> bool:
        self._enter("close", window_id, key)
        row = self._guard(window_id, key)
        if row is None or row["viewed"] or row["panes"] != 1:
            return False
        del self.rows[window_id]
        self.order.remove(window_id)
        return True

    def respawn(self, window_id: str, key: str) -> bool:
        self._enter("respawn", window_id, key)
        row = self._guard(window_id, key)
        if row is None or row["panes"] != 1 or not row["pane_dead"]:
            return False
        row.update(pane_dead=False, pane_dead_status=None, pane_dead_signal=None)
        return True

    def viewed(self, window_id: str) -> bool:
        self._enter("viewed", window_id)
        return bool(self.rows.get(window_id, {}).get("viewed"))

    def client_activity(self, window_id: str) -> int:
        self._enter("client_activity", window_id)
        return self.activity.get(window_id, 10 ** 9)

    def select(self, window_id: str) -> bool:
        self._enter("select", window_id)
        if window_id not in self.rows:
            return False
        self.active = window_id
        return True

    def alive(self) -> bool:
        self._enter("alive")
        return self.session_alive


# ----------------------------------------------------------------------------- the saved file

def saved_path() -> Path:
    return store.state_dir() / "windows.json"


def load_saved() -> dict:
    """windows.json; a missing or unreadable file counts as empty (marked windows in tmux are then adopted)."""
    try:
        data = json.loads(saved_path().read_text())
    except (OSError, ValueError):
        return empty_saved()
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("windows"), dict):
        return empty_saved()
    if not all(entry_usable(entry) for entry in data["windows"].values()):
        return empty_saved()
    return data


def entry_usable(entry: object) -> bool:
    """A saved entry the decision code can subscript: a hollow or mistyped one makes the whole file count as empty (the
    windows are then adopted again) instead of failing every pass."""
    if not isinstance(entry, dict):
        return False
    for field, ok in (("window_id", lambda v: v is None or isinstance(v, str)),
                      ("opened_at", lambda v: isinstance(v, int) and not isinstance(v, bool)),
                      ("closed_by_user", lambda v: isinstance(v, bool)),
                      ("over_since", lambda v: v is None or (isinstance(v, int) and not isinstance(v, bool))),
                      ("subject", lambda v: isinstance(v, str)),
                      ("respawns", lambda v: isinstance(v, list))):
        if field not in entry or not ok(entry[field]):
            return False
    return True


def save_saved(saved: dict) -> None:
    store.ensure_state()
    store.write_atomic(saved_path(), json.dumps(saved, sort_keys=True, indent=1) + "\n")


def apply_action(win: Windows, action: dict, saved: dict) -> tuple[bool, str]:
    """Run one action against tmux and record what it changed in `saved` (in place). (ok, why not)."""
    kind, key = action["action"], action.get("key")
    entry = saved["windows"].get(key) if key else None
    try:
        if kind == "open":
            window_id = win.open(key, action["name"], [SCRIPT, "window", key])
            if entry is not None:
                entry["window_id"] = window_id
            return True, ""
        if kind == "mark":
            return (win.mark(action["window_id"], key), "mark refused")
        if kind == "rename":
            return (win.rename(action["window_id"], key, action["name"]), "rename refused")
        if kind == "close":
            closed = win.close(action["window_id"], key)
            if closed and action.get("forget"):
                saved["windows"].pop(key, None)  # a close the pass made itself is never the user's close
            return (closed, "close refused")
        if kind == "respawn":
            return (win.respawn(action["window_id"], key), "respawn refused")
        if kind == "log":
            log_event(action["event"], action["why"], key)
            return True, ""
    except WindowsError as exc:
        return False, str(exc)
    return False, f"unknown action {kind}"


# ----------------------------------------------------------------------------- on-demand open

def open_now(ref: str, win: Windows | None = None, titles: dict[str, str] | None = None) -> tuple[bool, str]:
    """Open (or adopt) the window of the owner `ref` names: the one function behind `window-open`, `make plan-window` and
    the overview's Enter-open. An explicit request: it ignores OFF and observe mode, but refuses when `windows` is not 1.
    Returns (ok, one plain line)."""
    config = store.load_config()
    if not config.get("valid") or config.get("windows") != 1:
        return False, "windows are off: set windows to 1"
    try:
        with store.locked(wait=5.0, name="windows-lock"):
            return _open_locked(ref, win or RealWindows(), titles)
    except store.LockBusy:
        return False, "another window pass is running: try again in a moment"
    except (store.StoreError, OSError) as exc:
        return False, f"cannot open the window: {type(exc).__name__}"


def _open_locked(ref: str, win: Windows, titles: dict[str, str] | None) -> tuple[bool, str]:
    chains, runs, unreadable = read_state()
    if unreadable:  # fail closed: the plan may be among the files that could not be read
        return False, "chain state is unreadable: try again in a moment"
    key = resolve_owner(ref, chains, runs)
    if key is None:
        return False, f"no plan or master run matches {ref}"
    if titles is None:
        titles = titles_for(owners_of(chains, runs), {key})  # every live owner's title, so names stay distinct
    owners = owners_of(chains, runs, titles)
    owner = next((o for o in owners if o["key"] == key), None)
    if owner is None:
        return False, f"no plan or master run matches {ref}"
    if owner["over"]:
        return False, f"{key} has no unfinished chain or master run: no window to open"
    owner["force"] = True
    try:
        server = win.server()
        actual = win.list()
    except WindowsError as exc:
        return False, f"tmux is not reachable: {exc}"
    saved = load_saved()
    entry = saved["windows"].get(key)
    if entry is not None:
        entry["closed_by_user"] = False
    actions, new_saved = plan_windows(owners, saved, actual, store.now(), only=key, server=server)
    wanted = [a for a in actions if a["action"] in ("open", "mark")]
    name = next((a["name"] for a in wanted if a["action"] == "open"), None)
    if not wanted:
        save_saved(new_saved)  # nothing to run: an adopted window or a cleared `closed_by_user` is all there is to keep
        row = next((r for r in actual if r.get("key") == key), None)
        if row is None:
            return False, f"nothing to open for {key}"
        return True, f"opened window {row['name']} for {key}"
    for action in wanted:
        ok, why = apply_action(win, action, new_saved)
        if not ok:
            return False, f"could not open the window for {key}: {why}"
        save_saved(new_saved)
    try:
        row = next((r for r in win.list() if r.get("key") == key), None)
    except WindowsError:
        row = None  # the window is open; only the name for the message is lost
    return True, f"opened window {name or (row['name'] if row else key)} for {key}"


# ----------------------------------------------------------------------------- the scheduled pass

PASS_MIN_LEFT = 15.0  # seconds of the tick budget that must be left for the pass to start
PASS_CAP = 10.0  # the pass ends within this many seconds
FAILING_FILE = "windows-failing"
FAILING_WARN_AFTER = 1800


class MonotonicClock:
    def monotonic(self) -> float:
        return time.monotonic()


def titles_for(owners: list[dict], extra: set[str] | frozenset[str] = frozenset()) -> dict[str, str]:
    """The cut plan title of every live owner and of the keys in `extra` (owners whose window is saved): a lenient read of
    each plan file, never a board or `plan_lifecycle` scan."""
    titles: dict[str, str] = {}
    for owner in owners:
        key = owner["key"]
        if key == PLANS_KEY or (owner["over"] and key not in extra):
            continue
        repo, _, plan = key.partition("/")
        titles[key] = stage_chain_text.plan_title(repo, plan, NAME_CAP)
    return titles


def failing_path() -> Path:
    return store.state_dir() / FAILING_FILE


def failing_since() -> int | None:
    """When the passes started failing (`windows-failing`); None when absent or unreadable (counts as not failing)."""
    try:
        text = failing_path().read_text().strip()
    except OSError:
        return None
    return int(text) if re.fullmatch(r"\d{1,12}", text) else None


def mark_failing(stamp: int) -> None:
    """Written by the pass on the first failed pass only; later failures leave the file (and its time) alone."""
    path = failing_path()
    if path.exists() and failing_since() is not None:
        return
    store.ensure_state()
    store.write_atomic(path, f"{stamp}\n")


def clear_failing() -> None:
    failing_path().unlink(missing_ok=True)


def note(event: str, key: str, why: str, stamp: int) -> None:
    """One event, throttled per (event, key, text): the same text again within an hour is not logged. Never raises."""
    if quiet_ok(f"{event}:{key}", why, stamp):
        log_event(event, why, key)


def windows_pass(deadline: float, stamp: int, win: Windows | None, clock: MonotonicClock | None = None) -> None:
    """The scheduled pass, run last in every tick: open, rename and close the plan windows. It never raises, never
    changes a chain file, and does nothing when `windows` is not 1, OFF exists, the mode is not live, `win` is None, less
    than 15 s of the tick (`deadline`, a monotonic time) is left, or another pass or `window-open` holds `windows-lock`."""
    clock = clock or MonotonicClock()
    try:
        _windows_pass(deadline, stamp, win, clock)
    except Exception as exc:  # noqa: BLE001 - a window problem must never reach a chain, an alert or the exit code
        note("window-error", "pass", f"window pass failed: {type(exc).__name__}", stamp)


def _windows_pass(deadline: float, stamp: int, win: Windows | None, clock: MonotonicClock) -> None:
    config = store.load_config()
    if config.get("windows") != 1:
        if config.get("windows_bad"):
            note("window-config", "windows", "config value `windows` is not the integer 1: windows stay off", stamp)
        return
    if win is None or store.read_off() is not False or store.read_mode() != "live":
        return
    if deadline - clock.monotonic() < PASS_MIN_LEFT:
        return
    try:
        with store.locked(wait=0.0, name="windows-lock"):
            _locked_pass(stamp, win, clock)
    except store.LockBusy:
        return  # another pass or a `window-open` is working
    except (store.StoreError, OSError) as exc:
        note("window-error", "pass", f"window pass could not run: {type(exc).__name__}", stamp)


def _locked_pass(stamp: int, win: Windows, clock: MonotonicClock) -> None:
    started = clock.monotonic()

    def capped() -> bool:
        return clock.monotonic() - started >= PASS_CAP

    chains, runs, unreadable = read_state()
    if unreadable:  # fail closed: a missing owner would read as over, and its window would be closed or dropped
        note("window-error", "state", "chain state is unreadable: the window pass did nothing", stamp)
        return
    saved = load_saved()
    titles = titles_for(owners_of(chains, runs), set(saved["windows"]))
    owners = owners_of(chains, runs, titles)
    win.limit(max(0.2, PASS_CAP - (clock.monotonic() - started)))
    try:
        try:
            server = win.server()
            if capped():
                note("window-error", "pass", "window pass hit its 10 s cap before listing windows", stamp)
                return
            actual = win.list()
        except Exception as exc:  # noqa: BLE001 - tmux failed, hung or is missing: an error, never "no windows"
            note("window-error", "tmux", f"tmux is not answering: {stage_result.mask(str(exc))[:200]}", stamp)
            mark_failing_quietly(stamp)
            return
        clear_failing_quietly()
        actions, new_saved = plan_windows(owners, saved, actual, stamp, server=server)
        for key, item in new_saved["windows"].items():
            if item.get("closed_by_user") and not (saved["windows"].get(key) or {}).get("closed_by_user") \
                    and saved["windows"].get(key) is not None:
                note("window-closed-by-user", key, f"{key}: the window was closed by the user", stamp)
        if new_saved != saved:
            save_saved(new_saved)
        for action in actions:
            if capped():
                note("window-error", "pass", "window pass hit its 10 s cap with actions left", stamp)
                break
            run_action(win, action, new_saved, stamp)
            save_saved(new_saved)  # after every action: a crash between two leaves what was done recorded
    finally:
        win.limit(None)


def mark_failing_quietly(stamp: int) -> None:
    try:
        mark_failing(stamp)
    except OSError as exc:
        note("window-error", "failing-file", f"cannot write {FAILING_FILE}: {type(exc).__name__}", stamp)


def clear_failing_quietly() -> None:
    with contextlib.suppress(OSError):
        clear_failing()


EVENT_OF = {"open": "window-opened", "rename": "window-renamed", "close": "window-closed", "respawn": "window-respawned"}


def run_action(win: Windows, action: dict, saved: dict, stamp: int) -> None:
    """One action through `apply_action` (which also drops the saved entry of a close the pass made itself, so that close
    is never read as the user's), then its event: the outcome, or the error that stopped it."""
    kind, key = action["action"], action.get("key") or ""
    try:
        ok, why = apply_action(win, action, saved)
    except Exception as exc:  # noqa: BLE001
        ok, why = False, f"{type(exc).__name__}"
    if not ok:
        note("window-error", key, f"{kind} failed: {stage_result.mask(why)[:200]}", stamp)
        return
    event = EVENT_OF.get(kind)
    if event is None:
        return
    detail = action.get("name") or action.get("window_id") or ""
    if kind == "open":
        detail = f"{detail} as {((saved.get('windows') or {}).get(key) or {}).get('window_id')}"
    if kind == "respawn":
        detail = f"{action.get('window_id')} ({action.get('why')})"
    note(event, key, f"{kind} {detail}".strip(), stamp)
