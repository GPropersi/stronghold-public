#!/usr/bin/env python3
"""The landing file: how `stronghold-land.sh` pauses the stage-chain watcher while it updates the live tree.

File: <state dir>/landing (JSON). `state` is `running` (a landing in progress: chains pause while its pid is
alive) or `held` (the push may have reached main but the live tree is not updated: chains stay paused, whatever
the pid, until the recovery command removes the file). An unreadable file or an unknown state counts as `held`
(fail closed). Only a `running` file whose pid is dead is stale: it is removed and logged.
`stage-chain.sh tick` and `masters` call `pause_reason()` first and end with exit 0 when it returns text.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import stage_chain_store as store
import stage_result

FILE_NAME = "landing"
STATES = ("running", "held")


def path() -> Path:
    return stage_result.state_dir() / FILE_NAME


def pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read() -> tuple[str, dict]:
    """(`none`, {}) when there is no file; (`running`|`held`, data) otherwise; unreadable or unknown is `held`."""
    try:
        text = path().read_text()
    except FileNotFoundError:
        return "none", {}
    except OSError:
        return "held", {}
    try:
        data = json.loads(text)
    except ValueError:
        return "held", {}
    if not isinstance(data, dict) or data.get("state") not in STATES:
        return "held", {}
    return data["state"], data


def write(state: str, sha: str, recovery: str, extra: dict | None = None) -> None:
    """`extra` (branch, plan, origin_main of the landing) lets `recover` rebuild a missing landed record."""
    store.ensure_state()
    body = {**(extra or {}), "state": state, "sha": sha, "pid": os.getpid(), "time": int(time.time()),
            "recovery": recovery}
    store.write_atomic(path(), json.dumps(body) + "\n")


def remove() -> None:
    try:
        path().unlink()
    except FileNotFoundError:
        pass


def recovery_text(data: dict) -> str:
    value = data.get("recovery")
    return value if isinstance(value, str) and value else "stronghold-land.sh recover"


def pause_reason() -> str | None:
    """Why chains must not run now, or None. Removes (and logs) a stale `running` file whose pid is dead."""
    state, data = read()
    if state == "none":
        return None
    if state == "running":
        if pid_alive(data.get("pid")):
            return f"landing in progress ({str(data.get('sha', ''))[:7]}, pid {data.get('pid')})"
        remove()
        print(f"stage-chain: removed a stale landing file (pid {data.get('pid')} is gone)", file=sys.stderr)
        return None
    return f"landing held: the live tree may not be updated; recover with: {recovery_text(data)}"
