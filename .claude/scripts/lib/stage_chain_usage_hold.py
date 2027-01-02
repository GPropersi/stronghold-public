#!/usr/bin/env python3
"""The usage-limit hold as saved state says it is (stdlib only).

One reader of the persisted usage episode (`stage_chain_store.read_episode`) for everything that asks "is a launch held by
a usage limit?": the tick's observations (`stage_chain_cli`) and the queue's hold (`stage_chain_queue`). Nothing here decides
a hold; the episode record is the only source.
"""

from __future__ import annotations

import stage_chain_sessions
import stage_chain_store as store

HOLD_FOREVER = 2 ** 62
PLAN_REVIEWER = "plan-reviewer"  # the stage a start without `--from` begins at

MODEL_RATE_TYPES = {"seven_day_opus": stage_chain_sessions.OPUS, "seven_day_sonnet": stage_chain_sessions.SONNET}


def usage_models(rate_type: object) -> list[str] | None:
    """The models a limit holds: the one a model-specific `rate_type` names; every other (and any unknown) type holds all
    stages (None). Fail closed."""
    model = MODEL_RATE_TYPES.get(rate_type) if isinstance(rate_type, str) else None
    return [model] if model else None


def usage_hold_until() -> int | None:
    """No launch or resume of any stage happens before this time (None: no such hold). It comes only from the persisted
    episode record, whatever state the chains are in: a damaged record holds everything until `chain-resume` replaces it.
    A model limit holds only that model's stages (`usage_hold_stages`)."""
    rec, damaged = store.read_episode()
    if damaged:
        return HOLD_FOREVER
    if rec is None or rec["models"] is not None:
        return None
    return HOLD_FOREVER if rec["unknown_reset"] else rec["hold_until"]


def usage_hold_stages() -> dict[str, int]:
    """{stage: until} for a model-specific limit: the stages on the limited model."""
    rec = store.read_episode()[0]
    if rec is None or rec["models"] is None:
        return {}
    until = HOLD_FOREVER if rec["unknown_reset"] else rec["hold_until"]
    return {stage: until for stage, model in stage_chain_sessions.STAGE_MODELS.items() if model in rec["models"]}
