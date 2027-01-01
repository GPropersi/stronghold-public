"""Usage-limit episodes, the parts the tick drives around the persisted record (`usage-episode.json`): the probe schedule
for a limit with no reset time, the one message of an episode, the further message, the release slots and the exhaustion
of a probe run. The record is the only source of the hold (`stage_chain_cli.usage_hold_until`); nothing here decides it.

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


def next_probe_at(rec: dict) -> int:
    last = rec.get("last_probe_at")
    return (last if stage_chain.is_int(last) else rec["started_at"]) + stage_chain.USAGE_PROBE


def probe_open(chain: dict) -> bool:
    probe = chain.get("usage_probe")
    return isinstance(probe, dict) and "result" not in probe


def in_flight(rec: dict, chains: list[dict]) -> bool:
    """Is a probe running right now (resumed, not yet answered nor given up)?"""
    return any(probe_open(c) and c.get("state") != "usage-limited" for c in members(rec, chains))


def prober(rec: dict, chains: list[dict]) -> dict | None:
    """The held chain with the earliest limit that has no reset time and whose last stop failed no probe: it tries next.
    A chain that left hands the turn to the next one without resetting the count (the count is the record's)."""
    candidates = [c for c in waiting(rec, chains) if not stage_chain.is_int(c.get("usage_reset_at"))
                  and not c.get("usage_probe_stuck")]
    return candidates[0] if candidates else None


def probe_turn(chains: list[dict], chain: dict, stamp: int) -> bool:
    """Observation `usage_probe_turn`: is this chain the one that tries now (one at a time, every USAGE_PROBE seconds)?"""
    rec, damaged = store.read_episode()
    if damaged or rec is None or not rec["unknown_reset"] or rec["probes"] >= stage_chain.USAGE_PROBES_MAX:
        return False
    chosen = prober(rec, chains)
    return chosen is not None and chosen["chain_id"] == chain["chain_id"] and stamp >= next_probe_at(rec) \
        and not in_flight(rec, chains)


def hold_view(chains: list[dict], stamp: int) -> dict | None:
    """What `chain-ls`, `chain-show`, the window and the overview say about a hold (None: no hold)."""
    rec, damaged = store.read_episode()
    if damaged or rec is None:
        return None
    first = next(iter(waiting(rec, chains)), None)
    return {"now": stamp, "unknown": rec["unknown_reset"], "until": rec["hold_until"], "next_probe": next_probe_at(rec),
            "weekly": text.usage_label(rec.get("rate_type")) not in (None, "session"),
            "plan": plan_of(first) if first is not None else None}


def resave_slots(rec: dict, chains: list[dict]) -> int:
    """The end of the hold moved: every held chain's release slot is saved again from the new end, 90 s apart, in the
    order they had. Returns how many chains changed."""
    held = sorted(waiting(rec, chains), key=lambda c: (c.get("usage_release_at") or 0, c.get("usage_hit_at") or 0, c["chain_id"]))
    reset = rec["hold_until"] - stage_chain.USAGE_HOLD
    changed = 0
    for index, chain in enumerate(held):
        slot = rec["hold_until"] + index * stage_chain.USAGE_SPREAD
        own = chain.get("usage_reset_at")
        if chain.get("usage_release_at") != slot or not stage_chain.is_int(own):
            chain["usage_release_at"] = slot
            if not stage_chain.is_int(own):
                chain["usage_reset_at"] = reset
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


def exhaust(rec: dict, chains: list[dict], stamp: int) -> None:
    """Every probe failed: the held chains go to the user, one global notice names them all, the record is removed."""
    episode = f"{alerts.USAGE_EXHAUSTED_PREFIX}{rec['started_at']}"
    held = waiting(rec, chains)
    alerts.enqueue({"kind": "needs-you", "plan": alerts.GLOBAL_PLAN, "stage": "usage-limit", "slot": alerts.USAGE_EXHAUSTED_SLOT,
                    "episode": episode, "text": text.usage_exhausted_text([plan_of(c) for c in held])}, None, stamp)
    for chain in held:
        decision = stage_chain.usage_exhausted(chain, stamp, episode)
        store.save_chain(decision.chain)
        for index, other in enumerate(chains):
            if other["chain_id"] == chain["chain_id"]:
                chains[index] = decision.chain
        store.append_events_quietly(decision.events)
    store.clear_episode()


def settle_probes(rec: dict, chains: list[dict], stamp: int) -> None:
    """Start of a tick, for an episode with no reset time: a probe answered releases everyone; a probe that started is
    counted once; with no chain left to try the 30-minute ticks still count; twelve probes with none running end it."""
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
    elif stamp >= next_probe_at(rec) and prober(rec, chains) is None and not in_flight(rec, chains) \
            and rec["probes"] < stage_chain.USAGE_PROBES_MAX:
        rec["probes"] += 1  # nothing can try (every held chain's stop failed, or none is left): the time still counts
        rec["last_probe_at"] = stamp
        store.write_episode(rec)
    held = waiting(rec, chains)
    if not held and not in_flight(rec, chains):
        store.clear_episode()
    elif rec["probes"] >= stage_chain.USAGE_PROBES_MAX and not in_flight(rec, chains):
        exhaust(rec, chains, stamp)
