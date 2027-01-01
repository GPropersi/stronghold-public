#!/usr/bin/env python3
"""What did a chain's session say last, and what is it asking? Read-only (stdlib only).

Usage: chain_chat.py REF [--stage STAGE] [--last N] [--full]
       make chain-chat PLAN=<ref> [STAGE=<stage>] [LAST=<n>] [FULL=1]

REF is a chain id, <repo>/<plan>, a master run (its newest step chain) or a session's 8-character short id. The newest
session of the chain is shown, or the newest one of --stage. Only what the session and the user wrote is printed, plus
one line per tool call; --full adds tool results. Credentials are masked. At most the last 4 MB of a conversation is read.
A question nobody answered yet is printed last, with its options.

Exit: 0 shown | 2 usage | 4 no conversation file | 18 chain state or conversation unreadable | 19 no such chain or session
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

import stage_chain_cli
import stage_chain_world
import stage_result

OK, USAGE, NO_CHAT, UNREADABLE, NO_CHAIN = 0, 2, 4, 18, 19
READ_BYTES = 4 * 1024 * 1024
TEXT_CHARS = 3000
TOOL_CHARS = 200
RESULT_CHARS = 900
SHORT_ID = re.compile(r"^[0-9a-f]{8}$")
ASK_TOOL = "AskUserQuestion"


class ChatError(Exception):
    """Nothing can be shown; `code` is the exit code."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


def step_chain(run: dict, chains: list[dict]) -> dict:
    """The newest chain a master run started for one of its steps."""
    owned = [c for c in chains if isinstance(c.get("parent"), dict) and c["parent"].get("master_id") == run["master_id"]]
    if not owned:
        raise ChatError(NO_CHAIN, f"master run {run['master_id']} has started no step chain yet")
    return max(owned, key=lambda c: (c["created_at"], c["chain_id"]))


def pick_session(ref: str, stage: str | None) -> tuple[dict, dict]:
    """(chain, session entry) that `ref` names; ChatError when there is none."""
    chains = stage_chain_cli.load_all(lenient=True)
    if SHORT_ID.match(ref):
        for chain in chains:
            for entry in chain["sessions"]:
                if entry.get("short_id") == ref:
                    return chain, entry
        raise ChatError(NO_CHAIN, f"no chain started a session {ref}")
    run = stage_chain_cli.find_run(ref, stage_chain_cli.load_runs_lenient())
    chain = step_chain(run, chains) if run is not None else stage_chain_cli.pick_chain(ref, chains)
    entries = [e for e in chain["sessions"] if stage is None or e.get("stage") == stage]
    if not entries:
        raise ChatError(NO_CHAIN, f"chain {chain['chain_id']} has no {stage or 'started'} session")
    return chain, entries[-1]


def chat_path(session_id: object) -> Path:
    projects = Path.home() / ".claude" / "projects"
    if not isinstance(session_id, str) or not stage_chain_world.SESSION_ID.match(session_id):
        raise ChatError(NO_CHAT, "the chain never learned this session's id, so its conversation cannot be found")
    try:
        found = next((p / f"{session_id}.jsonl" for p in projects.iterdir() if (p / f"{session_id}.jsonl").is_file()), None)
    except OSError as exc:
        raise ChatError(UNREADABLE, f"cannot read {projects}: {exc}") from exc
    if found is None:
        raise ChatError(NO_CHAT, f"no conversation file for session {session_id}")
    return found


def read_entries(path: Path) -> list[dict]:
    """The complete entries in the last READ_BYTES of a conversation, oldest first."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - READ_BYTES)
            handle.seek(start)
            lines = handle.read().split(b"\n")
    except OSError as exc:
        raise ChatError(UNREADABLE, f"cannot read the conversation: {exc}") from exc
    entries = []
    for raw in lines[1:] if start else lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue  # a blank or half-written line
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def clip(value: object, limit: int) -> str:
    text = stage_result.mask(value if isinstance(value, str) else json.dumps(value))  # masked first: a cut could hide a match
    return text if len(text) <= limit else text[:limit] + " [cut]"


def question_text(tool_input: object) -> str:
    """The questions of one AskUserQuestion call with their options."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    lines = []
    for item in questions if isinstance(questions, list) else []:
        if not isinstance(item, dict):
            continue
        lines.append(clip(item.get("question", "?"), TEXT_CHARS))
        for option in item.get("options") or []:
            if isinstance(option, dict):
                lines.append(clip(f"  - {option.get('label', '?')}: {option.get('description', '')}", TEXT_CHARS))
    return "\n".join(lines) or "(question text not readable)"


def limit_note(entry: dict) -> str:
    """When a usage limit ends, for an entry that carries it; else an empty string."""
    params = entry.get("apiErrorParams")
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    resets = info.get("resetsAt") if isinstance(info, dict) else None
    if not isinstance(resets, (int, float)) or isinstance(resets, bool):
        return ""
    try:
        return f" (limit resets {datetime.datetime.fromtimestamp(resets).astimezone():%Y-%m-%d %H:%M %Z})"
    except (OverflowError, OSError, ValueError):
        return ""


def content_blocks(entry: dict) -> list[dict]:
    """The parts of one conversation entry; plain text counts as one text part."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def block_lines(entry: dict, full: bool) -> list[tuple[str, str]]:
    """(who, text) for each part of one conversation entry worth showing."""
    if entry.get("type") not in ("user", "assistant") or entry.get("isMeta") is True:
        return []
    who = "session" if entry["type"] == "assistant" else "input"
    out = []
    for block in content_blocks(entry):
        kind = block.get("type")
        if kind == "text" and str(block.get("text", "")).strip():
            out.append((who, clip(block["text"], TEXT_CHARS) + limit_note(entry)))
        elif kind == "tool_use" and block.get("name") == ASK_TOOL:
            out.append(("asked", question_text(block.get("input"))))
        elif kind == "tool_use":
            out.append(("tool", f"{block.get('name', '?')} {clip(block.get('input'), TOOL_CHARS)}"))
        elif kind == "tool_result" and full:
            out.append(("result", clip(block.get("content"), RESULT_CHARS)))
    return out


def open_question(entries: list[dict]) -> str | None:
    """The newest AskUserQuestion call that has no result yet."""
    asked: dict[str, str] = {}
    for entry in entries:
        for block in content_blocks(entry):
            if block.get("type") == "tool_use" and block.get("name") == ASK_TOOL:
                asked[str(block.get("id"))] = question_text(block.get("input"))
            elif block.get("type") == "tool_result":
                asked.pop(str(block.get("tool_use_id")), None)
    return list(asked.values())[-1] if asked else None


def local_time(stamp: object) -> str:
    try:
        return f"{datetime.datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).astimezone():%m-%d %H:%M}"
    except ValueError:
        return "--:--"


def show(ref: str, stage: str | None, last: int, full: bool) -> None:
    chain, session = pick_session(ref, stage)
    entries = read_entries(chat_path(session.get("session_id")))
    print(f"{chain['repo']}/{chain['plan']}  chain {chain['chain_id']} is {chain['state']}"
          + (f": {clip(chain['reason'], TEXT_CHARS)}" if chain.get("reason") else ""))
    print(f"{session.get('stage')} session {session.get('short_id')}"
          + (" (closed by the watcher)" if session.get("closed_at") else ""))
    lines = [(entry.get("timestamp"), who, text) for entry in entries for who, text in block_lines(entry, full)]
    for stamp, who, text in lines[-last:]:
        print(f"\n[{local_time(stamp)}] {who}: {text}")
    question = open_question(entries)
    print(f"\nWAITING FOR AN ANSWER:\n{question}" if question
          else "\nno unanswered question form (the last message above may still ask something in plain text)")


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="chain-chat", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("ref")
    parser.add_argument("--stage")
    parser.add_argument("--last", type=positive, default=12)
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args(argv)
    try:
        show(args.ref, args.stage, args.last, args.full)
    except (ChatError, stage_chain_cli.Refusal) as exc:
        print(f"chain-chat: {exc}", file=sys.stderr)
        return exc.code
    return OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
