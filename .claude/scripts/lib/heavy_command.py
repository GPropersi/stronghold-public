#!/usr/bin/env python3
"""heavy_command.py — classify a Bash command as heavy (must go through the hostq queue) or light.

Used by hooks/block-uncapped-heavy.sh (PreToolUse): reads the hook JSON on stdin and prints a deny decision for a
heavy command, nothing for a light one. Each deny is appended to $HOSTQ_DIR/denials.jsonl (read by queue-report). Also importable (`classify(command, cwd)`) for tests and the leak watcher.

Fail closed: for the tools that run builds, tests, stacks and VMs, a subcommand or make target is heavy unless it is
known light. A new or unknown one is queued, not waved through; the remedy is cheap (a light hostq job takes no slot).

  make        a target is light only when it matches a light glob: the built-ins below, the stronghold's own list
              (for ~/code), or the repo's `Light targets` seam key (the primary clone's CLAUDE.md decides).
              No target (the default goal is `help` everywhere) and -n/-q/-p dry runs are light.
              Test/check/lint-class targets go to run-suite.sh, every other heavy target to hostq.sh run.
  docker      run/create/start/build/compose up|run|build|... are heavy; ps/logs/inspect/stop/down/... are light;
              `docker exec` and `compose exec` are heavy only when the command they run is.
  npm/pnpm/yarn/bun, go, cargo
              heavy unless the subcommand is a listed read-only one (view, ls, version, env, metadata, ...).
  runners     node --test or a *.test.*/*.spec.* file, vitest, jest, mocha, playwright, tsc, vite, eslint, pytest,
              python -m pytest|unittest|mypy, gradle(w), mvn(w), qemu-system-*, dd, qemu-img convert: heavy.
Wrappers are looked through: VAR=value, env, nice, ionice, timeout, nohup, time, stdbuf, setsid, command, exec,
sh/bash/zsh -c '<script>', uv/poetry/pipenv run, npx/pnpx/bunx/uvx/npm exec. Pipelines and lists are split and
every part is checked. Commands that queue or cap themselves pass: run-suite.sh, capped.sh, hostq.sh, push-gate.sh,
systemd-run.

Why: on 2026-12-24 bare `make web-build`, `delivery-integration-test-db` and `docker run postgres` (names and tools
the old blocklist missed) ran beside queued suites and the host livelocked for hours
(plans/stronghold/open/example-host-memory-livelock).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

STRONGHOLD = Path(__file__).resolve().parents[3]

# Light everywhere: help, listings, status, logs, teardown, worktree bookkeeping.
BUILTIN_LIGHT = (
    "help workflow-lint test-artifacts worktree-new worktree-rm worktree-ports down logs ps "
    "*-down *-stop *-status *-logs *-ls *-list *-tail *-info *-which fmt format *-format *-fmt"
).split()
# The stronghold's own Makefile (~/code): remote host tools, plans, worktrees, tunnels and the emulator (which has
# its own RAM/PSI admission gate). Its heavy targets (scripts-check, scripts-test, check-all, cloudflared-image,
# bootstrap, dev-ready, onboard, host-mint-convert: its pull-image streams a whole disk image) are deliberately absent.
STRONGHOLD_LIGHT = (
    "doctor githooks bot-verify settings facts wt-new wt-ls wt-rm wt-capacity disk-report queue-leaks queue-report host-health host-guard host-verify host-base merge-check "
    "host-cloudflared host-nginx host-nginx-site host-os-upgrade m2u-* cloudflared-drift "
    "nginx-drift cloudflared-probe tailscale tailscale-isolated clone-repos sync tunnel tunnel-stop tunnels mocks "
    "mocks-stop plans-now plans-ui plans-ui-stop emu-* plan-* chain-* scripts-history"
).split()

SUITE_TARGET = re.compile(r"^(.*-)?(test|tests|e2e|integration|check|lint)(-.*)?$")
PASSERS = {"run-suite.sh", "capped.sh", "hostq.sh", "push-gate.sh", "systemd-run"}
SHELLS = {"sh", "bash", "zsh", "dash"}
RUNNERS = {
    "vitest",
    "jest",
    "mocha",
    "playwright",
    "tsc",
    "vite",
    "eslint",
    "pytest",
    "py.test",
    "mypy",
    "tox",
    "nox",
    "gradle",
    "gradlew",
    "mvn",
    "mvnw",
    "webpack",
    "dd",
}
# The stronghold's parallel unittest runner: it spawns one subprocess per test module, so it is heavy.
PARALLEL_RUNNER = "unittest_parallel.py"
INFO_FLAGS = {"--version", "-v", "-V", "--help", "-h"}
PKG_LIGHT = {
    "view",
    "info",
    "ls",
    "list",
    "outdated",
    "config",
    "help",
    "version",
    "whoami",
    "ping",
    "root",
    "prefix",
    "bin",
    "explain",
    "why",
    "pkg",
    "search",
    "docs",
    "home",
    "repo",
    "fund",
    "owner",
    "dist-tag",
    "get",
    "set",
    "audit",
    "pack",
    "--version",
    "-v",
    "--help",
    "-h",
}
GO_LIGHT = {"version", "env", "list", "doc", "fmt", "help", "mod", "work", "clean"}
CARGO_LIGHT = {
    "version",
    "--version",
    "-V",
    "metadata",
    "tree",
    "search",
    "help",
    "locate-project",
    "pkgid",
    "fmt",
    "--help",
    "-h",
}
DOCKER_LIGHT = {
    "ps",
    "logs",
    "inspect",
    "images",
    "version",
    "info",
    "top",
    "port",
    "stats",
    "events",
    "diff",
    "history",
    "search",
    "login",
    "logout",
    "stop",
    "kill",
    "rm",
    "rmi",
    "pause",
    "unpause",
    "wait",
    "rename",
    "cp",
    "tag",
    "push",
    "pull",
    "save",
    "load",
    "network",
    "volume",
    "system",
    "context",
    "plugin",
    "manifest",
    "restart",
    "update",
    "attach",
    "commit",
    "export",
    "import",
    "--version",
    "--help",
    "-v",
}
DOCKER_HEAVY = {"run", "create", "start", "build"}
DOCKER_GROUP_LIGHT = {
    "ls",
    "list",
    "inspect",
    "rm",
    "prune",
    "du",
    "tag",
    "history",
    "pull",
    "push",
    "version",
    "logs",
    "stop",
    "kill",
    "port",
    "top",
    "stats",
    "diff",
    "wait",
    "rename",
    "pause",
    "unpause",
    "use",
    "create",
    "imagetools",
}
COMPOSE_LIGHT = {
    "ps",
    "logs",
    "ls",
    "config",
    "down",
    "stop",
    "top",
    "images",
    "port",
    "version",
    "rm",
    "kill",
    "pause",
    "unpause",
    "events",
    "cp",
    "pull",
    "push",
    "wait",
    "attach",
    "restart",
    "--version",
}
DOCKER_VALUE_FLAGS = {"-H", "--host", "--context", "-c", "--config", "-l", "--log-level"}
COMPOSE_VALUE_FLAGS = {
    "-f",
    "--file",
    "-p",
    "--project-name",
    "--project-directory",
    "--profile",
    "--env-file",
    "--ansi",
    "--progress",
    "--parallel",
}
EXEC_VALUE_FLAGS = {"-e", "--env", "-w", "--workdir", "-u", "--user", "--env-file", "--detach-keys", "--index"}
MAKE_VALUE_FLAGS = {
    "-f",
    "-I",
    "-o",
    "-W",
    "--file",
    "--makefile",
    "--include-dir",
    "--old-file",
    "--what-if",
    "-j",
    "--jobs",
    "-l",
    "--load-average",
}
MAKE_DRY = {"-n", "--just-print", "--dry-run", "--recon", "-q", "--question", "-p", "--print-data-base"}
OPERATORS = {"|", "||", "&&", ";", "&", "(", ")", ";;", "|&", "\n"}
REDIRECTS = {">", ">>", "<", "<<", "<<<", ">&", "&>", "&>>", "<&", ">|", "<>"}


@dataclass
class Verdict:
    kind: str  # suite (make test-class target), make, docker, runner
    what: str  # the offending word or command, for the message


def split_segments(command: str) -> list[list[str]]:
    """Words of each simple command in a pipeline or list; redirects and their targets dropped."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes: a rough split still sees the words
        tokens = command.split()
    segments: list[list[str]] = [[]]
    skip = False
    for tok in tokens:
        if skip:
            skip = False
            continue
        if tok in OPERATORS:
            segments.append([])
        elif tok in REDIRECTS or (tok and set(tok) <= set("<>&|") and tok not in OPERATORS):
            if segments[-1] and segments[-1][-1].isdigit():  # the fd of `2>&1`
                segments[-1].pop()
            skip = True
        else:
            segments[-1].append(tok)
    return [s for s in segments if s]


def strip_wrappers(words: list[str]) -> list[str]:
    """Drop VAR=value prefixes and wrappers that just run the rest (env, nice, timeout, ...)."""
    w = list(words)
    while w:
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w[0]):
            w.pop(0)
            continue
        head = os.path.basename(w[0])
        if head in {"nohup", "time", "setsid", "command", "exec", "builtin"}:
            w.pop(0)
        elif head == "env":
            w.pop(0)
            while w and (w[0].startswith("-") or "=" in w[0]):
                flag = w.pop(0)
                if flag in {"-u", "--unset", "-C", "--chdir", "-S"} and w:
                    w.pop(0)
        elif head in {"nice", "ionice", "stdbuf", "timeout", "chrt", "taskset"}:
            w.pop(0)
            while w and w[0].startswith("-"):
                flag = w.pop(0)
                if (
                    flag
                    in {
                        "-n",
                        "-c",
                        "-t",
                        "-p",
                        "-s",
                        "-k",
                        "--signal",
                        "--kill-after",
                        "--adjustment",
                        "--class",
                        "--classdata",
                    }
                    and w
                ):
                    w.pop(0)
            if head == "timeout" and w:
                w.pop(0)  # the duration
            if head in {"chrt", "taskset"} and w:
                w.pop(0)  # the priority / cpu mask
        else:
            break
    return w


def light_globs(make_dir: str) -> list[str]:
    """Built-in light globs plus the stronghold list or the repo's `Light targets` seam (primary clone wins)."""
    globs = list(BUILTIN_LIGHT)
    top = git(make_dir, "rev-parse", "--show-toplevel")
    if not top:
        return globs
    common = git(make_dir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    primary = Path(common).parent if common else Path(top)
    own_common = git(str(STRONGHOLD), "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and own_common and Path(common).resolve() == Path(own_common).resolve():
        return globs + STRONGHOLD_LIGHT
    if not common and primary.resolve() == STRONGHOLD:
        return globs + STRONGHOLD_LIGHT
    md = primary / "CLAUDE.md"
    if not md.is_file():
        md = Path(top) / "CLAUDE.md"
    return globs + seam_light_targets(md)


def git(where: str, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", where, *args], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def seam_light_targets(md: Path) -> list[str]:
    """The `- **Light targets:**` value in the `## Claude Config` section (outside code fences), as globs."""
    try:
        lines = md.read_text(errors="replace").splitlines()
    except OSError:
        return []
    fence = in_seam = False
    for line in lines:
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        if line.startswith("## "):
            if in_seam:
                break
            in_seam = line.strip() == "## Claude Config"
            continue
        prefix = "- **Light targets:**"
        if in_seam and line.startswith(prefix):
            value = re.sub(r"<!--.*?-->", "", line[len(prefix) :]).replace("`", " ").replace(",", " ").split()
            return [] if value == ["n/a"] else value
    return []


def classify_make(args: list[str], cwd: str) -> Verdict | None:
    make_dir = cwd
    targets: list[str] = []
    i = 0
    while i < len(args):
        word = args[i]
        if word in MAKE_DRY:
            return None
        if word in {"-C", "--directory"} and i + 1 < len(args):
            make_dir = os.path.join(make_dir, os.path.expanduser(args[i + 1]))
            i += 2
            continue
        if word.startswith("--directory="):
            make_dir = os.path.join(make_dir, os.path.expanduser(word.split("=", 1)[1]))
        elif word.startswith("-C") and len(word) > 2:
            make_dir = os.path.join(make_dir, os.path.expanduser(word[2:]))
        elif word in MAKE_VALUE_FLAGS:
            i += 1
        elif not word.startswith("-") and "=" not in word:
            targets.append(word)
        i += 1
    pending = [t for t in targets if not any(fnmatch.fnmatchcase(t, g) for g in BUILTIN_LIGHT)]
    if not pending:
        return None
    globs = light_globs(make_dir)
    for target in pending:
        if not any(fnmatch.fnmatchcase(target, g) for g in globs):
            return Verdict("suite" if SUITE_TARGET.match(target) else "make", target)
    return None


def classify_docker(args: list[str], cwd: str, depth: int) -> Verdict | None:
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] not in INFO_FLAGS:
        i += 2 if args[i] in DOCKER_VALUE_FLAGS else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1 :]
    if sub == "compose":
        return classify_compose(rest, cwd, depth)
    if sub in {"container", "image", "buildx", "builder"}:
        action = next((a for a in rest if not a.startswith("-")), "ls")
        if action == "exec":
            return classify_exec(rest[rest.index("exec") + 1 :], cwd, depth, "docker container exec")
        if action in DOCKER_HEAVY or action in {"bake"}:
            return Verdict("docker", f"docker {sub} {action}")
        if action in DOCKER_GROUP_LIGHT:
            return None
        return Verdict("docker", f"docker {sub} {action}")
    if sub == "exec":
        return classify_exec(rest, cwd, depth, "docker exec")
    if sub in DOCKER_LIGHT:
        return None
    return Verdict("docker", f"docker {sub}")


def classify_compose(args: list[str], cwd: str, depth: int) -> Verdict | None:
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] not in INFO_FLAGS:
        i += 1 if "=" in args[i] or args[i] not in COMPOSE_VALUE_FLAGS else 2
    if i >= len(args) or args[i] in INFO_FLAGS:
        return None
    sub = args[i]
    if sub == "exec":
        rest = args[i + 1 :]
        return classify_exec(rest, cwd, depth, "docker compose exec")
    if sub in COMPOSE_LIGHT:
        return None
    return Verdict("docker", f"docker compose {sub}")


def classify_exec(args: list[str], cwd: str, depth: int, label: str) -> Verdict | None:
    """`docker exec [flags] <container> <cmd...>`: heavy only when <cmd> is."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in EXEC_VALUE_FLAGS else 1
    inner = args[i + 1 :]
    if inner and classify_words(inner, cwd, depth + 1):
        return Verdict("docker", f"{label} … {' '.join(inner[:3])}")
    return None


def classify_pkg(tool: str, args: list[str], cwd: str, depth: int) -> Verdict | None:
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] not in INFO_FLAGS:
        i += 2 if args[i] in {"--prefix", "-C", "--cwd", "-w", "--workspace", "--filter", "--dir"} else 1
    if i >= len(args):
        return None
    sub = args[i]
    if sub in {"exec", "x", "dlx"}:
        return classify_npx(args[i + 1 :], cwd, depth)
    if sub in {"run", "run-script"} and not [a for a in args[i + 1 :] if not a.startswith("-")]:
        return None  # bare `npm run` lists the scripts
    if sub in PKG_LIGHT:
        return None
    return Verdict("runner", f"{tool} {sub}")


def classify_npx(args: list[str], cwd: str, depth: int) -> Verdict | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in {"-p", "--package", "--from", "--with"} else 1
    if i >= len(args):
        return None
    tool = re.sub(r"(?<=.)@[^/]*$", "", args[i]).rsplit("/", 1)[-1]
    return classify_words([tool, *args[i + 1 :]], cwd, depth + 1)


def classify_words(words: list[str], cwd: str, depth: int = 0) -> Verdict | None:
    if depth > 4:
        return None
    w = strip_wrappers(words)
    if not w:
        return None
    head = os.path.basename(w[0])
    args = w[1:]
    if head in PASSERS:
        return None
    if head in SHELLS:
        for j, arg in enumerate(args):
            if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:] and j + 1 < len(args):
                return classify(args[j + 1], cwd, depth + 1)
        return None
    if head == "make" or head == "gmake":
        return classify_make(args, cwd)
    if head == "docker":
        return classify_docker(args, cwd, depth)
    if head == "docker-compose":
        return classify_compose(args, cwd, depth)
    if head in {"npm", "pnpm", "yarn", "bun"}:
        return classify_pkg(head, args, cwd, depth)
    if head in {"npx", "pnpx", "bunx", "uvx"}:
        return classify_npx(args, cwd, depth)
    if head in {"uv", "poetry", "pipenv", "hatch", "pdm"}:
        if args and args[0] == "run":
            rest = args[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in {"--with", "--python", "-p", "--group", "--extra", "-e"} else rest[1:]
            return classify_words(rest, cwd, depth + 1) if rest else None
        return None
    if head == "go":
        rest = args[2:] if args[:1] == ["-C"] else args
        sub = next((a for a in rest if not a.startswith("-")), "")
        return None if not sub or sub in GO_LIGHT else Verdict("runner", f"go {sub}")
    if head == "cargo":
        sub = next((a for a in args if not a.startswith("+")), "")
        return None if not sub or sub in CARGO_LIGHT else Verdict("runner", f"cargo {sub}")
    if head == "node":
        if any(a == "--test" or a.startswith("--test=") for a in args) or any(
            re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", a) for a in args
        ):
            return Verdict("runner", "node --test")
        return None
    if re.match(r"^python(\d(\.\d+)?)?$", head):
        if "-m" in args:
            mod = args[args.index("-m") + 1] if args.index("-m") + 1 < len(args) else ""
            if mod in {"pytest", "unittest", "mypy", "tox", "nox"}:
                return Verdict("runner", f"python -m {mod}")
        if any(a.endswith(PARALLEL_RUNNER) for a in args if not a.startswith("-")):
            return Verdict("runner", PARALLEL_RUNNER)
        return None
    if head.endswith(PARALLEL_RUNNER):
        return Verdict("runner", PARALLEL_RUNNER)
    if head.startswith("qemu-system-"):
        return Verdict("runner", head)
    if head == "qemu-img" and args and args[0] == "convert":
        return Verdict("runner", "qemu-img convert")
    if head in RUNNERS:
        if args and all(a in INFO_FLAGS for a in args):
            return None
        return Verdict("runner", head)
    return None


def classify(command: str, cwd: str, depth: int = 0) -> Verdict | None:
    for words in split_segments(command):
        verdict = classify_words(words, cwd, depth)
        if verdict:
            return verdict
    return None


QUEUE_HOW = (
    "Queue it instead: `~/code/.claude/scripts/hostq.sh run --label <what> --weight 0 --mem-need 1G -- <the same "
    "command>` for a small job (weight 0 takes no slot and starts at once when memory allows), or `--weight 1 "
    "--mem-need <N>G` for suite-sized work; the job runs in its own unit capped at HOSTQ_MEM_MAX (5G; set "
    "HOSTQ_MEM_MAX=8G before it for more). A sandbox-safe command with no docker can use "
    "`~/code/.claude/scripts/capped.sh --mem <N> -- <cmd>` (queues itself; <= 1G is light). Redirect output to "
    "/tmp/claude/<unique>.txt."
)
WHY = (
    "Every heavy command goes through the host-wide hostq queue: on 2026-12-24 unqueued builds, tests and containers "
    "beside queued suites livelocked the host for hours."
)


def reason(v: Verdict) -> str:
    if v.kind == "suite":
        return (
            f"Bare `make {v.what}` blocked: test/check/lint targets run through the queue. {WHY} Use "
            f"`~/code/.claude/scripts/run-suite.sh <dir> {v.what} [VAR=value ...]` (dir = the checkout, e.g. the "
            "worktree; compact summary, full output kept on failure). If run-suite refuses the target: "
            f"{QUEUE_HOW} A genuinely light target (a list, status or remote trigger) belongs in the `Light targets` "
            "key of the repo's Claude Config (primary clone CLAUDE.md)."
        )
    if v.kind == "make":
        return (
            f"Bare `make {v.what}` blocked: make targets are heavy unless listed light (fail closed). {WHY} "
            f"{QUEUE_HOW} If `{v.what}` is genuinely light (a list, status, remote call or teardown), add it to the "
            "`Light targets` key of the repo's Claude Config (primary clone CLAUDE.md), or for the stronghold to "
            "STRONGHOLD_LIGHT in .claude/scripts/lib/heavy_command.py."
        )
    if v.kind == "docker":
        return f"Bare `{v.what}` blocked: it starts containers or builds images outside the queue. {WHY} {QUEUE_HOW}"
    return (
        f"Bare `{v.what}` blocked: a build, test runner or VM run outside the queue and without a memory cap (a "
        f"runaway assert diff once filled the host; --max-old-space-size does not cap that). {WHY} Run it capped "
        "and queued: `~/code/.claude/scripts/capped.sh --mem 2G -- <the same command>`, or for repo suites `make` "
        f"via run-suite.sh. {QUEUE_HOW} Never assert on DOM nodes directly in tests (compare short strings or lengths)."
    )


def hook_main() -> int:
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
        command = (data.get("tool_input") or {}).get("command") or ""
        cwd = data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    except (ValueError, AttributeError):
        return 0
    if not command:
        return 0
    try:
        verdict = classify(command, cwd)
    except Exception as exc:  # noqa: BLE001 - never brick every Bash call on a classifier bug
        if re.search(r"\b(make|docker|test|build|vitest|pytest|go|npm|pnpm|yarn|cargo|qemu)\b", command):
            verdict = Verdict("runner", f"command (classifier error: {exc})")
        else:
            return 0
    if verdict:
        log_denial(verdict, command, cwd, data.get("session_id") or "")
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason(verdict),
                    }
                }
            )
        )
    return 0


def log_denial(verdict: Verdict, command: str, cwd: str, session: str) -> None:
    """One JSONL line per deny in $HOSTQ_DIR/denials.jsonl, so queue-report can tell whether the hook gets in the
    way (which targets, how often). A logging failure never changes the decision."""
    now = time.time()
    path = Path(os.environ.get("HOSTQ_DIR") or Path.home() / ".local/state/hostq") / "denials.jsonl"
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "epoch": int(now),
        "kind": verdict.kind,
        "what": verdict.what,
        "cwd": cwd,
        "session": session[:8],
        "command": command[:300],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            path.replace(path.with_name(path.name + ".1"))
        with path.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def audit_main(paths: list[str]) -> int:
    """Replay the Bash commands of Claude transcripts (JSONL) through the classifier: counts per verdict, to tune
    the light lists before a rule change blocks real work. Usage: heavy_command.py audit <transcript.jsonl> ..."""
    counts: dict[str, int] = {}
    total = 0
    for path in paths:
        try:
            lines = Path(path).read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"Bash"' not in line:
                continue
            try:
                msg = json.loads(line).get("message") or {}
            except ValueError:
                continue
            content = msg.get("content") if isinstance(msg, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") != "Bash":
                    continue
                command = (block.get("input") or {}).get("command") or ""
                total += 1
                verdict = classify(command, json.loads(line).get("cwd") or str(STRONGHOLD))
                if verdict:
                    key = f"{verdict.kind}\t{verdict.what}"
                    counts[key] = counts.get(key, 0) + 1
    print(f"commands {total}  denied {sum(counts.values())}")
    for key, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"{n}\t{key}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["audit"]:
        sys.exit(audit_main(sys.argv[2:]))
    sys.exit(hook_main())
