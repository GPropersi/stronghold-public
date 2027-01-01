"""Finds the user's own turns in a conversation file (stdlib plus the chain's own constants; no message text leaves).

A stopped chain goes back to running when the user settles the stop in the stage's own chat. Only two entries count as
that: a prompt the user typed, and the user's answer to an `AskUserQuestion`. Everything else is something the session or
the chain did, and an entry that cannot be told apart never counts (fail closed). The entry shapes were read from real
conversation files on 2026-12-31 and are pinned by fixtures in `test_stage_chain_sessions.py`:

  typed prompt        type=user, origin={"kind": "human"}, content one or more text blocks (or a plain string)
  tool result         type=user, `toolUseResult` set, content holds a `tool_result` block
  AskUserQuestion     a tool result whose `tool_use_id` is an `AskUserQuestion` tool_use and whose `toolUseResult` carries
                      `answers`
  task notification   type=user, origin kind `task-notification`, content a string starting with `<`
  subagent hand-back  type=user, isMeta, origin with a `body` and no `kind`
  meta / injected     isMeta true, or content starting with `<` (command output, system reminders)
  compaction summary  isCompactSummary true
  chain-sent prompt   the fixed resume and repair texts (`stage_chain`), and a stage's slash command
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import stage_chain
import stage_chain_limit as limit_reader

START_BYTES = 256 * 1024  # the first look at the end of the file
MAX_BYTES = 8 * 1024 * 1024  # never read further back than this
ASK_TOOL = "AskUserQuestion"
TURN_END_SUBTYPES = ("turn_duration",)
CHAIN_PROMPT_START = ("The chain is letting you check again",)
CHAIN_COMMAND = re.compile(r"^/(?:plan-creator|plan-reviewer|run-plan|git-push|pr-review-fixer|split-pr|after-merge)(?:\s|$)")


def chain_prompts() -> set[str]:
    """The fixed texts the chain itself sends into a session (resumes and repairs)."""
    return {*stage_chain.RESUME_PROMPTS.values(), *stage_chain.REPAIR_PROMPTS.values()}


def is_chain_prompt(text: str) -> bool:
    plain = " ".join(text.split())
    return plain in {" ".join(item.split()) for item in chain_prompts()} or plain.startswith(CHAIN_PROMPT_START) \
        or bool(CHAIN_COMMAND.match(plain))


def _blocks(entry: dict) -> list[dict] | str | None:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(block, dict) for block in content):
        return content
    return None


def _plain_entry(entry: dict) -> bool:
    """A user entry of the main conversation that is not meta, injected, a compaction summary or a subagent's."""
    return entry.get("type") == "user" and entry.get("isSidechain") is not True and entry.get("isMeta") is not True \
        and entry.get("isCompactSummary") is not True


def is_typed_prompt(entry: dict) -> bool:
    """A prompt the user typed: human origin and nothing else in it, plain text, not a command's output, not sent by the chain."""
    if not _plain_entry(entry) or entry.get("toolUseResult") is not None:
        return False
    origin = entry.get("origin")
    if not isinstance(origin, dict) or set(origin) != {"kind"} or origin["kind"] != "human":
        return False
    content = _blocks(entry)
    if isinstance(content, list):
        if not content or any(block.get("type") != "text" or not isinstance(block.get("text"), str) for block in content):
            return False
        text = " ".join(block["text"] for block in content)
    elif isinstance(content, str):
        text = content
    else:
        return False
    return bool(text.strip()) and not text.lstrip().startswith("<") and not is_chain_prompt(text)


def is_ask_answer(entry: dict, ask_ids: set[str]) -> bool:
    """The user's answer to an `AskUserQuestion`: a tool result for one of its tool_use ids that is not an error and
    carries answers."""
    if not _plain_entry(entry):
        return False
    result = entry.get("toolUseResult")
    content = _blocks(entry)
    if not isinstance(result, dict) or not isinstance(result.get("answers"), dict) or not result["answers"] \
            or not isinstance(content, list):
        return False
    blocks = [block for block in content if block.get("type") == "tool_result"]
    return len(blocks) == 1 and blocks[0].get("tool_use_id") in ask_ids and blocks[0].get("is_error") is not True


def asked_ids(entries: list[dict]) -> set[str]:
    """The tool_use ids of every `AskUserQuestion` the session itself made (not a subagent)."""
    found: set[str] = set()
    for entry in entries:
        content = _blocks(entry) if entry.get("type") == "assistant" and entry.get("isSidechain") is not True else None
        for block in content if isinstance(content, list) else ():
            if block.get("type") == "tool_use" and block.get("name") == ASK_TOOL and isinstance(block.get("id"), str):
                found.add(block["id"])
    return found


def ends_turn(entry: dict) -> bool:
    """Does this entry show the session finished its turn or stopped to ask?"""
    if entry.get("isSidechain") is True:
        return False
    if entry.get("type") == "system":
        return entry.get("subtype") in TURN_END_SUBTYPES
    if entry.get("type") != "assistant":
        return False
    message = entry.get("message")
    if isinstance(message, dict) and message.get("stop_reason") == "end_turn":
        return True
    content = _blocks(entry)
    return isinstance(content, list) and any(block.get("type") == "tool_use" and block.get("name") == ASK_TOOL
                                             for block in content)


def user_turn_at(entries: list[dict], after: int) -> int | None:
    """The time (epoch seconds) of the newest user turn strictly after `after` that came after the session ended a turn
    that was itself at or after `after`; None when there is none or when nothing can be told. `entries` run oldest first."""
    asks = asked_ids(entries)
    ended = False
    newest: int | None = None
    for entry in entries:
        at = limit_reader.entry_time(entry)
        if at is None or at < after:
            continue
        if ends_turn(entry):
            ended = True
        if ended and at > after and (is_typed_prompt(entry) or is_ask_answer(entry, asks)):
            newest = at if newest is None else max(newest, at)
    return newest


def read_since(path: Path, after: int, start: int = START_BYTES, limit: int = MAX_BYTES) -> list[dict]:
    """The complete JSON entries from the end of the file back to the first one dated at or before `after` (or as far back
    as `limit` bytes), oldest first. Raises OSError when the file cannot be read."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        window = min(size, start)
        while True:
            handle.seek(size - window)
            lines = handle.read(window).split(b"\n")
            whole = window >= size
            if not whole:
                lines = lines[1:]  # the cut-off first line is not a whole entry
            entries = limit_reader.parse_lines(lines)
            oldest = next((at for at in (limit_reader.entry_time(item) for item in entries) if at is not None), None)
            if whole or window >= limit or (oldest is not None and oldest <= after):
                return entries
            window = min(size, window * 2, limit)
