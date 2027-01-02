#!/usr/bin/env python3
"""Disk side of the stage chain: state and config files, the state lock, events.jsonl, OFF, mode (stdlib only).

Layout (test seams honored only with STAGE_CHAIN_TEST=1 and a scratch state dir:STAGE_CHAIN_STATE_DIR, STAGE_CHAIN_CONFIG_DIR):

    ~/.local/state/stage-chain/   results/ (stage_result.py)  chains/<chain-id>.json  events.jsonl[.1-.5]
                                  heartbeat  lock  OFF  alert-proof  outbox/
    ~/.config/stage-chain/        config.json  mode  webhook

Every state change except creating OFF holds the flock on `lock` (10 s bounded wait). Files are written to a temp
name then os.replace()d, mode 0600; directories are 0700.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

import stage_chain
import stage_chain_queue_doc
import stage_result

LOCK_WAIT = 10.0
EVENTS_MAX_BYTES = 5 * 1024 * 1024
EVENTS_KEEP = 5
ALERT_PROOF_MAX_AGE = 30 * 86400
CHAIN_FILE = re.compile(r"^(c-\d+-[0-9a-f]{8})\.json$")
CONFIG_KEYS = {"max_active": (1, stage_chain.MAX_ACTIVE_CEILING), "retention_results_days": (1, 3650),
               "retention_chains_days": (1, 3650)}


class LockBusy(Exception):
    """The state lock was not free within the bounded wait."""


class StoreError(Exception):
    """State that cannot be read or written; callers fail closed."""


def state_dir() -> Path:
    return stage_result.state_dir()


def config_dir() -> Path:
    value = stage_result.seam_env("STAGE_CHAIN_CONFIG_DIR")
    return Path(value) if value else Path.home() / ".config" / "stage-chain"


def now() -> int:
    return stage_result.now()


def lock_wait() -> float:
    value = stage_result.seam_env("STAGE_CHAIN_TIMEOUT_TENTHS")
    return int(value) / 10 if value and value.isdigit() and int(value) > 0 else LOCK_WAIT


def ensure_state() -> None:
    root = state_dir()
    root.parent.mkdir(parents=True, exist_ok=True)
    for level in (root, root / "chains"):
        stage_result.private_dir(level)


@contextlib.contextmanager
def locked(wait: float | None = None, name: str = "lock"):
    """The state lock (`name` "lock"; user commands take only this one). Raises LockBusy after the bounded wait (`wait`
    seconds, default 10); the lock dies with the process. A tick also holds "tick-lock" for its whole run, so two ticks
    never overlap while the state lock itself is free during a slow PR read."""
    ensure_state()
    fd = os.open(state_dir() / name, os.O_CREAT | os.O_RDWR, 0o600)
    limit = lock_wait() if wait is None else wait
    deadline = time.monotonic() + limit
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(f"{'state lock' if name == 'lock' else name} still held after {limit:g}s") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


# ----------------------------------------------------------------------------- atomic files

def write_atomic(path: Path, text: str) -> None:
    temp = path.with_name(f".tmp-{uuid.uuid4().hex}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)  # make the rename itself durable
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        temp.unlink(missing_ok=True)
        raise


# ----------------------------------------------------------------------------- chains

def new_chain_id(stamp: int) -> str:
    return f"c-{stamp}-{uuid.uuid4().hex[:8]}"


def chain_path(chain_id: str) -> Path:
    if not re.match(r"^c-\d+-[0-9a-f]{8}$", chain_id):
        raise StoreError(f"bad chain id {chain_id!r}")
    return state_dir() / "chains" / f"{chain_id}.json"


def save_chain(chain: dict) -> None:
    problems = stage_chain.chain_problems(chain)
    if problems:
        raise StoreError("refusing to save an unusable chain: " + "; ".join(problems))
    ensure_state()
    write_atomic(chain_path(chain["chain_id"]), stage_chain.dumps(chain))


def load_chains() -> tuple[list[dict], list[tuple[str, str]]]:
    """(chains, unreadable) from every file in chains/. An unreadable directory raises StoreError."""
    folder = state_dir() / "chains"
    try:
        names = sorted(entry.name for entry in folder.iterdir())
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        raise StoreError(f"cannot read {folder}: {exc}") from exc
    chains: list[dict] = []
    bad: list[tuple[str, str]] = []
    for name in names:
        if name.startswith(".tmp-"):
            continue
        match = CHAIN_FILE.match(name)
        if not match:
            bad.append((name, "unexpected file name"))
            continue
        try:
            data = json.loads((folder / name).read_text())
        except (OSError, ValueError) as exc:
            bad.append((name, f"unreadable: {type(exc).__name__}"))
            continue
        problems = stage_chain.chain_problems(data)
        if problems or data.get("chain_id") != match.group(1):
            bad.append((name, "; ".join(problems) or "chain id does not match the file name"))
        else:
            chains.append(data)
    return chains, bad


def load_chain(chain_id: str) -> dict:
    """One chain as it is on disk now; StoreError when it is missing or unusable."""
    path = chain_path(chain_id)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise StoreError(f"cannot read chain {chain_id}: {type(exc).__name__}") from exc
    problems = stage_chain.chain_problems(data)
    if problems or data.get("chain_id") != chain_id:
        raise StoreError(f"chain {chain_id} is unusable: " + "; ".join(problems or ["chain id does not match"]))
    return data


def is_active(chain: dict) -> bool:
    return chain["state"] in stage_chain.ACTIVE


def global_counts(chains: list[dict], chain_id: str, stamp: int) -> tuple[int, int]:
    """(launches by every chain in the last 24 h, chained sessions of the other chains), from saved state, so
    neither limit resets when the watcher restarts."""
    launches = sum(1 for c in chains for at in c["launches"] if stage_chain.is_int(at) and at >= stamp - 86400)
    others = sum(1 for c in chains if c["chain_id"] != chain_id and c["state"] in stage_chain.WATCHING)
    return launches, others


def chain_owns_session(session_id: str) -> bool:
    """True when `session_id` belongs to any chain (any state): an exact saved session id, or an id that starts
    with a saved 8-character launch id. An unreadable chain file that mentions the id counts too."""
    if not session_id:
        return False
    chains, bad = load_chains()
    for chain in chains:
        for entry in chain["sessions"]:
            full, short = entry.get("session_id"), entry.get("short_id")
            if full == session_id or (isinstance(short, str) and len(short) >= 8 and session_id.startswith(short)):
                return True
        intent = chain.get("intent")  # any state, cancelled chains too: a session they started stays theirs
        if isinstance(intent, dict):
            short = intent.get("short_id")
            if session_id in json.dumps(intent) or (isinstance(short, str) and len(short) >= 8
                                                    and session_id.startswith(short)):
                return True
    folder = state_dir() / "chains"
    for name, _why in bad:
        try:
            if session_id in (folder / name).read_text(errors="replace"):
                return True
        except OSError:
            return True  # cannot prove it is not ours
    return False


def launch_in_flight(now: int, grace: int) -> bool:
    """True while a launch was decided but its printed id is not saved yet (no way to tell yet which session it
    is). It stays true for as long as a live chain holds such an intent (the user ends it by cancelling the chain) and,
    for a cancelled or finished chain, for `grace` seconds after the decision. An unreadable chain file may hide such
    a launch: it counts."""
    chains, bad = load_chains()
    if bad:
        return True
    for chain in chains:
        intent = chain.get("intent")
        if not isinstance(intent, dict) or intent.get("kind") != "launch" or intent.get("phase") not in ("launching",
                                                                                                          "launched"):
            continue
        short = intent.get("short_id")
        if isinstance(short, str) and len(short) >= 8:
            continue
        if chain.get("state") not in ("finished", "cancelled"):
            return True  # a live chain's unnamed session stays unrecognisable until the user cancels the chain
        decided = intent.get("decided_at")
        if not isinstance(decided, int) or isinstance(decided, bool) or now - decided < grace:
            return True
    return False


# ----------------------------------------------------------------------------- events

def append_events_quietly(events: list[dict], rotate: bool = True) -> None:
    """append_events that never raises: for the error path, where a logging failure must not hide the real one."""
    try:
        append_events(events, rotate=rotate)
    except (OSError, StoreError) as exc:
        print(f"stage-chain: could not write the event log: {type(exc).__name__}", file=sys.stderr)


def append_events(events: list[dict], rotate: bool = True) -> None:
    """One JSON line per event. Rotation (5 MB, five kept) needs the state lock, so `rotate=False` without it."""
    if not events:
        return
    ensure_state()
    path = state_dir() / "events.jsonl"
    text = "".join(stage_result.mask(json.dumps(event, sort_keys=True)) + "\n" for event in events)
    if rotate:
        with contextlib.suppress(OSError):
            if path.stat().st_size >= EVENTS_MAX_BYTES:
                for index in range(EVENTS_KEEP, 0, -1):
                    older = path.with_name(f"events.jsonl.{index}")
                    source = path if index == 1 else path.with_name(f"events.jsonl.{index - 1}")
                    if source.exists():
                        os.replace(source, older)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


# ----------------------------------------------------------------------------- memory records

MEMORY_FILE = "memory.jsonl"
MEMORY_MAX_BYTES = 1024 * 1024
MEMORY_KEEP = 2
MEMORY_TAIL_BYTES = 4096


def memory_path() -> Path:
    return state_dir() / MEMORY_FILE


def append_memory(record: dict) -> None:
    """One JSON line, appended atomically (O_APPEND). At 1 MB the file rotates and two old files are kept. Callers hold
    the tick lock, so two writers never rotate at once."""
    ensure_state()
    path = memory_path()
    with contextlib.suppress(OSError):
        if path.stat().st_size >= MEMORY_MAX_BYTES:
            for index in range(MEMORY_KEEP, 0, -1):
                source = path if index == 1 else path.with_name(f"{MEMORY_FILE}.{index - 1}")
                if source.exists():
                    os.replace(source, path.with_name(f"{MEMORY_FILE}.{index}"))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)


def _memory_lines(path: Path) -> list[dict]:
    records: list[dict] = []
    try:
        text = path.read_text()
    except OSError:
        return records
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            data = json.loads(line)
            if isinstance(data, dict):
                records.append(data)
    return records


def read_last_memory() -> dict | None:
    """The newest record, read from the file tail (no whole-file read); None when there is none."""
    path = memory_path()
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - MEMORY_TAIL_BYTES))
            tail = handle.read().decode(errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        with contextlib.suppress(ValueError):
            data = json.loads(line)
            if isinstance(data, dict) and stage_chain.is_int(data.get("ts")):
                return data
    return None


def read_memory_records(since: int) -> list[dict]:
    """Every record with `ts >= since`, oldest file first (the rotated files included)."""
    path = memory_path()
    records: list[dict] = []
    for candidate in [path.with_name(f"{MEMORY_FILE}.{i}") for i in range(MEMORY_KEEP, 0, -1)] + [path]:
        records.extend(_memory_lines(candidate))
    return [r for r in records if stage_chain.is_int(r.get("ts")) and r["ts"] >= since]


# ----------------------------------------------------------------------------- OFF, mode, config, proofs

def read_off() -> bool | None:
    """True when OFF exists, False when it provably does not, None when that cannot be checked."""
    try:
        os.lstat(state_dir() / "OFF")
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def launch_hold() -> str | None:
    """None when chaining is on and live, else why not (the kill switch is set or cannot be checked, or the mode is not
    live). Read right before anything the watcher does to the world: a launch, a stop, a removal."""
    if read_off() is not False:
        return "the kill switch is set (or cannot be checked)"
    if read_mode() != "live":
        return "the mode is not live"
    return None


def create_off(by: str) -> None:
    """Create OFF without the state lock, so it works while another process holds it."""
    root = state_dir()
    root.parent.mkdir(parents=True, exist_ok=True)
    stage_result.private_dir(root)
    fd = os.open(root / "OFF", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps({"at": now(), "by": by}) + "\n").encode())
    finally:
        os.close(fd)


def clear_off() -> None:
    (state_dir() / "OFF").unlink(missing_ok=True)


def read_mode() -> str:
    """`live` only when the file says exactly so; missing, unreadable or corrupt is `observe`."""
    try:
        text = (config_dir() / "mode").read_text().strip()
    except (OSError, ValueError):
        return "observe"
    return "live" if text == "live" else "observe"


def write_mode(mode: str) -> None:
    if mode not in ("observe", "live"):
        raise StoreError(f"bad mode {mode!r}")
    folder = config_dir()
    folder.parent.mkdir(parents=True, exist_ok=True)
    stage_result.private_dir(folder)
    write_atomic(folder / "mode", mode + "\n")


def load_config() -> dict:
    """Thresholds from config.json with `valid`: False when the file exists but is unreadable or has a bad value
    (then nothing launches). A missing file is the defaults."""
    config: dict = {"valid": True}
    path = config_dir() / "config.json"
    try:
        text = path.read_text()
    except FileNotFoundError:
        return config
    except OSError as exc:
        return {"valid": False, "problem": f"{path} is unreadable ({exc.strerror or type(exc).__name__})"}
    try:
        data = json.loads(text)
    except ValueError as exc:
        return {"valid": False, "problem": f"{path} is not valid JSON ({exc})"}
    if not isinstance(data, dict):
        return {"valid": False, "problem": f"{path} must hold a JSON object"}
    for key, (low, high) in CONFIG_KEYS.items():
        if key in data:
            value = data[key]
            if not stage_chain.is_int(value) or not low <= value <= high:
                return {"valid": False, "problem": f"{key} must be {low}..{high}, got {repr(value)[:40]}"}
            config[key] = value
    # rehearsal key: shortens the parking wait. Lenient on purpose: anything but a whole number of seconds inside the
    # bounds is ignored, so a bad value is the 48 hour default (never "park at once", never "never park")
    value = data.get("park_after_seconds")
    if stage_chain.is_int(value) and stage_chain.PARK_AFTER_MIN <= value <= stage_chain.PARK_AFTER:
        config["park_after_seconds"] = value
    # windows: lenient like the key above (not in CONFIG_KEYS): only the integer 1 turns windows on; any other value
    # leaves them off and never makes the config invalid. A present value that is neither 0 nor 1 sets `windows_bad`
    # so the pass can log one `window-config` event. Readers use `config.get("windows") == 1`.
    if "windows" in data:
        value = data["windows"]
        config["windows"] = 1 if stage_chain.is_int(value) and value == 1 else 0
        if not (stage_chain.is_int(value) and value in (0, 1)):
            config["windows_bad"] = True
    return config


def alerts_proven(stamp: int) -> bool:
    """A test alert was delivered within 30 days: `alert-proof` holds its epoch. A future epoch is unproven."""
    try:
        value = int((state_dir() / "alert-proof").read_text().strip())
    except (OSError, ValueError):
        return False
    return 0 <= stamp - value <= ALERT_PROOF_MAX_AGE


def write_alert_proof(stamp: int) -> None:
    """Called only after the webhook call reported success (`stage-chain.sh test-alert`)."""
    ensure_state()
    write_atomic(state_dir() / "alert-proof", f"{stamp}\n")


LOG_REPEAT = 3600  # the same error text is logged again at most this often
LOG_KEYS_MAX = 100


def should_log(key: str, text: str, stamp: int) -> bool:
    """True when `text` is worth logging for `key`: it changed since the last time, or an hour passed. A failing
    chain, capacity read or alert therefore logs once, then hourly, not every minute. The memory is a small JSON file
    next to the events; when it cannot be read or written the answer is yes (logging too much beats staying silent)."""
    path = state_dir() / "log-throttle.json"
    try:
        known = json.loads(path.read_text())
        if not isinstance(known, dict):
            known = {}
    except (OSError, ValueError):
        known = {}
    known = {k: v for k, v in known.items() if isinstance(v, dict)}
    entry = known.get(key)
    if isinstance(entry, dict) and entry.get("text") == text[:300] and stage_chain.is_int(entry.get("at")) \
            and 0 <= stamp - entry["at"] < LOG_REPEAT:
        return False
    known[key] = {"text": text[:300], "at": stamp}
    if len(known) > LOG_KEYS_MAX:
        for old in sorted(known, key=lambda k: known[k].get("at", 0))[:len(known) - LOG_KEYS_MAX]:
            del known[old]
    try:
        ensure_state()
        write_atomic(path, json.dumps(known, sort_keys=True) + "\n")
    except OSError:
        pass
    return True


RETENTION_EVERY = 3600
RETENTION_DEFAULTS = {"retention_results_days": 30, "retention_chains_days": 90}


def referenced_records(chains: list[dict]) -> set[str]:
    """Record ids that a chain which is not over (active, waiting, parked...) still points at: its used records and
    the record it waits on. Kept whatever their age."""
    keep: set[str] = set()
    for chain in chains:
        if chain.get("state") in stage_chain.TERMINAL:
            continue
        keep.update(key for key in chain.get("used", {}) if isinstance(key, str))
        if isinstance(chain.get("wait_record_id"), str):
            keep.add(chain["wait_record_id"])
    return keep


def prune_retention(chains: list[dict], config: dict, stamp: int, force: bool = False) -> dict:
    """The tick's housekeeping, at most hourly: result records older than `retention_results_days` (30) are deleted
    and finished or cancelled chains not touched for `retention_chains_days` (90) are moved to `archive/` (outside
    `chains/`, so the loader never sees them). A record an active or parked chain references is never deleted. Returns
    the counts."""
    done = {"results_deleted": 0, "chains_archived": 0}
    marker = state_dir() / "retention-ran"
    try:
        last = int(marker.read_text().strip())
    except (OSError, ValueError):
        last = None
    if not force and last is not None and -RETENTION_EVERY < stamp - last < RETENTION_EVERY:
        return done
    results_days = config.get("retention_results_days", RETENTION_DEFAULTS["retention_results_days"])
    chains_days = config.get("retention_chains_days", RETENTION_DEFAULTS["retention_chains_days"])
    keep = referenced_records(chains)
    root = state_dir() / "results"
    try:
        plans = [plan for repo in root.iterdir() if repo.is_dir() for plan in repo.iterdir() if plan.is_dir()]
    except OSError:
        plans = []
    for plan in plans:
        try:
            names = [entry.name for entry in plan.iterdir()]
        except OSError:
            continue
        for name in names:
            match = stage_result.FILE_RE.match(name)
            if not match or match.group(3) in keep or stamp - int(match.group(1)) <= results_days * 86400:
                continue
            with contextlib.suppress(OSError):
                (plan / name).unlink()
                done["results_deleted"] += 1
    for chain in chains:
        if chain.get("state") in stage_chain.TERMINAL and stage_chain.is_int(chain.get("updated_at")) \
                and stamp - chain["updated_at"] > chains_days * 86400:
            target = state_dir() / "archive"
            with contextlib.suppress(OSError):
                stage_result.private_dir(target)
                os.replace(chain_path(chain["chain_id"]), target / f"{chain['chain_id']}.json")
                done["chains_archived"] += 1
    with contextlib.suppress(OSError):
        write_atomic(marker, f"{stamp}\n")
    return done


USAGE_EPISODE_FILE = "usage-episode.json"
EPISODE_KEYS = ("schema", "started_at", "reset_at", "hold_until", "rate_type", "models", "unknown_reset", "chains")


EPISODE_OPTIONAL = {"probes": 0, "last_probe_at": None, "messaged": False, "further_sent": False,
                    "first_stop_at": None}  # a record without them reads these (no `first_stop_at` reads as `started_at`)


def episode_ok(rec: object) -> bool:
    """Is a saved usage episode well formed? Anything else is read as a damaged record (the hold then covers everything)."""
    return isinstance(rec, dict) and rec.get("schema") == 1 and set(EPISODE_KEYS) <= set(rec) <= {*EPISODE_KEYS, *EPISODE_OPTIONAL} \
        and all(stage_chain.is_int(rec[k]) for k in ("started_at", "hold_until")) \
        and (stage_chain.is_int(rec.get("probes", 0)) and rec.get("probes", 0) >= 0) \
        and (rec.get("last_probe_at") is None or stage_chain.is_int(rec["last_probe_at"])) \
        and (rec.get("first_stop_at") is None or stage_chain.is_int(rec["first_stop_at"])) \
        and all(isinstance(rec.get(k, False), bool) for k in ("messaged", "further_sent")) \
        and (rec["reset_at"] is None or stage_chain.is_int(rec["reset_at"])) \
        and (rec["rate_type"] is None or isinstance(rec["rate_type"], str)) \
        and (rec["models"] is None or (isinstance(rec["models"], list) and all(isinstance(m, str) for m in rec["models"]))) \
        and isinstance(rec["unknown_reset"], bool) \
        and isinstance(rec["chains"], list) and all(isinstance(c, str) for c in rec["chains"])


def read_episode() -> tuple[dict | None, bool]:
    """(record, damaged): the persisted usage-limit episode. No file is `(None, False)`: no hold. A file that cannot be
    read or parsed, or whose shape is wrong, is `(None, True)`: the hold fails closed and covers every stage."""
    path = state_dir() / USAGE_EPISODE_FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None, False
    except (OSError, UnicodeDecodeError):
        return None, True
    try:
        rec = json.loads(text)
    except ValueError:
        return None, True
    if not episode_ok(rec):
        return None, True
    for key, default in EPISODE_OPTIONAL.items():
        rec.setdefault(key, default)
    return rec, False


def write_episode(rec: dict) -> None:
    ensure_state()
    write_atomic(state_dir() / USAGE_EPISODE_FILE, json.dumps(rec, sort_keys=True) + "\n")


def clear_episode() -> None:
    (state_dir() / USAGE_EPISODE_FILE).unlink(missing_ok=True)


QUEUE_FILE = "queue.json"


def queue_path() -> Path:
    return state_dir() / QUEUE_FILE


def read_queue() -> tuple[dict | None, bool]:
    """(document, damaged) of the start queue. No file is the empty queue, `(empty, False)`. Bad JSON, a failed validation
    or any read error other than file-not-found (permission, encoding) is `(None, True)`: a damaged queue is never taken
    for an empty one, so nothing starts from it until `chain-queue-repair`."""
    try:
        text = queue_path().read_text()
    except FileNotFoundError:
        return stage_chain_queue_doc.empty_doc(), False
    except (OSError, UnicodeDecodeError):
        return None, True
    try:
        doc = json.loads(text)
    except ValueError:
        return None, True
    if stage_chain_queue_doc.queue_problems(doc):
        return None, True
    return doc, False


def write_queue(doc: dict) -> None:
    """Validate, then write `queue.json` atomically (0600). Every writer holds `store.locked()` (the state lock): a
    read-change-write outside it can lose another writer's entry."""
    problems = stage_chain_queue_doc.queue_problems(doc)
    if problems:
        raise StoreError("refusing to save an unusable queue: " + "; ".join(problems[:5]))
    ensure_state()
    write_atomic(queue_path(), json.dumps(doc, indent=2, sort_keys=True) + "\n")


def read_heartbeat(name: str = "heartbeat") -> int | None:
    try:
        return int((state_dir() / name).read_text().strip())
    except (OSError, ValueError):
        return None


def write_heartbeat(stamp: int, name: str = "heartbeat") -> None:
    """The end of a completed tick (or, as `masters-heartbeat`, of a completed masters pass). A pass that dies leaves
    the old value, which the watchdog notices."""
    ensure_state()
    write_atomic(state_dir() / name, f"{stamp}\n")
