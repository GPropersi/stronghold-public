#!/usr/bin/env python3
"""The watcher's stop of leftovers in worktrees that no longer exist (stdlib only).

A removed worktree (or a directory under `<repo>/.claude/worktrees/` that git no longer registers) can still have
processes with their cwd there, or queued hostq jobs started there. Each tick, after the merged-worktree cleanup, this pass
asks the world for such leftovers (`CleanupWorld.orphan_candidates`), remembers when it first saw each path in
`orphans.json` (next to the chain state) and stops a path only when it is seen again at least ORPHAN_AFTER seconds later:
`wt_stop.py stop <dir> --unattended --live-sessions <ids>` plus one `--exclude-exe` per SHARED_DAEMONS name, so its
refusals apply unchanged and the emulator's shared adb server is never signalled. An unreadable session listing or
worktree list stops nothing. Every finding and stop is logged (`orphan-found`, `orphan-stop`); a failed or refused stop sends
one message per path. It never changes a chain and never raises for a failed call (the caller wraps it for anything else).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import stage_chain_alerts as alerts  # noqa: E402
import stage_chain_cleanup as cleanup  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_result  # noqa: E402

ORPHAN_AFTER = 300  # a path is stopped only when first seen at least this long ago
SHARED_DAEMONS = cleanup.SHARED_DAEMONS  # executables that serve every worktree: never signalled
SEEN_FILE = "orphans.json"
MAX_NAMED = 3  # paths named in one message
MAX_REASON = cleanup.MAX_REASON


def seen_path() -> Path:
    return store.state_dir() / SEEN_FILE


def load_seen() -> dict[str, dict]:
    """path -> {"first": int, "alerted": bool}. A missing or unreadable file is empty: every path is then 'first seen now',
    which only delays a stop."""
    try:
        data = json.loads(seen_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {path: {"first": row["first"], "alerted": row.get("alerted") is True} for path, row in data.items()
            if isinstance(path, str) and isinstance(row, dict) and isinstance(row.get("first"), int)
            and not isinstance(row.get("first"), bool)}


def save_seen(seen: dict[str, dict]) -> None:
    try:
        store.write_atomic(seen_path(), json.dumps(seen, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"stage-chain: orphans.json not saved ({type(exc).__name__})", file=sys.stderr)


class OrphanPass(cleanup.CleanupPass):
    def run(self) -> None:
        found = self.world.orphan_candidates(self.timeout())
        if found is None:
            return  # unreadable: nothing is learned and nothing stopped
        before = load_seen()
        seen = {path: row for path, row in before.items() if path in found}  # nothing under a path: its entry goes
        for path in found:
            if path not in seen:
                seen[path] = {"first": self.now, "alerted": False}
                self.log("orphan-found", path, "leftovers in a worktree that no longer exists; stopped if still there later")
        due = [path for path in found if self.now - seen[path]["first"] >= ORPHAN_AFTER]
        if not due:
            if seen != before:
                save_seen(seen)
            return
        cwds = self.world.live_session_cwds(self.timeout())
        if cwds is None:
            if seen != before:
                save_seen(seen)
            return  # the live sessions are unknown: stopping could take one's process
        failed: list[tuple[str, str, str]] = []
        for path in due:
            if store.launch_hold() or not self.have_time():
                break
            given = self.timeout_or_zero()
            if given < cleanup.MIN_STOP_S:
                break
            answer = self.world.stop_orphan(path, sorted(cwds), SHARED_DAEMONS, given)
            text = stage_result.mask(" ".join(str(answer["error"]).split()))[:MAX_REASON]
            self.log("orphan-stop", path, f"{answer['result']}{': ' + text if text else ''}")
            if answer["result"] in ("clear", "stopped"):
                seen.pop(path, None)
            elif not seen[path]["alerted"]:
                seen[path]["alerted"] = True
                failed.append((path, answer["result"], text))
        save_seen(seen)
        if failed:
            self.alert(failed)

    def log(self, outcome: str, path: str, reason: str) -> None:
        text = stage_result.mask(" ".join(reason.split()))[:MAX_REASON]
        print(f"stage-chain: {outcome} {path}: {text}", file=sys.stderr)
        store.append_events_quietly([{"ts": self.now, "event": outcome, "path": path, "reason": text}])

    def alert(self, failed: list[tuple[str, str, str]]) -> None:
        named = "; ".join(f"{path} ({result}{': ' + text if text else ''})" for path, result, text in failed[:MAX_NAMED])
        more = f" (+{len(failed) - MAX_NAMED} more)" if len(failed) > MAX_NAMED else ""
        try:
            alerts.enqueue({"kind": "info", "plan": alerts.GLOBAL_PLAN, "stage": "orphans", "slot": "orphan",
                            "immediate": True, "command": "make chain-ls",
                            "text": f"leftover processes in a removed worktree could not be stopped: {named}{more}"},
                           None, self.now)
        except Exception as exc:  # noqa: BLE001 - a message that cannot be queued never stops the tick
            print(f"stage-chain: orphan alert not queued ({type(exc).__name__})", file=sys.stderr)


def run_orphans(world: cleanup.CleanupWorld, now: int, deadline: float, budget: float) -> None:
    """One pass over the leftovers of removed worktrees (see the module text). Same time rules as `run_cleanup`; does
    nothing while the kill switch is set, in observe mode, or under the test seams with no stub named."""
    if not world.active() or store.launch_hold():
        return
    try:
        OrphanPass(world, now, deadline, budget).run()
    except cleanup.OutOfTime:
        return  # held: nothing was counted
