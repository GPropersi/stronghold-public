#!/usr/bin/env python3
"""Alerts for the stage chain: the outbox, batching, reminders and the sender (stdlib only).

The state machine emits `alert` actions; the tick turns them into outbox items and sends ONE Discord message per round
that covers every chain. Nothing here decides anything about launching.

Outbox (`<state dir>/outbox/`, dir 0700, files 0600, written by temp file + os.replace):

    <chain-id>.<kind>.json   one item per chain and kind (kind: needs-you | ready | info); `global.needs-you.json`
                             for a notice that belongs to no chain (an unreadable chain file)
    meta.json                {"schema":1, "last_sent_at": epoch|null, "attempt": null|{"at": epoch},
                              "failures": {"count": n, "next_try": epoch, "last_error": text}}

An item: {"schema":1, "key", "kind", "chain_id", "plan", "stage", "text", "command", "episode", "since", "queued_at",
"urgent", "delivered_at", "reminders_sent", "schedule"}, and when they apply "link" (the PR), "chat" (the claude.ai
address of the session), "shots" and "practice" (a shadow chain). `episode` names one stay in a state ("needs-user@<epoch>");
a new episode is a new notice, the same episode only updates text. `since` is when the wait began (reminders count
from it). `reminders_sent` is how many reminders of its schedule are used up; it only grows, so a restart neither
repeats nor skips one, and it is raised only after the message went out.

Rules (all times in seconds, from the Design section of the plan):
  * the first item waits 2 minutes for others to join it; at least 15 minutes between messages;
  * a reminder is sent when due; one that is not yet due joins a message going out anyway only when it is due within
    min(30 minutes, 20% of its own delay);
  * information items ride along, or go alone after 1 hour; urgent items (circuit breaker, stopped watcher) skip both waits;
  * a send that FAILED is retried every tick for 2 failures, then with a growing pause (max 15 minutes), so a
    rate-limited or down webhook is not hammered; nothing is marked sent;
  * a crash between the send and the save leaves `attempt` in meta: the message may or may not have gone out, so the
    items stay unsent, the 15-minute gap counts from the attempt, and they go again after it (a repeat, never a loss,
    and never more than one per 15 minutes);
  * a long list is cut from the end (items cut stay unsent for the next message) with "+N more: make chain-ls".
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

import stage_chain
import stage_chain_master as masters
import stage_chain_store as store
import stage_result

SCHEMA = 1
KINDS = ("needs-you", "ready", "info")
SECTIONS = (("needs-you", "NEEDS YOU"), ("ready", "READY TO MERGE"), ("info", "FOR INFORMATION"))
BODY_LIMIT = 1880  # post_webhook adds a short prefix; Discord allows 2000
LINE_LIMIT = 720  # a whole UI reason fits; several long notices are split over messages by BODY_LIMIT
MIN_TEXT_ROOM = 60  # the screenshots folder is named only when this much of the notice text still fits beside it
MORE_RESERVE = 40
FIRST_WAIT = 120
MIN_GAP = 900
INFO_WAIT = 3600
JOIN_MAX = 1800
JOIN_FRACTION = 0.2
WEEK = 604800
QUESTION_DELAYS = (600, 3600, 14400, 43200, 86400)
SLOW_DELAYS = (14400, 86400)  # then weekly
PARKED_REMINDERS = 4  # a parked chain is reminded weekly, four times; the notice stays listed after that
SEND_TIMEOUT = 25
ALERT_SCRIPT = stage_result.SCRIPTS_DIR / "stage-chain-alert.sh"
ALLOWED_CHARS = re.compile(r"[^A-Za-z0-9 .,:;_/=()\[\]+~-]")
SLOT_MAX = 40  # a global notice's slot is cut to this: a whole `queue-q-<epoch>-<8 hex>` id fits
SLOT_RE = re.compile(r"[a-z]+|queue-q-\d+-[0-9a-f]{8}")
QUEUE_DAMAGED_PREFIX = "queue-damaged@"  # the episode of the one notice of a damaged start queue
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
URL_RE = re.compile(r"\S*://\S*")
PR_LINK_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/[0-9]+$")
RUN_LINK_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/actions/runs/[0-9]+$")
CHAT_URL = "https://claude.ai/code/"
CHAT_LINK_RE = re.compile(r"^https://claude\.ai/code/session_[A-Za-z0-9]{10,64}$")
TIME_RE = re.compile(r"\d{4}-\d\d-\d\dT[\d:]+Z?|\bdur=\S+")
URGENT_GAP = 300  # even an urgent notice waits this long after a send attempt (a save that keeps failing must not flood)
FALLBACK_COMMAND = "make chain-ls"
# States that need the user, and what the notice says when no more specific text was given.
NOTIFY_STATES = {
    "needs-user": "needs a decision",
    "blocked": "is blocked",
    "waiting-ui-push": "is ready for your /git-push (UI change or unsure)",
    "waiting-user": "has a session waiting for your answer",
    "parked": "was parked after a long wait with no answer; resuming it asks the question again",
}
GLOBAL_PLAN, GLOBAL_STAGE = "all-chains", "watcher"
ALERT_CRASH_STEPS = ("alert-attempt-saved", "alert-sent")


def crash_point(step: str) -> None:
    if stage_result.seam_env("STAGE_CHAIN_CRASH_AFTER") == step:
        os._exit(99)


# ----------------------------------------------------------------------------- text

def clean(text: object, limit: int) -> str:
    """Public text: masked, URLs and every character `post_webhook` would remove gone (so no `@`), one line, short."""
    value = stage_result.mask(str(text))
    value = URL_RE.sub("link", value)
    value = ALLOWED_CHARS.sub(" ", value)
    return re.sub(r" +", " ", value).strip()[:limit].rstrip()


def safe_link(link: object) -> str | None:
    """A pull request or GitHub Actions run link that survives `post_webhook`'s character filter whole, else None (a link
    is never taken from free text: `clean` turns every URL into the word `link`)."""
    if isinstance(link, str) and len(link) <= 200 and (PR_LINK_RE.match(link) or RUN_LINK_RE.match(link)) \
            and ALLOWED_CHARS.sub("", link) == link:
        return link
    return None


def sessions_dir() -> Path | None:
    """Claude Code's registry of running sessions; under the test seams only the folder a test names."""
    if stage_result.test_mode():
        value = stage_result.seam_env("STAGE_CHAIN_SESSIONS_DIR")
        return Path(value) if value else None
    return Path.home() / ".claude" / "sessions"


def last_session(chain: dict, stamp: int) -> str | None:
    """The session that worked on the chain most recently: one the chain launched, or the one that wrote the plan's
    newest result record (in practice mode, and after a push by hand, that is the user's own session)."""
    seen = [(s["at"], s["session_id"]) for s in chain.get("sessions") or [] if s.get("session_id") and store_int(s.get("at"))]
    seen += [(record["written_at"], record["session_id"])
             for _path, record in stage_result.iter_records(chain["repo"], chain["plan"], stamp) if record["session_id"]]
    return max(seen, key=lambda item: item[0])[1] if seen else None


def chat_link(chain: dict, stamp: int) -> str | None:
    """The claude.ai address of the chain's most recent session, else None. The registry is Claude Code's own and
    undocumented: a missing, changed or unreadable one only means a notice without the link. A session that is not
    remote controlled, has ended or was cleared has no entry."""
    folder, session = sessions_dir(), last_session(chain, stamp)
    if folder is None or session is None:
        return None
    try:
        paths = sorted(folder.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("sessionId") == session:
            link = f"{CHAT_URL}{entry.get('bridgeSessionId')}"
            if CHAT_LINK_RE.match(link):
                return link
    return None


def safe_command(command: object) -> str:
    """The command to run, or the fallback when it would not survive `post_webhook`'s character filter unchanged."""
    if isinstance(command, str) and command and len(command) <= 200 and ALLOWED_CHARS.sub("", command) == command \
            and "@" not in command and "\n" not in command:
        return command
    return FALLBACK_COMMAND


def shots_folder(plan: str) -> str | None:
    """The screenshots folder of `<repo>/<plan-name>`, from wherever the plan lives now (open/ or completed/), written
    with `~` for the home folder; None when the plan is not found or the path would not survive `post_webhook`'s
    character filter whole. No new record field is needed: the chain already knows the plan."""
    try:
        bucket, name = stage_result.split_plan_arg(plan)
        found = stage_result.find_plan(bucket, name)
    except (stage_result.Usage, stage_result.Ambiguous, OSError):
        return None
    if found is None:
        return None
    text = f"{found.parent / 'screenshots'}/"
    home = str(Path.home())
    if text.startswith(home + "/"):
        text = "~" + text[len(home):]
    if len(text) > 160 or ALLOWED_CHARS.sub("", text) != text or "@" in text:
        return None
    return text


def format_age(seconds: int) -> str:
    seconds = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


# ----------------------------------------------------------------------------- schedules

def reminder_delay(schedule: str, index: int) -> int | None:
    """Seconds after the start of the wait at which reminder `index` is due; None when the schedule has no more."""
    if index < 0:
        return None
    if schedule == "question":
        return QUESTION_DELAYS[index] if index < len(QUESTION_DELAYS) else None
    if schedule == "slow":
        return SLOW_DELAYS[index] if index < len(SLOW_DELAYS) else WEEK * (index - 1)
    if schedule == "parked":
        return WEEK * (index + 1) if index < PARKED_REMINDERS else None
    return None


def reminders_due(schedule: str, elapsed: int) -> int:
    """How many reminders of the schedule are due after `elapsed` seconds (a gap of days counts every one)."""
    elapsed = max(0, elapsed)
    if schedule == "question":
        return sum(1 for delay in QUESTION_DELAYS if elapsed >= delay)
    if schedule == "slow":
        if elapsed >= WEEK:
            return 2 + elapsed // WEEK  # the 4h and 24h ones, then one at 1 week, 2 weeks, ...
        return sum(1 for delay in SLOW_DELAYS if elapsed >= delay)
    if schedule == "parked":
        return min(PARKED_REMINDERS, elapsed // WEEK)
    return 0


# ----------------------------------------------------------------------------- sender

class Sender:
    """Sends one message. `send` returns (delivered, short masked error text); it never raises."""

    def send(self, text: str) -> tuple[bool, str]:
        raise NotImplementedError


class RealSender(Sender):
    """Runs stage-chain-alert.sh with the message on stdin and a clean environment (no argv, no secrets). Under the
    test seams it runs only the stub named by STAGE_CHAIN_ALERT, and nothing when there is none."""

    def send(self, text: str) -> tuple[bool, str]:
        script = str(ALERT_SCRIPT)
        if stage_result.test_mode():
            script = stage_result.seam_env("STAGE_CHAIN_ALERT") or ""
            if not script:
                return False, "alert sending is off under the test seams (no STAGE_CHAIN_ALERT stub)"
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", ""),
               "STAGE_CHAIN_WEBHOOK_FILE": str(store.config_dir() / "webhook")}
        try:
            proc = subprocess.run([script], input=text, capture_output=True, text=True, timeout=SEND_TIMEOUT, env=env,
                                  check=False)
        except subprocess.TimeoutExpired:
            return False, f"the alert script did not finish in {SEND_TIMEOUT}s"
        except OSError as exc:
            return False, f"cannot run the alert script: {type(exc).__name__}"
        if proc.returncode == 0:
            return True, ""
        lines = [line for line in proc.stderr.splitlines() if line.strip()]
        last = TIME_RE.sub("", lines[-1]) if lines else ""  # no timestamp or duration: the same failure reads the same
        detail = clean(last, 160) if last.strip() else "no output"
        return False, f"alert script exit {proc.returncode}: {detail}"


class FakeSender(Sender):
    """Test double: records every message; `results` is a queue of (ok, error) answers (default delivered)."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.results: list[tuple[bool, str]] = []
        self.attempts = 0
        self.before_send = None

    def send(self, text: str) -> tuple[bool, str]:
        self.attempts += 1
        if self.before_send is not None:
            self.before_send(text)
        ok, error = self.results.pop(0) if self.results else (True, "")
        if ok:
            self.sent.append(text)
        return ok, error


# ----------------------------------------------------------------------------- disk

def outbox_dir() -> Path:
    return store.state_dir() / "outbox"


def ensure_outbox() -> Path:
    store.ensure_state()
    folder = outbox_dir()
    stage_result.private_dir(folder)
    return folder


def episode_of(chain: dict) -> str:
    return f"{chain['state']}@{chain['state_since']}"


USAGE_EXHAUSTED_PREFIX = "usage-exhausted@"
USAGE_EXHAUSTED_SLOT = "usageexhausted"
USAGE_EXHAUSTED_KEY = f"global.{USAGE_EXHAUSTED_SLOT}.needs-you"


def exhausted_episode(chain: dict) -> str | None:
    """The episode id of the exhausted usage-limit probe run that sent this chain to the user, while it is still there."""
    cause = chain.get("usage_cause")
    value = cause.get("exhausted") if isinstance(cause, dict) else None
    return value if chain.get("state") == "needs-user" and isinstance(value, str) else None


def item_problems(item: object, name: str) -> list[str]:
    if not isinstance(item, dict):
        return ["not an object"]
    problems = []
    for key, kind in (("key", str), ("kind", str), ("plan", str), ("stage", str), ("text", str), ("command", str),
                      ("episode", str), ("schedule", str), ("urgent", bool)):
        if not isinstance(item.get(key), kind):
            problems.append(f"{key} missing or of the wrong type")
    for key in ("since", "queued_at", "reminders_sent"):
        if not store_int(item.get(key)):
            problems.append(f"{key} missing or not an integer")
    if item.get("delivered_at") is not None and not store_int(item.get("delivered_at")):
        problems.append("delivered_at is not an integer")
    if item.get("schema") != SCHEMA:
        problems.append("unknown schema")
    if item.get("kind") not in KINDS:
        problems.append("unknown kind")
    if item.get("schedule") not in ("question", "slow", "parked", "none"):
        problems.append("unknown schedule")
    if item.get("chain_id") is not None and not isinstance(item.get("chain_id"), str):
        problems.append("chain_id is not text")
    if item.get("link") is not None and safe_link(item.get("link")) is None:
        problems.append("link is not a pull request or run link")
    if item.get("shots") is not None and item.get("shots") is not True:
        problems.append("shots is not true")
    if item.get("immediate") is not None and item.get("immediate") is not True:
        problems.append("immediate is not true")
    if item.get("practice") is not None and item.get("practice") is not True:
        problems.append("practice is not true")
    if item.get("chat") is not None and not (isinstance(item["chat"], str) and CHAT_LINK_RE.match(item["chat"])):
        problems.append("chat is not a claude.ai session link")
    if isinstance(item.get("key"), str) and f"{item['key']}.json" != name:
        problems.append("key does not match the file name")
    return problems


def store_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def save_item(item: dict) -> None:
    store.write_atomic(ensure_outbox() / f"{item['key']}.json", json.dumps(item, indent=2, sort_keys=True) + "\n")


def drop_item(key: str) -> None:
    with contextlib.suppress(OSError):
        (outbox_dir() / f"{key}.json").unlink()


def load_items(stamp: int, events: list[dict]) -> list[dict]:
    """Every readable item. A file that cannot be parsed or fails the checks is moved aside to `<name>.corrupt` (kept
    for the user to look at) and logged; the state it described is recreated from the chains by `reconcile`."""
    folder = outbox_dir()
    try:
        names = sorted(entry.name for entry in folder.iterdir())
    except FileNotFoundError:
        return []
    items = []
    for name in names:
        if not name.endswith(".json") or name == "meta.json" or name.startswith(".tmp-"):
            continue
        try:
            data = json.loads((folder / name).read_text())
            problems = item_problems(data, name)
        except (OSError, ValueError) as exc:
            problems = [f"unreadable: {type(exc).__name__}"]
            data = None
        if problems:
            with contextlib.suppress(OSError):
                os.replace(folder / name, folder / f"{name}.corrupt")
            events.append({"ts": stamp, "event": "outbox-corrupt", "file": name, "why": "; ".join(problems)[:200]})
            continue
        if data["queued_at"] > stamp or data["since"] > stamp:  # written under a clock that was ahead: count from now
            data["queued_at"], data["since"] = min(data["queued_at"], stamp), min(data["since"], stamp)
            save_item(data)  # saved, so the repair holds when the clock moves forward again
            events.append({"ts": stamp, "event": "outbox-item-repaired", "key": data["key"], "why": "time in the future"})
        items.append(data)
    return items


def load_meta(stamp: int, events: list[dict]) -> dict:
    """meta.json, repaired: an unreadable file means "just sent" (waits the gap, never floods), a last-sent time in the
    future (clock jumped back) is clamped to now, and an `attempt` left by a crash counts as a send."""
    path = outbox_dir() / "meta.json"
    meta: dict = {"schema": SCHEMA, "last_sent_at": None, "attempt": None,
                  "failures": {"count": 0, "next_try": 0, "last_error": ""}}
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return meta
    except (OSError, ValueError):
        events.append({"ts": stamp, "event": "outbox-meta-corrupt"})
        meta["last_sent_at"] = stamp
        return meta
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        events.append({"ts": stamp, "event": "outbox-meta-corrupt"})
        meta["last_sent_at"] = stamp
        return meta
    last = data.get("last_sent_at")
    if last is not None:
        meta["last_sent_at"] = last if store_int(last) else stamp  # a value of the wrong type reads as "just sent"
    failures = data.get("failures")
    if isinstance(failures, dict) and store_int(failures.get("count")) and store_int(failures.get("next_try")):
        meta["failures"] = {"count": max(0, failures["count"]), "next_try": failures["next_try"],
                            "last_error": clean(failures.get("last_error", ""), 160)}
    attempt = data.get("attempt")
    if attempt is not None:
        at = attempt.get("at") if isinstance(attempt, dict) else None
        at = at if store_int(at) else stamp
        meta["last_sent_at"] = max(meta["last_sent_at"] or 0, at)
        events.append({"ts": stamp, "event": "alert-ambiguous", "attempt_at": at})
    if store_int(meta["last_sent_at"]) and meta["last_sent_at"] > stamp:  # the clock jumped back: wait from now
        meta["last_sent_at"] = stamp
        events.append({"ts": stamp, "event": "outbox-meta-repaired", "why": "last send in the future"})
    if meta["failures"]["next_try"] > stamp + 900:  # the longest pause there is
        meta["failures"]["next_try"] = stamp
        events.append({"ts": stamp, "event": "outbox-meta-repaired", "why": "retry time in the future"})
    return meta


def save_meta(meta: dict) -> None:
    store.write_atomic(ensure_outbox() / "meta.json", json.dumps(meta, indent=2, sort_keys=True) + "\n")


# ----------------------------------------------------------------------------- enqueue, reconcile, resolve

def default_command(chain: dict) -> str:
    if chain["state"] == "waiting-user":
        return "claude agents"
    return f"make chain-show PLAN={chain['repo']}/{chain['plan']}"


@contextlib.contextmanager
def outbox_lock(wait: float = 10.0):
    """Short-lived lock over the outbox files (never held across a send). Raises store.LockBusy after `wait` seconds."""
    fd = os.open(ensure_outbox() / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise store.LockBusy(f"outbox lock still held after {wait:g}s") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def enqueue(alert: dict, chain: dict | None, stamp: int) -> None:
    with outbox_lock():
        enqueue_locked(alert, chain, stamp)


def enqueue_locked(alert: dict, chain: dict | None, stamp: int) -> None:
    """Add or update the notice for one chain and kind. The same episode only refreshes text and command (delivery and
    reminder state are kept); a new episode replaces it, so the next message tells the user again."""
    kind = alert.get("kind") if alert.get("kind") in KINDS else "needs-you"  # unknown kinds are shown, never dropped
    chain_id = chain["chain_id"] if chain is not None else None
    slot = clean(alert.get("slot") or "", SLOT_MAX)
    # a global notice may name its own slot, so two different global problems (circuit breaker, stopped watcher) never
    # replace each other's item: `global.<slot>.needs-you`; with no slot it stays the shared `global.needs-you`.
    # A refused start-queue entry names `queue-<entry id>` so two refused entries never share one item.
    key = f"{chain_id or 'global'}.{kind}" if chain is not None or not SLOT_RE.fullmatch(slot) \
        else f"global.{slot}.{kind}"
    if chain is not None and kind == "needs-you":
        episode, since = episode_of(chain), chain["state_since"]
        schedule = {"waiting-user": "question", "parked": "parked"}.get(chain["state"], "slow")
    elif chain is not None and kind == "ready":
        episode, since, schedule = str(alert.get("episode") or episode_of(chain)), stamp, "slow"
    elif kind == "needs-you":
        episode, since, schedule = str(alert.get("episode") or "global"), stamp, "slow"
    else:
        episode, since, schedule = f"info@{stamp}", stamp, "none"
    since = since if store_int(since) and since <= stamp else stamp
    plan = clean(alert.get("plan") or GLOBAL_PLAN, 80) or GLOBAL_PLAN
    stage = clean(alert.get("stage") or GLOBAL_STAGE, 40) or GLOBAL_STAGE
    command = safe_command(alert.get("command") or (default_command(chain) if chain is not None else None))
    item = {"schema": SCHEMA, "key": key, "kind": kind, "chain_id": chain_id, "plan": plan, "stage": stage,
            "text": clean(alert.get("text") or "needs you", stage_chain.MAX_NOTICE) or "needs you", "command": command,
            "episode": episode, "since": since, "queued_at": stamp, "urgent": bool(alert.get("urgent")),
            "delivered_at": None, "reminders_sent": 0, "schedule": schedule}
    link = safe_link(alert.get("link")) if kind in ("ready", "info") else None
    if kind == "info" and link is not None and not RUN_LINK_RE.match(link) and not (
            alert.get("main") is True and PR_LINK_RE.match(link)):
        link = None  # an information notice keeps only a GitHub Actions run link (a PR link stays out of its line), except
        # the end message of a main-branch watch, which names the fixer's PR
    if link is not None:
        item["link"] = link
    if alert.get("immediate") is True and kind == "info":
        item["immediate"] = True  # sent at the next flush, never held back by the information wait or the minimum gap
    if alert.get("shots") is True:
        item["shots"] = True  # the folder itself is looked up when the line is written: the plan may move to completed/
    if chain is not None and chain.get("shadow") is True:
        item["practice"] = True
    old = read_item(key)
    if chain is not None and (kind != "info" or item.get("shots") is True):  # information needs a link only for its screenshots
        chat = chat_link(chain, stamp)
        if chat is None and old is not None and old["episode"] == episode:
            chat = old.get("chat")  # the session has ended since; its conversation is still there
        if chat is not None:
            item["chat"] = chat
    if old is not None:
        if kind == "info" and old["delivered_at"] is None:
            item["queued_at"] = old["queued_at"]  # the wait for a lone information notice is not restarted
        elif old["episode"] == episode:
            item.update(queued_at=old["queued_at"], delivered_at=old["delivered_at"],
                        reminders_sent=old["reminders_sent"], since=old["since"], urgent=old["urgent"] or item["urgent"])
    save_item(item)


def read_item(key: str) -> dict | None:
    name = f"{key}.json"
    try:
        data = json.loads((outbox_dir() / name).read_text())
    except (OSError, ValueError):
        return None
    return data if not item_problems(data, name) else None


def refresh_needs_you(chain: dict, text: str, command: str) -> bool:
    """Change the words of the chain's open needs-you notice in place (same episode only): new `text` and `command`, the
    `chat` link dropped. Delivery and reminder state, `since`, `episode` and `queued_at` stay as they were, so nothing new is
    sent. Writes nothing when the stored words already match. True when it wrote."""
    key = f"{chain['chain_id']}.needs-you"
    wanted_text = clean(text, stage_chain.MAX_NOTICE) or "needs you"
    wanted_command = safe_command(command)
    with outbox_lock():
        old = read_item(key)
        if old is None or old["episode"] != episode_of(chain):
            return False
        if old["text"] == wanted_text and old["command"] == wanted_command and "chat" not in old:
            return False
        item = {k: v for k, v in old.items() if k != "chat"}
        item.update(text=wanted_text, command=wanted_command)
        save_item(item)
    return True


def enqueue_all(actions: list[dict], chain: dict | None, stamp: int) -> None:
    for action in actions:
        if action.get("type") == "alert":
            enqueue(action, chain, stamp)


# ----------------------------------------------------------------------------- master runs

def is_master_id(value: object) -> bool:
    return isinstance(value, str) and stage_chain.MASTER_ID.match(value) is not None


def enqueue_master(action: dict, run: dict, stamp: int) -> None:
    with outbox_lock():
        enqueue_master_locked(action, run, stamp)


def enqueue_master_locked(action: dict, run: dict, stamp: int) -> None:
    """The notice of one master run, as an item keyed by the run's id the way a chain's is keyed by its id: `<id>.needs-you`
    (episode from the run's `state_since`), `<id>.info` (finished) and `<id>.sync` (the plans sync kept failing; said once,
    dropped when the sync catches up). Two runs never share an item."""
    master_id = run["master_id"]
    if action.get("kind") == "info":
        kind, suffix, episode, since, schedule = "info", "info", f"info@{stamp}", stamp, "none"
        if str(action.get("key") or "").startswith("deploy-failed"):  # a deploy notice names its own step, so it never replaces the finished notice
            suffix = "deploy-" + (re.sub(r"[^A-Za-z0-9]", "", str(action.get("step") or "")) or "step")
    elif action.get("key") == "sync-failed":
        kind, suffix, episode, since, schedule = "needs-you", "sync", "sync-failed", stamp, "none"
    else:
        kind, suffix, episode, since, schedule = "needs-you", "needs-you", episode_of(run), run["state_since"], "slow"
    key = f"{master_id}.{suffix}"
    since = since if store_int(since) and since <= stamp else stamp
    plan = f"{run['repo']}/{run['plan']}"
    item = {"schema": SCHEMA, "key": key, "kind": kind, "chain_id": master_id, "plan": clean(plan, 80) or GLOBAL_PLAN,
            "stage": "master", "text": clean(action.get("text") or "needs you", stage_chain.MAX_NOTICE) or "needs you",
            "command": safe_command(f"make chain-show PLAN={plan}"), "episode": episode, "since": since, "queued_at": stamp,
            "urgent": False, "delivered_at": None, "reminders_sent": 0, "schedule": schedule}
    if run.get("practice") is True:
        item["practice"] = True
    link = safe_link(action.get("link")) if kind == "info" else None
    if kind == "info" and str(action.get("key") or "").startswith("deploy-failed"):
        item["immediate"] = True  # a failed deploy is sent at the next flush, not after the information wait
    if link is not None and RUN_LINK_RE.match(link):
        item["link"] = link
    old = read_item(key)
    if old is not None:
        if kind == "info" and old["delivered_at"] is None:
            item["queued_at"] = old["queued_at"]
        elif old["episode"] == episode:
            item.update(queued_at=old["queued_at"], delivered_at=old["delivered_at"], reminders_sent=old["reminders_sent"],
                        since=old["since"])
    save_item(item)


def reconcile_masters(runs: list[dict], have: dict[str, dict], stamp: int) -> bool:
    """A run in `needs-user` for a cause it owns, with no notice for this stay, gets one; so does a finished run whose
    information notice was never queued. A `needs-user` the run's chain already told the user about is never rebuilt."""
    changed = False
    for run in runs:
        master_id = run["master_id"]
        if run["state"] == "needs-user" and run.get("notice_owed") is True:
            existing = have.get(f"{master_id}.needs-you")
            if existing is None or existing["episode"] != episode_of(run):
                enqueue_master_locked({"kind": "needs-you", "text": run.get("reason") or "needs you"}, run, stamp)
                changed = True
        elif run["state"] == "finished" and run.get("info_owed") is True and f"{master_id}.info" not in have:
            enqueue_master_locked({"kind": "info", "text": f"Master {run['plan']} is finished: every step is merged or moved."},
                                  run, stamp)
            changed = True
    return changed


def master_item_ok(item: dict, run: dict | None, runs_unreadable: bool) -> bool:
    if item["kind"] == "info":
        return True
    if run is None:
        return runs_unreadable
    if item["key"].endswith(".sync"):
        return run.get("sync_pending") is True and run["state"] != "cancelled"
    return run["state"] == "needs-user" and item["episode"] == episode_of(run)


def reconcile(chains: list[dict], items: list[dict], stamp: int, runs: list[dict] | None = None) -> list[dict]:
    """The catch-all behind every crash and every failed enqueue: a chain that needs the user and has no notice for
    its current stay in that state gets a generic one. Returns the items as they are now."""
    have = {item["key"]: item for item in items}
    changed = reconcile_masters(runs, have, stamp) if runs else False
    for chain in chains:
        state = chain["state"]
        head, url = chain.get("ready_head"), chain.get("ready_url")
        if state == "waiting-merge" and isinstance(head, str) and head and safe_link(url) is not None:
            ready = have.get(f"{chain['chain_id']}.ready")  # a PR last seen ready whose notice is missing is rebuilt
            if (ready is None or ready["episode"] != f"ready@{head}") and chain.get("ready_quiet") != head:
                enqueue_locked({"kind": "ready", "plan": f"{chain['repo']}/{chain['plan']}",
                                "stage": chain.get("link") or "?", "link": url, "episode": f"ready@{head}",
                                "text": stage_chain.ready_text(chain),
                                "shots": stage_chain.has_shots(chain.get("pr_ui"))}, chain, stamp)
                changed = True
            continue
        if state not in NOTIFY_STATES:
            continue
        existing = have.get(f"{chain['chain_id']}.needs-you")
        if existing is not None and existing["episode"] == episode_of(chain):
            continue
        cover = exhausted_episode(chain)
        if cover is not None and (have.get(USAGE_EXHAUSTED_KEY) or {}).get("episode") == cover:
            continue  # the one notice of an exhausted usage-limit probe run names this chain
        enqueue_locked({"kind": "needs-you", "plan": f"{chain['repo']}/{chain['plan']}", "stage": chain.get("link") or "?",
                        "text": NOTIFY_STATES[state]}, chain, stamp)
        changed = True
    return load_items(stamp, []) if changed else items


def resolve(items: list[dict], chains: list[dict], unreadable: bool, events: list[dict], stamp: int,
            runs: list[dict] | None = None, runs_unreadable: bool = False) -> list[dict]:
    """Drop notices that no longer apply: the chain left the state, was cancelled or finished (information notices
    stay until sent). With an unreadable chain file a notice whose chain is not found is kept: it cannot be proven
    resolved. The exhausted-week notice is kept after it is sent and dropped when no chain names it any more. A master
    run's notice is dropped when its run leaves `needs-user` (the same rule, read from the masters store); the notices
    of a store that was not read (`runs` None) are kept."""
    by_id = {chain["chain_id"]: chain for chain in chains}
    by_master = {run["master_id"]: run for run in runs or []}
    kept = []
    for item in items:
        chain = by_id.get(item["chain_id"]) if item["chain_id"] else None
        if is_master_id(item["chain_id"]):
            ok = True if runs is None else master_item_ok(item, by_master.get(item["chain_id"]), runs_unreadable)
        elif item["kind"] == "info":
            ok = True
        elif item["chain_id"] is None and item["episode"].startswith("masters-stale@"):
            ok = runs is None or runs_unreadable or masters.heartbeat_stale(runs, store.read_heartbeat(masters.HEARTBEAT_FILE), stamp)
        elif item["chain_id"] is None and item["episode"].startswith(USAGE_EXHAUSTED_PREFIX):
            ok = unreadable or any(exhausted_episode(chain) == item["episode"] for chain in chains)  # until every chain is resumed
        elif item["chain_id"] is None and item["episode"].startswith(QUEUE_DAMAGED_PREFIX):
            ok = store.read_queue()[1]  # until the queue is repaired
        elif item["chain_id"] is None:
            # a global notice: the unreadable-file one lasts while it is true, others until sent (the exhausted-week
            # notice is handled above: kept once sent)
            ok = unreadable if item["episode"] == "unreadable-state" else (runs_unreadable if item["episode"] == "unreadable-masters" else True)
        elif chain is None:
            ok = unreadable
        elif item["kind"] == "needs-you":
            ok = chain["state"] in NOTIFY_STATES and item["episode"] == episode_of(chain)
        else:  # ready: only while the chain waits on a PR last seen ready at the head the notice names
            ok = chain["state"] == "waiting-merge"
            if ok and item["episode"].startswith("ready@"):
                ok = item["episode"] == f"ready@{chain.get('ready_head')}"
        if ok:
            kept.append(item)
        else:
            drop_item(item["key"])
            events.append({"ts": stamp, "event": "outbox-resolved", "key": item["key"], "delivered": item["delivered_at"] is not None})
    return kept


# ----------------------------------------------------------------------------- batching

def due_reminder(item: dict, stamp: int) -> tuple[int, int] | None:
    """(reminders now due, how many are used) for a delivered item with a schedule, or None when nothing is due."""
    if item["delivered_at"] is None or item["schedule"] == "none":
        return None
    due = reminders_due(item["schedule"], stamp - item["since"])
    return (due, item["reminders_sent"]) if due > item["reminders_sent"] else None


def joinable_reminder(item: dict, stamp: int) -> bool:
    """A reminder that is not yet due but falls inside the join window: min(30 minutes, 20% of its own delay)."""
    if item["delivered_at"] is None or item["schedule"] == "none" or due_reminder(item, stamp):
        return False
    delay = reminder_delay(item["schedule"], item["reminders_sent"])
    if delay is None:
        return False
    lead = item["since"] + delay - stamp
    return 0 < lead <= min(JOIN_MAX, JOIN_FRACTION * delay)


def plan_message(items: list[dict], meta: dict, stamp: int) -> list[tuple[dict, bool]] | None:
    """(item, is_reminder) entries for the message to send now, in the order needs-you, ready, information; None when
    nothing should go out yet."""
    fresh = [item for item in items if item["delivered_at"] is None and item["kind"] != "info"]
    infos = [item for item in items if item["kind"] == "info"]
    reminders = [item for item in items if due_reminder(item, stamp) is not None]
    joins = [item for item in items if joinable_reminder(item, stamp)]
    triggers = [item["queued_at"] if item["urgent"] else item["queued_at"] + FIRST_WAIT for item in fresh]
    if reminders:
        triggers.append(stamp)
    immediate = [item for item in infos if item.get("immediate") is True]
    triggers += [item["queued_at"] for item in immediate]
    only_immediate = bool(immediate) and not triggers[:-len(immediate)]  # nothing else is due: an ordinary notice keeps waiting
    triggers += [item["queued_at"] + INFO_WAIT for item in infos] if not triggers else []
    if not triggers or min(triggers) > stamp:
        return None
    urgent = any(item["urgent"] and item["queued_at"] <= stamp for item in fresh)
    if meta["failures"]["next_try"] > stamp:
        return None  # a failing send still backs off: an immediate notice cannot flood
    last = meta["last_sent_at"]
    if not only_immediate and store_int(last) and stamp - last < (URGENT_GAP if urgent else MIN_GAP):
        return None
    if only_immediate:
        return [(item, False) for item in immediate]
    entries = [(item, False) for item in fresh] + [(item, True) for item in reminders + joins] \
        + [(item, False) for item in infos]
    order = {kind: index for index, (kind, _title) in enumerate(SECTIONS)}
    entries.sort(key=lambda entry: (order[entry[0]["kind"]], entry[0]["since"], entry[0]["key"]))
    return entries


def cut_text(text: str, room: int) -> str:
    """The notice text cut to `room` at a word. An after-merge notice starts with the leave command
    (`stage_chain.LEAVE_LEAD` up to the first `;`), which is never cut inside: when `room` ends within it, the text is
    that sentence alone."""
    if len(text) <= room:
        return text
    if text.startswith(stage_chain.LEAVE_LEAD) and ";" in text:
        lead = text.split(";", 1)[0]
        if room - 3 <= len(lead) + 2:  # not even room for the lead plus "; ": the command alone, never cut
            return lead
    return text[:room - 3].rsplit(" ", 1)[0].rstrip() + "..." if " " in text[:room - 3] else text[:room - 3] + "..."


def entry_line(item: dict, reminder: bool, stamp: int) -> str:
    """One line, plus a second one with the chat link when there is one. Only the text is ever cut (at a word), so the
    command at the end always arrives whole."""
    head = f"- {'[practice] ' if item.get('practice') is True else ''}{item['plan']} {item['stage']}: " + ("reminder, " if reminder and item["kind"] != "info" else "")
    waited = f" (waiting {format_age(stamp - item['since'])})"
    if item["kind"] == "info":
        what = "run" if RUN_LINK_RE.match(str(item.get("link"))) else "PR"
        tail = f". See the {what}: {item['link']}" if item.get("link") else ""
    elif item["kind"] == "ready" and item.get("link"):
        tail = f"{waited}. Merge it here: {item['link']}"
    else:
        tail = f"{waited}. Run: {item['command']}"
    folder = shots_folder(item["plan"]) if item.get("shots") is True else None
    if folder is not None and LINE_LIMIT - len(head) - len(tail) - len(folder) - 15 >= MIN_TEXT_ROOM:
        tail = f". View the screenshots in {folder}" + tail  # between the text and the link or command, which always arrive whole
    room = max(20, LINE_LIMIT - len(head) - len(tail))
    text = cut_text(item["text"], room)
    chat = f"\n  Open the chat: {item['chat']}" if item.get("chat") else ""
    return head + text + tail + chat


def compose(entries: list[tuple[dict, bool]], stamp: int) -> tuple[str, list[tuple[dict, bool]]]:
    """(message body, the entries that fit). Cut from the end; the rest stay unsent."""
    chosen: list[tuple[dict, bool]] = []
    used, started = 0, set()
    for index, (item, reminder) in enumerate(entries):
        cost = len(entry_line(item, reminder, stamp)) + 1
        if item["kind"] not in started:
            cost += 28
        last = index == len(entries) - 1
        if used + cost + (0 if last else MORE_RESERVE) > BODY_LIMIT and chosen:
            break
        chosen.append((item, reminder))
        started.add(item["kind"])
        used += cost
    lines: list[str] = []
    for kind, title in SECTIONS:
        group = [(item, reminder) for item, reminder in chosen if item["kind"] == kind]
        if group:
            lines.append(f"{title} ({len(group)})")
            lines += [entry_line(item, reminder, stamp) for item, reminder in group]
    if len(chosen) < len(entries):
        lines.append(f"+{len(entries) - len(chosen)} more: make chain-ls")
    return "\n".join(lines)[:BODY_LIMIT], chosen


def mark_delivered(chosen: list[tuple[dict, bool]], stamp: int) -> None:
    """Record what went out. A reminder that was due, and any earlier one it replaces, counts as sent; a reminder that
    joined early counts as sent too, so it is not sent again when it falls due."""
    for sent, reminder in chosen:
        item = read_item(sent["key"])
        if item is None or item["episode"] != sent["episode"]:
            continue  # resolved or replaced while the message was on its way: the newer state decides
        if item["kind"] == "info" or (item["chain_id"] is None and item["episode"] not in ("unreadable-state", "unreadable-masters")
                                      and not item["episode"].startswith((QUEUE_DAMAGED_PREFIX, USAGE_EXHAUSTED_PREFIX))):
            # an exhausted-week notice stays after it is sent: it covers the chains it names (`reconcile`), so they are not
            # sent again one by one; `resolve` drops it when no chain names it any more
            drop_item(item["key"])
            continue
        if item["delivered_at"] is None:
            item["delivered_at"] = stamp
            item["reminders_sent"] = max(item["reminders_sent"], reminders_due(item["schedule"], stamp - item["since"]))
        elif reminder:
            due = reminders_due(item["schedule"], stamp - item["since"])
            joined_early = due <= item["reminders_sent"]  # not yet due: it joined inside the window
            item["reminders_sent"] = item["reminders_sent"] + 1 if joined_early else due
        save_item(item)


def failure_pause(count: int) -> int:
    """Seconds to wait after the `count`-th failure in a row: none for the first two, then 1, 2, 4... minutes, max 15."""
    return 0 if count < 3 else min(900, 60 * 2 ** (count - 3))


def flush(stamp: int, chains: list[dict], unreadable: bool, sender: Sender, runs: list[dict] | None = None,
          runs_unreadable: bool = False) -> tuple[list[dict], str]:
    """One alert round. Returns (events to log, error text or '' for the throttled error log). Never marks anything
    sent before the sender said delivered. Raises OSError only when the outbox cannot be written; the caller logs it.
    `runs` are the master runs of the masters store (None: not read, so their notices are neither rebuilt nor dropped)."""
    events: list[dict] = []
    with outbox_lock():  # short: plan the message and journal the attempt
        meta = load_meta(stamp, events)
        items = load_items(stamp, events)
        items = reconcile(chains, items, stamp, runs)
        items = resolve(items, chains, unreadable, events, stamp, runs, runs_unreadable)
        entries = plan_message(items, meta, stamp)
        if entries is None:
            persist_if_repaired(meta, events)
            return events, ""
        body, chosen = compose(entries, stamp)
        meta["attempt"] = {"at": stamp}
        save_meta(meta)  # the attempt is on disk before anything is sent: a crash after the send cannot send again within 15 minutes
    crash_point("alert-attempt-saved")
    try:  # the send (up to 25 s) holds no lock, so user commands and the next tick are never kept waiting by Discord
        ok, error = sender.send(body)
    except Exception as exc:  # noqa: BLE001 - a sender that raises is a failed send, not a crashed tick
        ok, error = False, f"sender raised {type(exc).__name__}"
    crash_point("alert-sent")
    with outbox_lock():
        if ok:
            mark_delivered(chosen, stamp)
            meta.update(last_sent_at=stamp, attempt=None)
            meta["failures"] = {"count": 0, "next_try": 0, "last_error": ""}
            save_meta(meta)
            events.append({"ts": stamp, "event": "alert-sent", "items": len(chosen), "chars": len(body),
                           "keys": [item["key"] for item, _reminder in chosen]})
            return events, ""
        count = meta["failures"]["count"] + 1
        meta["attempt"] = None
        meta["failures"] = {"count": count, "next_try": stamp + failure_pause(count), "last_error": clean(error, 160)}
        save_meta(meta)
    events.append({"ts": stamp, "event": "alert-failed", "items": len(chosen), "failures": count, "error": clean(error, 160)})
    return events, f"alert not delivered: {clean(error, 160)}"  # no count: a changing text would defeat the log throttle


def persist_if_repaired(meta: dict, events: list[dict]) -> None:
    """A repaired meta (clock clamp, ambiguous attempt, unreadable file) is written back so the repair sticks."""
    if any(e["event"] in ("alert-ambiguous", "outbox-meta-corrupt", "outbox-meta-repaired") for e in events):
        meta["attempt"] = None
        save_meta(meta)
