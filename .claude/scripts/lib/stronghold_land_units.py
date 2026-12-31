#!/usr/bin/env python3
"""Which long-running systemd units must restart after a landing (stdlib only). A unit file under
misc/systemd/*.service or misc/systemd/user/*.service of the landed tree counts when it is not `Type=oneshot`
(a oneshot runs the new code on its next start anyway) and its ExecStart script, or a file that script
imports or calls (found by name next to it, in lib/ or in .claude/scripts{,/lib}), is among the changed paths,
or the unit file itself changed. User units restart with `systemctl --user try-restart` (only when running);
system units are never restarted here: the exact command is printed for the user."""

from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

UNIT_DIRS = ("misc/systemd/", "misc/systemd/user/")
SCRIPT_DIRS = (".claude/scripts", ".claude/scripts/lib")
FILE_TOKEN = re.compile(r"[A-Za-z0-9_.-]+\.(?:py|sh)\b")
EXEC_PREFIX = "-@:+!"


@dataclass
class UnitAction:
    unit: str
    user: bool
    reload: bool  # the unit file itself changed: daemon-reload first

    def command(self, systemctl: str = "systemctl") -> list[str]:
        return [systemctl, "--user", "try-restart", self.unit] if self.user else \
            ["sudo", "systemctl", "try-restart", self.unit]


def git_text(root: Path, *args: str) -> str | None:
    result = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root, capture_output=True, text=True,
                            timeout=30)
    return result.stdout if result.returncode == 0 else None


def repo_relative(token: str) -> str | None:
    """`%h/code/x`, `/home/u/code/x` or `$HOME/code/x` as `x`, else None."""
    text = token.replace("%h", str(Path.home())).replace("$HOME", str(Path.home()))
    home_code = str(Path.home() / "code") + "/"
    if text.startswith(home_code):
        return text[len(home_code):]
    marker = "/code/"
    if text.startswith("/home/") and marker in text:
        return text.split(marker, 1)[1]
    return None


def exec_start_files(text: str, tree: set[str]) -> set[str]:
    found = set()
    for line in text.splitlines():
        if not line.startswith("ExecStart="):
            continue
        body = line.split("=", 1)[1].lstrip(EXEC_PREFIX)
        try:
            tokens = shlex.split(body)
        except ValueError:
            tokens = body.split()
        for token in tokens:
            relative = repo_relative(token)
            if relative and relative in tree:
                found.add(relative)
    return found


def referenced(path: str, text: str, tree: set[str]) -> set[str]:
    """Files of the tree the script `path` imports (python) or names (any .py/.sh word) next to it or in lib/."""
    names = set(FILE_TOKEN.findall(text))
    if path.endswith(".py"):
        try:
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Import):
                    names.update(f"{alias.name.split('.')[0]}.py" for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    names.add(f"{node.module.split('.')[0]}.py")
        except (SyntaxError, ValueError):
            pass
    folder = os.path.dirname(path)
    found = set()
    for name in names:
        for candidate_dir in (folder, f"{folder}/lib", *SCRIPT_DIRS):
            candidate = f"{candidate_dir}/{name}".lstrip("/")
            if candidate in tree and candidate != path:
                found.add(candidate)
                break
    return found


def closure(root: Path, sha: str, start: set[str], tree: set[str]) -> set[str]:
    seen, queue = set(), sorted(start)
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        text = git_text(root, "show", f"{sha}:{path}")
        if text is None:
            continue
        queue.extend(sorted(referenced(path, text, tree) - seen))
    return seen


def plan_restarts(root: Path, sha: str, changed: list[str]) -> list[UnitAction]:
    """The unit actions a landing of `sha` that changed `changed` calls for (empty when none applies)."""
    listing = git_text(root, "ls-tree", "-r", "--name-only", sha)
    if listing is None:
        return []
    tree = set(listing.splitlines())
    changed_set = set(changed)
    actions = []
    for path in sorted(tree):
        folder, name = os.path.dirname(path) + "/", os.path.basename(path)
        if folder not in UNIT_DIRS or not name.endswith(".service"):
            continue
        text = git_text(root, "show", f"{sha}:{path}") or ""
        if re.search(r"^Type=oneshot\s*$", text, re.MULTILINE):
            continue
        files = closure(root, sha, exec_start_files(text, tree), tree)
        if path in changed_set or files & changed_set:
            user = "--user" in text or folder.endswith("/user/") or "default.target" in text
            actions.append(UnitAction(name, user, reload=path in changed_set))
    return actions
