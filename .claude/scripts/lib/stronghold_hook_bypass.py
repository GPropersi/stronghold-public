#!/usr/bin/env python3
"""Core of hooks/block-stronghold-hook-bypass.sh (stdlib only): reads a PreToolUse(Bash) payload on stdin and
prints a deny decision when the command would skip or move the stronghold's git pre-push hook, so the push
rule cannot be bypassed by an agent. Prints nothing (allow) otherwise.

Denied, only when the git invocation targets a stronghold checkout (a sub-repo is untouched):
  - `git ... push` with `--no-verify` (or an unambiguous abbreviation of it);
  - any git command with `-c core.hooksPath=...` or `--config-env core.hooksPath=...`;
  - every `git config` form that writes core.hooksPath (`<name> <value>`, `set`, `unset`, `--unset`,
    `--unset-all`, `--add`, `--replace-all`), `git config edit` / `-e`, and removing or renaming the `core`
    section; reads (`git config core.hooksPath`, `--get`, `get`, `--list`) stay allowed;
  - GIT_CONFIG_PARAMETERS / GIT_CONFIG_KEY_n naming core.hooksPath, GIT_DIR and GIT_COMMON_DIR assignments
    in a command that runs git.
`make githooks` is the one sanctioned writer (it runs git inside make, which this hook never sees); it
derives the live root itself, so `make githooks` carrying a LIVE_ROOT= assignment (argument or env prefix)
is denied. If judging crashes, a command naming git with --no-verify, hooksPath or LIVE_ROOT is denied.
This is an accident guard, not a security boundary.
A payload that does not parse is denied when its raw text names `--no-verify` or `hooksPath` together with a
path under ~/code. A git directory that cannot be resolved statically (a `$` expansion) counts as the stronghold.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import push_gate_cmd  # noqa: E402

STRONGHOLD_ORIGIN = re.compile(r"[:/]OWNER/stronghold(\.git)?/?$")
ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
READ_FLAGS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
WRITE_FLAGS = {"--unset", "--unset-all", "--add", "--replace-all"}
FLAGS_WITH_OPERAND = {"-f", "--file", "--blob", "--type", "-t", "--default", "--comment"}
NEW_VERBS = {"get", "set", "unset", "list", "edit", "remove-section", "rename-section"}
NO_VERIFY = "--no-verify"
HOOKS_KEY = "core.hookspath"
INDIRECT_KEYS = ("include.", "includeif.", "alias.")
MAX_DEPTH = 3


def is_no_verify(token: str) -> bool:
    option = token.split("=", 1)[0]
    return option.startswith("--no-v") and NO_VERIFY.startswith(option)


def config_key_names_hooks(text: str) -> bool:
    return HOOKS_KEY in text.lower().split("=", 1)[0].replace("_", "")


def git_config_verdict(args: list[str]) -> str | None:
    """A deny reason when `git config <args>` writes core.hooksPath, edits the config or removes the core
    section; None for everything else (reads included)."""
    flags: set[str] = set()
    positionals: list[str] = []
    skip = False
    for token in args:
        if skip:
            skip = False
        elif token.startswith("-") and token != "-":
            flags.add(token.split("=", 1)[0])
            if token in FLAGS_WITH_OPERAND:
                skip = True
        else:
            positionals.append(token)
    verb = positionals[0] if positionals and positionals[0] in NEW_VERBS else None
    operands = positionals[1:] if verb else positionals
    lowered = [p.lower() for p in operands]
    if verb == "edit" or flags & {"-e", "--edit"}:
        return "git config edit can rewrite core.hooksPath"
    if verb in ("remove-section", "rename-section") or flags & {"--remove-section", "--rename-section"}:
        if "core" in lowered:
            return "removing or renaming the core section would drop core.hooksPath"
        return None
    is_write = bool(flags & WRITE_FLAGS) or verb in ("set", "unset")
    indirect = any(item.startswith(INDIRECT_KEYS) for item in lowered)
    if indirect and (is_write or (verb is None and len(operands) >= 2)):
        return "writing an include/alias config key can reroute core.hooksPath or add --no-verify"
    if not any(HOOKS_KEY in item for item in lowered):
        return None
    if is_write:
        return "writing core.hooksPath is not allowed (run `make githooks`)"
    is_read = verb == "get" or bool(flags & READ_FLAGS) or (verb is None and len(operands) == 1)
    if not is_read:
        return "writing core.hooksPath is not allowed (run `make githooks`)"
    return None


def repo_dir(value: str) -> str:
    """The checkout directory a --git-dir/--work-tree value names (`<top>/.git` means `<top>`)."""
    value = push_gate_cmd.expand_home(value).rstrip("/")
    return value[: -len("/.git")] if value.endswith("/.git") else value


def git_calls(tokens: list[str], cwd: str) -> list[tuple[str, list[str], list[str]]]:
    """Every git invocation of the segment: (directory, global-option tokens, tokens from the subcommand)."""
    found = []
    for index, token in enumerate(tokens):
        if os.path.basename(token) != "git" or (index and tokens[index - 1] in ("-C", "-c", "--git-dir", "--work-tree")):
            continue
        directory, position, options = cwd, index + 1, []
        while position < len(tokens) and tokens[position].startswith("-"):
            current = tokens[position]
            options.append(current)
            if current == "-C" and position + 1 < len(tokens):
                value = push_gate_cmd.expand_home(tokens[position + 1])
                directory = value if value.startswith("/") or "$" in value else directory + "/" + value
                options.append(tokens[position + 1])
                position += 2
            elif current in ("-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--exec-path") \
                    and position + 1 < len(tokens):
                options.append(tokens[position + 1])
                if current in ("--git-dir", "--work-tree"):
                    directory = repo_dir(tokens[position + 1])
                position += 2
            elif current.startswith(("--git-dir=", "--work-tree=")):
                directory = repo_dir(current.split("=", 1)[1])
                position += 1
            else:
                position += 1
        found.append((directory, options, tokens[position:]))
    return found


def option_violation(options: list[str]) -> str | None:
    for position, option in enumerate(options):
        value = options[position + 1] if position + 1 < len(options) else ""
        if option in ("-c", "--config-env"):
            if (config_key_names_hooks(value) or "hookspath" in value.lower() or NO_VERIFY in value.lower()
                    or value.lower().startswith(INDIRECT_KEYS)):
                return "`git -c core.hooksPath=...` (or an include/alias key) would skip the stronghold pre-push rule"
        elif option.startswith("--config-env=") and config_key_names_hooks(option.split("=", 1)[1]):
            return "`git --config-env core.hooksPath=...` would skip the stronghold pre-push rule"
    return None


def call_violation(options: list[str], rest: list[str]) -> str | None:
    reason = option_violation(options)
    if reason:
        return reason
    if not rest:
        return None
    if rest[0] == "push" and any(is_no_verify(token) for token in rest[1:]):
        return "`git push --no-verify` would skip the stronghold pre-push rule"
    if rest[0] == "config":
        return git_config_verdict(rest[1:])
    return None


def env_violation(tokens: list[str]) -> str | None:
    for token in tokens:
        match = ENV_ASSIGNMENT.match(token)
        if not match:
            continue
        name, value = match.group(1), match.group(2).lower()
        if name in ("GIT_DIR", "GIT_COMMON_DIR"):
            return f"{name}= changes which repository's hooks git runs"
        if name == "GIT_CONFIG_PARAMETERS" and "hookspath" in value:
            return "GIT_CONFIG_PARAMETERS would set core.hooksPath"
        if name.startswith("GIT_CONFIG_KEY_") and "hookspath" in value.replace("_", ""):
            return f"{name}=core.hooksPath would set core.hooksPath"
    return None


def make_violation(tokens: list[str]) -> str | None:
    """`make githooks` carrying a LIVE_ROOT assignment (a make argument or an env prefix) could aim the
    sanctioned hooksPath writer at a branch's own hook, so it is refused wherever it runs."""
    if any(os.path.basename(token) == "make" for token in tokens) and any(
            token.startswith("LIVE_ROOT=") or token == "LIVE_ROOT" for token in tokens):
        if any(token == "githooks" for token in tokens):
            return "`make githooks` with LIVE_ROOT= could repoint core.hooksPath at a branch's own hook"
    return None


def in_stronghold(directory: str) -> bool:
    """True when the directory's checkout is the stronghold. An unresolvable (`$`) directory counts as one."""
    if not directory or "$" in directory or "`" in directory:
        return True
    directory = push_gate_cmd.expand_home(directory)
    if not os.path.isdir(directory):
        return False
    try:
        top = subprocess.run(["git", "-C", directory, "rev-parse", "--show-toplevel"], text=True,
                             capture_output=True, timeout=3).stdout.strip()
        if not top:
            return False
        project = os.environ.get("CLAUDE_PROJECT_DIR", "")
        if project and os.path.realpath(top) == os.path.realpath(project):
            return True
        origin = subprocess.run(["git", "-C", top, "remote", "get-url", "origin"], text=True,
                                capture_output=True, timeout=3).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return True
    return bool(STRONGHOLD_ORIGIN.search(origin))


def inner_commands(tokens: list[str]) -> list[str]:
    """Command strings nested in a segment: `bash -c '<s>'` after any wrapper (env, nohup, timeout, sudo ...),
    `eval <s>`, and any other multi-word token that mentions git (fail closed)."""
    found = []
    for index, token in enumerate(tokens):
        if os.path.basename(token) in ("bash", "sh", "zsh"):
            string = push_gate_cmd.shell_command_string(tokens[index:])
            if string:
                found.append(string)
        elif token == "eval":
            found.append(" ".join(tokens[index + 1:]))
        elif " " in token and "git" in token:
            found.append(token)
    return found


def judge_command(command: str, cwd: str, depth: int = 0) -> str | None:
    cwd_now = cwd
    segments = push_gate_cmd.tokenize(command)
    has_git = any(os.path.basename(token) == "git" for segment in segments for token in segment)
    for segment in segments:
        tokens = push_gate_cmd.strip_redirects(segment)
        if len(tokens) >= 2 and tokens[0] == "cd":
            cwd_now = push_gate_cmd.expand_home(tokens[1]) if tokens[1].startswith(("/", "~", "$")) \
                else cwd_now + "/" + tokens[1]
            continue
        if depth < MAX_DEPTH:
            for inner in inner_commands(tokens):
                reason = judge_command(inner, cwd_now, depth + 1)
                if reason:
                    return reason
        reason = make_violation(tokens)
        if reason:
            return reason
        if has_git:
            reason = env_violation(tokens)
            if reason and in_stronghold(cwd_now):
                return reason
        for directory, options, rest in git_calls(tokens, cwd_now):
            reason = call_violation(options, rest)
            if reason and in_stronghold(directory):
                return reason
    return None


def raw_violation(text: str) -> bool:
    lowered = text.lower()
    named = NO_VERIFY in lowered or "hookspath" in lowered
    code_root = os.path.join(os.environ.get("HOME", ""), "code")
    return named and ("~/code" in text or (bool(os.environ.get("HOME")) and code_root in text))


def raw_names_bypass(text: str) -> bool:
    lowered = text.lower()
    return "git" in lowered and (NO_VERIFY in lowered or "hookspath" in lowered or "live_root" in lowered)


def deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"stronghold pre-push rule: {reason}. The hook cannot be skipped or moved; "
                                    "land code through the stronghold gate and landing command.",
    }}))


def main() -> int:
    text = sys.stdin.read()
    try:
        payload = json.loads(text)
        command = payload["tool_input"]["command"]
        cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        if not isinstance(command, str) or not isinstance(cwd, str):
            raise ValueError("not a Bash payload")
    except (ValueError, KeyError, TypeError, AttributeError):
        if raw_violation(text):
            deny("the payload could not be parsed and it names --no-verify or hooksPath under ~/code")
        return 0
    try:
        reason = judge_command(command, cwd)
    except Exception as error:  # noqa: BLE001 - a guard that cannot judge must not allow (fail closed)
        print(f"stronghold-hook-bypass: judge crashed: {error!r}", file=sys.stderr)
        reason = "the command could not be judged and it names git with --no-verify or hooksPath" \
            if raw_names_bypass(command) else None
    if reason:
        deny(reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
