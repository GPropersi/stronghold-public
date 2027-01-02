"""Usage-limit episodes, the parts the tick drives around the persisted record (`usage-episode.json`): the probe schedule
for a limit with no reset time, the one message of an episode, the further message, the release slots and the exhaustion
of a probe run. The record is the only source of the hold (`stage_chain_usage_hold.usage_hold_until`); nothing here decides it.

Everything runs under the state lock, from the tick (`settle_usage_episode`) or from a chain joining the episode
(`register_usage`). Alerts are enqueued BEFORE the state they describe is saved or the record is marked, so a crash
repeats a message at most once (same episode, one outbox item) and never loses one."""
from __future__ import annotations

import stage_chain
import stage_chain_alerts as alerts
import stage_chain_store as store
import stage_chain_text as text

MOVED_LATER = 3600  # the end of the hold moving later by more than this is worth one further message


def plan_of(chain: dict) -> str:
    return f"{chain['repo']}/{chain['plan']}"


def members(rec: dict, chains: list[dict]) -> list[dict]:
    return [c for c in chains if c["chain_id"] in rec["chains"]]


def waiting(rec: dict, chains: list[dict]) -> list[dict]:
    """The episode's chains still held, the earliest limit first."""
    held = [c for c in members(rec, chains) if c.get("state") == "usage-limited"]
    return sorted(held, key=lambda c: (c.get("usage_hit_at") or 0, c["chain_id"]))


def first_stop(rec: dict) -> int:
    """The earliest first stop of the episode's chains (a record without it reads as `started_at`)."""
    first = rec.get("first_stop_at")
    return first if stage_chain.is_int(first) else rec["started_at"]


def next_probe_at(rec: dict) -> int:
    """When the next try is due: 30 minutes after the last one while that one was made in the first 6 hours of the week,
    an hour after it later."""
    last = rec.get("last_probe_at")
    base = last if stage_chain.is_int(last) else rec["started_at"]
    early = base < first_stop(rec) + stage_chain.USAGE_PROBE_EARLY_FOR
    return base + (stage_chain.USAGE_PROBE_EARLY if early else stage_chain.USAGE_PROBE_LATE)


def probe_open(chain: dict) -> bool:
    probe = chain.get("usage_probe")
    return isinstance(probe, dict) and "result" not in probe


def in_flight(rec: dict, chains: list[dict]) -> bool:
    """Is a probe running right now (resumed, not yet answered nor given up)?"""
    return any(probe_open(c) and c.get("state") != "usage-limited" for c in members(rec, chains))


def last_pass(chain: dict) -> int:
    """When this chain last lost its turn: the later of its last refused try and its last deferral (0: never)."""
    refused = chain.get("usage_refused")
    stamps = [refused.get("at", refused.get("since")) if isinstance(refused, dict) else None, chain.get("usage_deferred_at")]
    return max((s for s in stamps if stage_chain.is_int(s)), default=0)


def prober(rec: dict, chains: list[dict], stamp: int) -> dict | None:
    """The held chain that tries next. A candidate has no reset time, no failed stop (`usage_probe_stuck`), is past its
    quick-hit wait (`usage_not_before`) and is before its week end. Chains that lost no turn go first, the earliest limit
    first; then the ones refused, deferred for room or silent, the oldest loss first. A chain that left hands the turn to
    the next one without resetting the count (the count is the record's)."""
    candidates = []
    for chain in waiting(rec, chains):
        wait = chain.get("usage_not_before")
        if stage_chain.is_int(chain.get("usage_reset_at")) or chain.get("usage_probe_stuck") \
                or (stage_chain.is_int(wait) and wait > stamp) or stamp >= stage_chain.usage_week_end(chain, stamp):
            continue
        candidates.append(chain)
    if not candidates:
        return None
    return min(candidates, key=lambda c: (last_pass(c) > 0, last_pass(c), c.get("usage_hit_at") or 0, c["chain_id"]))


def probe_turn(chains: list[dict], chain: dict, stamp: int) -> bool:
    """Observation `usage_probe_turn`: is this chain the one that tries now (one at a time, 30 minutes apart in the first 6
    hours of the week and an hour apart after)?"""
    rec, damaged = store.read_episode()
    if damaged or rec is None or not rec["unknown_reset"]:
        return False
    chosen = prober(rec, chains, stamp)
    return chosen is not None and chosen["chain_id"] == chain["chain_id"] and stamp >= next_probe_at(rec) \
        and not in_flight(rec, chains)


def hold_view(chains: list[dict], stamp: int) -> dict | None:
    """What `chain-ls`, `chain-show`, the window and the overview say about a hold (None: no hold)."""
    rec, damaged = store.read_episode()
    if damaged or rec is None:
        return None
    held = waiting(rec, chains)
    first = next(iter(held), None)
    probe = next_probe_at(rec)
    ends = max((stage_chain.usage_week_end(c, stamp) for c in held), default=first_stop(rec) + stage_chain.USAGE_WEEK)
    return {"now": stamp, "unknown": rec["unknown_reset"], "until": rec["hold_until"], "next_probe": probe,
            "next_try": max(probe if rec["unknown_reset"] else rec["hold_until"], stamp), "ends_at": ends,
            "weekly": text.usage_label(rec.get("rate_type")) not in (None, "session"),
            "off": store.read_off() is not False,  # chaining is off (or cannot be checked): no text promises a try
            "plan": plan_of(first) if first is not None else None}


def resave_slots(rec: dict, chains: list[dict], stamp: int) -> int:
    """The end of the hold moved: every held chain's release slot is saved again from the new end, 90 s apart, in the
    order they had. A held chain's own reset is raised to the hold's (or filled when it has none), so its week end follows
    the hold; a reset later than `stamp` that way drops the chain's refusal (the old reason returns with the next refused
    try). Returns how many chains changed."""
    held = sorted(waiting(rec, chains), key=lambda c: (c.get("usage_release_at") or 0, c.get("usage_hit_at") or 0, c["chain_id"]))
    reset = rec["hold_until"] - stage_chain.USAGE_HOLD
    changed = 0
    for index, chain in enumerate(held):
        slot = rec["hold_until"] + index * stage_chain.USAGE_SPREAD
        own = chain.get("usage_reset_at")
        raise_reset = not stage_chain.is_int(own) or own < reset
        if chain.get("usage_release_at") != slot or raise_reset:
            chain["usage_release_at"] = slot
            if raise_reset:
                chain["usage_reset_at"] = reset
                if reset > stamp:
                    chain.pop("usage_refused", None)
            store.save_chain(chain)
            changed += 1
    return changed


def first_plan(rec: dict, chains: list[dict]) -> str:
    """The plan the messages name in their resume command: the earliest held chain's."""
    held = waiting(rec, chains)
    return plan_of(held[0]) if held else "<plan>"


def enqueue_limit_message(message: str, stamp: int) -> None:
    """The one outbox item of an episode (slot `usagelimit`, sent at once inside the usual gap)."""
    alerts.enqueue({"kind": "info", "plan": alerts.GLOBAL_PLAN, "stage": "usage-limit", "slot": "usagelimit", "immediate": True,
                    "text": message}, None, stamp)


def first_message(rec: dict, chains: list[dict], stamp: int) -> None:
    """The one message of the episode, sent at once. `messaged` is set only after it is in the outbox."""
    enqueue_limit_message(text.usage_message(rec, len(rec["chains"]), first_plan(rec, chains), stamp), stamp)
    rec["messaged"] = True


def further_message(rec: dict, chains: list[dict], widened: bool, stamp: int) -> None:
    """The at most one further message: the hold now covers every stage, or its end moved later by more than an hour."""
    enqueue_limit_message(text.usage_change_message(rec, widened, first_plan(rec, chains), stamp), stamp)
    rec["further_sent"] = True


def convert_to_release(rec: dict, chains: list[dict], answered: list[dict], stamp: int) -> None:
    """A probe was answered: the limit is over. The record becomes an ended known one (the held chains are released on
    the usual slots, 90 s apart from now, and the record goes when none is left)."""
    for chain in answered:
        chain.pop("usage_probe", None)
        store.save_chain(chain)
    rec.update(unknown_reset=False, reset_at=stamp - stage_chain.USAGE_HOLD, hold_until=stamp)
    for index, chain in enumerate(waiting(rec, chains)):
        chain["usage_reset_at"] = stamp - stage_chain.USAGE_HOLD
        chain["usage_release_at"] = stamp + index * stage_chain.USAGE_SPREAD
        store.save_chain(chain)
    store.write_episode(rec)
    store.append_events_quietly([{"ts": stamp, "event": "usage-probe-released", "chains": len(rec["chains"]), "probes": rec["probes"]}])


def exhaust(rec: dict, chains: list[dict], due: list[dict], stamp: int) -> None:
    """The week of each chain in `due` (held ones whose `usage_week_end` has come, known and unknown resets alike) is over:
    each goes to the user, and ONE global needs-you item names them and every chain still `needs-user` from an earlier
    exhaustion (those get the new episode id, so the item stays until all are resumed and no per-chain notice is added).
    The episode id carries the stamp, so a later exhaustion is sent again. The record is removed only when no chain is
    held and no probe is in flight; otherwise `first_stop_at` is recomputed from the chains that remain."""
    episode = f"{alerts.USAGE_EXHAUSTED_PREFIX}{stamp}"
    ids = {c["chain_id"] for c in due}
    earlier = [c for c in chains if c["chain_id"] not in ids and alerts.exhausted_episode(c) is not None]
    alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": "usage-limit", "slot": alerts.USAGE_EXHAUSTED_SLOT,
                    "episode": episode, "text": text.usage_exhausted_text([plan_of(c) for c in [*due, *earlier]])}, None, stamp)
    for chain in earlier:
        chain["usage_cause"]["exhausted"] = episode
        store.save_chain(chain)
    for chain in due:
        decision = stage_chain.usage_exhausted(chain, stamp, episode)
        store.save_chain(decision.chain)
        for index, other in enumerate(chains):
            if other["chain_id"] == chain["chain_id"]:
                chains[index] = decision.chain
        store.append_events_quietly(decision.events)
    rec["chains"] = [cid for cid in rec["chains"] if cid not in ids]
    left = [c for c in members(rec, chains) if c.get("state") == "usage-limited" or probe_open(c)]
    if not left:
        store.clear_episode()
        return
    rec["first_stop_at"] = min(stage_chain.usage_since_of(c, stamp) for c in left)
    store.write_episode(rec)


def settle_week_end(chains: list[dict], stamp: int) -> dict | None:
    """Every held chain whose own week has ended goes to the user (the tick decides this, never the pure machine). Returns
    the episode record as it stands afterwards (None: no record)."""
    rec, damaged = store.read_episode()
    if damaged or rec is None:
        return None
    due = [c for c in waiting(rec, chains) if stamp >= stage_chain.usage_week_end(c, stamp)]
    if not due:
        return rec
    exhaust(rec, chains, due, stamp)
    return store.read_episode()[0]


def release_stuck(rec: dict, chains: list[dict]) -> None:
    """The probe time has come, nothing is in flight and every held chain with no reset time failed its stop: the flags
    are cleared (saved) so the earliest tries again in this tick (the guarded stop still protects a busy session). The
    probe clock does not move."""
    held = [c for c in waiting(rec, chains) if not stage_chain.is_int(c.get("usage_reset_at"))]
    if held and all(c.get("usage_probe_stuck") for c in held):
        for chain in held:
            chain.pop("usage_probe_stuck", None)
            store.save_chain(chain)


def settle_probes(rec: dict, chains: list[dict], stamp: int) -> None:
    """Start of a tick, for an episode with no reset time: a probe answered releases everyone; a probe that started is
    counted once and moves the probe clock (a refused one moved it when it was refused); when the time has come with
    nobody in flight and every held chain stuck, the flags are cleared. A tick with nobody to try moves nothing. The week
    end is `settle_week_end`'s, not this function's."""
    answered = [c for c in members(rec, chains) if isinstance(c.get("usage_probe"), dict) and c["usage_probe"].get("result") == "ok"]
    if answered:
        convert_to_release(rec, chains, answered, stamp)
        return
    started = [c["usage_probe"]["at"] for c in members(rec, chains) if isinstance(c.get("usage_probe"), dict)
               and stage_chain.is_int(c["usage_probe"].get("at")) and c["usage_probe"]["at"] > (rec.get("last_probe_at") or 0)]
    if started:
        rec["probes"] += 1
        rec["last_probe_at"] = max(started)
        store.write_episode(rec)
    elif stamp >= next_probe_at(rec) and not in_flight(rec, chains):
        release_stuck(rec, chains)
    if not waiting(rec, chains) and not in_flight(rec, chains):
        store.clear_episode()
