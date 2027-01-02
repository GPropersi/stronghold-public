#!/usr/bin/env python3
"""The start queue's document: its shape and what makes it valid (stdlib only, no disk and no state).

`stage_chain_store` validates with this before it writes `queue.json`, and `stage_chain_queue` (the view) re-exports it,
so the rules live in one place and the store needs nothing from the view.

    {"schema": 1, "entries": [entry, ...]}
    entry = {"id": "q-<epoch>-<8 hex>", "kind": "plan" | "master", "plan": "<bucket>/<name>", "from_stage": str | None,
             "request": str | None, "waits_for": [{"kind": "plan" | "master", "plan": "<bucket>/<name>"}, ...],
             "hold": str | None, "added_at": int, "refused": {"code", "reason", "at"} | None,
             "last_hold": {"code", "reason", "at"} | None}
"""

from __future__ import annotations

import re
import uuid

import stage_chain

SCHEMA = 1
KINDS = ("plan", "master")
HOLD_MAX = 200
ENTRY_KEYS = ("id", "kind", "plan", "from_stage", "request", "waits_for", "hold", "added_at", "refused", "last_hold")
MARK_KEYS = ("code", "reason", "at")
DAMAGED_TEXT = ("queue.json is damaged and nothing starts from it; make chain-queue-repair moves it aside to "
                "queue.json.corrupt-<stamp> (kept), starts an empty queue, and the entries must be added again")
PLAN_REF = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)$")


def empty_doc() -> dict:
    return {"schema": SCHEMA, "entries": []}


def new_entry_id(stamp: int) -> str:
    """Built like `stage_chain_store.new_chain_id`: the random part keeps ids unique across a repair or a lost file."""
    return f"q-{stamp}-{uuid.uuid4().hex[:8]}"


def split_ref(ref: str) -> tuple[str, str]:
    """(bucket, name) of a `<bucket>/<name>` reference the validation already accepted."""
    bucket, _slash, name = ref.partition("/")
    return bucket, name


def _mark_problems(label: str, mark: object) -> list[str]:
    if mark is None:
        return []
    if not isinstance(mark, dict) or set(mark) != set(MARK_KEYS):
        return [f"{label} is not an object with code, reason and at"]
    problems = []
    if not stage_chain.is_int(mark["code"]):
        problems.append(f"{label} code is not an integer")
    if not isinstance(mark["reason"], str):
        problems.append(f"{label} reason is not text")
    if not stage_chain.is_int(mark["at"]):
        problems.append(f"{label} at is not an integer")
    return problems


def _wait_problems(where: str, waits: object) -> list[str]:
    if not isinstance(waits, list):
        return [f"{where}: waits_for is not a list"]
    problems = []
    for item in waits:
        if not isinstance(item, dict) or set(item) != {"kind", "plan"} or item["kind"] not in KINDS \
                or not isinstance(item["plan"], str) or not PLAN_REF.match(item["plan"]):
            problems.append(f"{where}: a waits_for item is not a kind and a <bucket>/<name>")
    return problems


def _request_problems(where: str, entry: dict) -> list[str]:
    """`request` is present exactly when the entry starts at plan-creator, and only for a plan."""
    request, stage = entry["request"], entry["from_stage"]
    problems = []
    if stage is not None and (not isinstance(stage, str) or not stage_chain.NAME_RE.match(stage)):
        problems.append(f"{where}: from_stage is not a stage name")
    if entry["kind"] == "master":
        if stage is not None or request is not None:
            problems.append(f"{where}: a master takes neither from_stage nor request")
        return problems
    if request is not None and not isinstance(request, str):
        return problems + [f"{where}: request is not text"]
    if stage == stage_chain.FIRST_STAGE and request is None:
        problems.append(f"{where}: from_stage plan-creator needs a request")
    elif request is not None:
        if stage not in (None, stage_chain.FIRST_STAGE):
            problems.append(f"{where}: a request goes only with a start at plan-creator")
        elif stage is None:
            problems.append(f"{where}: a request needs from_stage plan-creator")
        elif isinstance(entry["plan"], str) and PLAN_REF.match(entry["plan"]):
            found = stage_chain.request_problems({"request": request, "repo": split_ref(entry["plan"])[0]})
            problems += [f"{where}: {why}" for why in found]
    return problems


def _entry_problems(index: int, entry: object) -> list[str]:
    where = f"entry {index + 1}"
    if not isinstance(entry, dict) or set(entry) != set(ENTRY_KEYS):
        return [f"{where}: not an object with exactly {', '.join(ENTRY_KEYS)}"]
    problems = []
    if not isinstance(entry["id"], str) or not stage_chain.QUEUE_ID.match(entry["id"]):
        problems.append(f"{where}: id is not a queue entry id")
    if entry["kind"] not in KINDS:
        problems.append(f"{where}: kind is not plan or master")
    if not isinstance(entry["plan"], str) or not PLAN_REF.match(entry["plan"]):
        problems.append(f"{where}: plan is not <bucket>/<name>")
    if not stage_chain.is_int(entry["added_at"]):
        problems.append(f"{where}: added_at is not an integer")
    hold = entry["hold"]
    if hold is not None and (not isinstance(hold, str) or len(hold) > HOLD_MAX or "\n" in hold or "\r" in hold):
        problems.append(f"{where}: hold is not one line of at most {HOLD_MAX} characters")
    problems += _wait_problems(where, entry["waits_for"])
    problems += _mark_problems(f"{where}: refused", entry["refused"])
    problems += _mark_problems(f"{where}: last_hold", entry["last_hold"])
    if entry["kind"] in KINDS:
        problems += _request_problems(where, entry)
    if isinstance(entry["waits_for"], list) and any(isinstance(w, dict) and w.get("plan") == entry["plan"]
                                                    for w in entry["waits_for"]):
        problems.append(f"{where}: an entry never waits for itself")
    return problems


def queue_problems(doc: object) -> list[str]:
    """Why a queue document cannot be trusted; empty when valid."""
    if not isinstance(doc, dict) or set(doc) != {"schema", "entries"}:
        return ["queue is not an object with schema and entries"]
    if doc["schema"] != SCHEMA:
        return ["unknown schema"]
    if not isinstance(doc["entries"], list):
        return ["entries is not a list"]
    problems: list[str] = []
    for index, entry in enumerate(doc["entries"]):
        problems += _entry_problems(index, entry)
    if problems:
        return problems
    ids = [entry["id"] for entry in doc["entries"]]
    plans = [entry["plan"] for entry in doc["entries"]]
    if len(set(ids)) != len(ids):
        problems.append("entry ids are not unique")
    if len(set(plans)) != len(plans):
        problems.append("two entries name the same plan")
    return problems
