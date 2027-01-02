#!/usr/bin/env python3
"""Core of stage-result.sh: the result record a workflow stage ends with, and its validator (stdlib only).

    stage_result.py write --stage S --result R --plan <repo>/<plan> [...]   (see stage-result.sh --help)
    stage_result.py check <repo>/<plan> --stage S [--session ID] [--after EPOCH] [--json]

`write` checks each claim against real evidence (plan file, worktree, push-gate result, PR head, split manifest,
screenshots) and downgrades a claim that fails to `blocked` (exit 7). `check` loads the newest record of a stage,
refuses anything missing, malformed, stale or not a continuing result. Records are machine-local JSON files
(schema 1, mode 0600, never edited) under <state>/results/<repo>/<plan>/<epoch>-<stage>-<record-id>.json.

Test seams, honored only with STAGE_CHAIN_TEST=1 and a scratch STAGE_CHAIN_STATE_DIR (see test_mode): STAGE_CHAIN_STATE_DIR, STAGE_CHAIN_NOW, STAGE_RESULT_GH.
Always honored (existing seams): STRONGHOLD_DIR, PLANS_DIR.

Exit write: 0 written | 2 usage | 4 plan not found | 6 write failure | 7 written but downgraded to blocked
Exit check: 0 valid and current | 1 valid but not a continuing result | 3 stale | 4 missing | 5 malformed
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = LIB_DIR.parent
sys.path.insert(0, str(LIB_DIR))

import plan_parse  # noqa: E402
import stronghold_landed  # noqa: E402
import stronghold_paths  # noqa: E402
import wf_lint_base as base  # noqa: E402

SCHEMA = 1
MAX_RECORD_BYTES = 64 * 1024
MAX_REASON = 300
MAX_SIGNATURE = 200
CMD_TIMEOUT = 30  # two calls (wt-resolve.sh, git) must fit the watcher's 90 s tick budget
SECRET_RE = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|(?i:bearer|token|password|secret|authorization)[=: ]+\S+"
)

ALLOWED = {
    "plan-creator": ("ready", "needs-user", "blocked"),
    # Recorded by /master-plan-creator only; not a stage a chain can launch (stage_chain.KNOWN_STAGES omits it).
    "master-plan-creator": ("ready", "blocked"),
    "plan-reviewer": ("ready", "needs-user", "blocked"),
    "run-plan": ("ready", "needs-user", "blocked"),
    # `ready` is the stronghold landing result only (no PR exists): the writer and `load_record` refuse it elsewhere.
    "git-push": ("pr-opened", "split-handoff", "ready", "needs-user", "blocked"),
    "split-pr": ("waiting-merge", "split-complete", "needs-user", "blocked"),
    "pr-review-fixer": ("pr-opened", "needs-user", "blocked"),
    "after-merge": ("ready", "needs-user", "blocked"),
}
STAGES = tuple(ALLOWED)
RESULTS = ("ready", "needs-user", "blocked", "pr-opened", "split-handoff", "waiting-merge", "split-complete")
CONTINUING = ("ready", "pr-opened", "split-handoff", "waiting-merge", "split-complete")
UI_VALUES = ("yes", "no", "unsure")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
GATE_PASS = ("pass", "na")
# A fixer's needs-user record that says the PR changed under it and nothing is left to fix (a check turned green or
# checks are running again): the watcher goes back to polling instead of stopping the chain. Writer-validated.
NOTHING_TO_FIX = "nothing-to-fix"

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A literal copy lives in stage_chain.py (the machine imports no local module); test_stage_result pins the equality.
SAFE_ARG = re.compile(r"^(?!.*(?:^|/)\.{1,2}(?:/|$))[A-Za-z0-9][A-Za-z0-9._/-]*\Z")  # a repo folder or branch for a command line; no `.`/`..` segment
FILE_RE = re.compile(r"^(\d+)-([a-z-]+)-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
FILE_BULLET_RE = re.compile(r"^- `([^`]+)`\s*$")

TOP_TYPES = {
    "schema": int, "record_id": str, "written_at": int, "stage": str, "result": str, "reason": str,
    "repo": str, "repo_dir": str, "plan": str, "plan_sha256": (str, type(None)), "branch": (str, type(None)),
    "head": (str, type(None)), "session_id": str, "open_items": int, "evidence": dict,
}
EVIDENCE_TYPES = {
    "github_issue": (int, str, type(None)), "outcome": str, "passes": int, "user_accepted": bool,
    "ui_change": str, "ui_reason": str, "screenshots": str, "pr": int, "part": str, "handoff": str,
    "wait": str, "round": int, "rerun_of": str, "signature": str, "final_review": str, "ui_approved": bool,
    "question": str, "done_items": int, "left_items": int, "checked_at": str, "boxes_sha": str, "retry": str,
    "landed_sha": str, "clears": str, "repair": str, "asked": str, "cause": str, "main_sha": str,
    "main_run": int,
}
# Causes a blocked record may name when the block can clear by itself; the chain re-checks only those.
RETRY_CAUSES = ("outside-check", "low-memory", "lock-busy")
# Who can clear a blocked/needs-user stop, and which repair the chain may run when Claude can. A literal copy lives in
# stage_chain.py (a test pins the equality). A missing or unknown `clears` reads as the user.
CLEARS_VALUES = ("user", "claude")
REPAIRS = ("finish-own-work", "rerun-stage", "push-again")
ASKED_VALUES = ("declined", "dismissed", "unanswered")
STOP_CAUSES = ("merge-conflict", "chain-check")  # a git-push needs-user stop the chain may answer with a fresh push
# The one cause a refusal note carries, and the session ids that may name its file.
REFUSAL_CAUSE = "own-work-left"
SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# The stages each repair may be named by.
REPAIR_STAGES = {
    "finish-own-work": ("plan-creator", "plan-reviewer", "run-plan", "git-push", "split-pr"),  # = RETRY_STAGES in stage_chain.py
    "rerun-stage": ("run-plan", "git-push", "split-pr"),
    "push-again": ("split-pr",),
}
# Prefixes of the downgrade problems that the same session can fix by finishing its own work. Anything else (a review
# pass cap the user did not accept, a PR in the wrong state, a moved branch) adds neither `clears` nor `repair`.
CLAUDE_FIXABLE = (
    "plan-status.sh --verify exited",
    "ticked gap or bad marker",
    "plan is not `finished: true`",
    "the final review ",
    "checkout is not clean",
    "ui_change is ",
    "ui_reason must be",
    "ui_change must be",
    "screenshots ",
    "open items remain",
)
MAX_QUESTION = 1500
BOXES_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


UI_FIELDS = ("ui_change", "ui_reason", "screenshots")
# The evidence a continuing record must carry, from the plan's field table; the writer checks its own record
# against it and `check` treats a record without it as malformed. Keys are (stage, result).
REQUIRED_EVIDENCE = {
    ("plan-creator", "ready"): ("github_issue",),
    ("master-plan-creator", "ready"): ("github_issue",),
    ("plan-reviewer", "ready"): ("outcome", "passes", "user_accepted"),
    ("run-plan", "ready"): ("ui_change", "ui_reason"),
    ("git-push", "pr-opened"): ("pr", *UI_FIELDS),
    ("git-push", "split-handoff"): ("handoff",),
    ("git-push", "ready"): ("landed_sha",),  # stronghold only: the commit `stronghold-land.sh` put on main
    ("split-pr", "waiting-merge"): ("pr", "part", *UI_FIELDS),
    ("pr-review-fixer", "pr-opened"): ("pr", "round", *UI_FIELDS),  # a rerun-only record: pr, round, rerun_of
    # Both after-merge results are enforced here AND in evaluate(): cmd_write runs evidence_gaps only for CONTINUING
    # results, and a needs-user record lacking them would otherwise be written and then read back as Malformed.
    ("after-merge", "ready"): ("pr", "checked_at"),
    ("after-merge", "needs-user"): ("pr", "checked_at"),
}
# A branchless stronghold plan has no /git-push after it, so its run-plan record carries what that stage would have
# checked. A stronghold plan with a `branch:` follows the sub-repo rule (`/git-push` reviews and lands it).
STRONGHOLD_RUN_EVIDENCE = (*UI_FIELDS, "final_review")
# Continuing results that name a pushed commit: `head` must be a commit id (and `branch` set off stronghold).
HEAD_BOUND = (("git-push", "pr-opened"), ("git-push", "split-handoff"), ("git-push", "ready"),
              ("split-pr", "waiting-merge"), ("pr-review-fixer", "pr-opened"))
# Results that rest on a PR having been UI-checked, which a rerun-only record may inherit.
UI_BASIS_RESULTS = ("pr-opened", "waiting-merge")
# A part PR that is waiting for its merge is still waiting when the merge already happened: the record stays valid.
WAITING_ROW_STATUSES = ("pushed", "merged")


class Usage(Exception):
    """A bad command line (exit 2)."""


class Ambiguous(Exception):
    """Two plan files share one basename in one lifecycle directory (exit 4)."""


class Malformed(Exception):
    """A record file that cannot be trusted (check exit 5)."""


# ----------------------------------------------------------------------------- environment

def real_state_dir() -> Path:
    return Path.home() / ".local" / "state" / "stage-chain"


def test_mode() -> bool:
    """The test seams are on only with STAGE_CHAIN_TEST=1 AND a scratch state dir (STAGE_CHAIN_STATE_DIR): absolute,
    and neither the real state dir nor inside it (symlinks resolved). A flag set by accident on a real run therefore
    cannot bypass capacity, the clock or any other check; a test that sets the flag also sets its own state dir."""
    if os.environ.get("STAGE_CHAIN_TEST") != "1":
        return False
    value = os.environ.get("STAGE_CHAIN_STATE_DIR", "")
    if not value or not os.path.isabs(value):
        return False
    try:
        chosen, real = Path(value).resolve(), real_state_dir().resolve()
    except (OSError, RuntimeError):
        return False
    return chosen != real and real not in chosen.parents and chosen not in real.parents


def seam_env(name: str) -> str | None:
    return os.environ.get(name) if test_mode() else None


def now() -> int:
    value = seam_env("STAGE_CHAIN_NOW")
    return int(value) if value and value.isdigit() else int(time.time())


def state_dir() -> Path:
    value = seam_env("STAGE_CHAIN_STATE_DIR")
    return Path(value) if value else real_state_dir()


def stronghold_root() -> Path:
    return Path(os.environ.get("STRONGHOLD_DIR") or LIB_DIR.parents[2])


def resolve_repo_dir(repo_dir: str) -> Path | None:
    """The folder a `<repo-dir>` argument names: the stronghold root for `stronghold`, else the sub-repo under it. None
    when the argument is not a plain `SAFE_ARG` name (every script reads `<repo-dir>` through this one rule)."""
    if not SAFE_ARG.match(repo_dir):
        return None
    return stronghold_root() if repo_dir == "stronghold" else stronghold_root() / repo_dir


def plans_dir() -> Path:
    return Path(os.environ.get("PLANS_DIR") or stronghold_root() / "plans")


def cmd_timeout() -> float:
    """Seconds one external call may take; STAGE_CHAIN_TIMEOUT_TENTHS (test seam) overrides it."""
    value = seam_env("STAGE_CHAIN_TIMEOUT_TENTHS")
    return int(value) / 10 if value and value.isdigit() and int(value) > 0 else float(CMD_TIMEOUT)


SYNC_ENV_SHARES = (
    ("STRONGHOLD_SYNC_LOCK_WAIT", 0.05),
    ("PLAN_ACTIVITY_SYNC_TIMEOUT", 0.25),
    ("STRONGHOLD_SYNC_FETCH_TIMEOUT", 0.15),
    ("STRONGHOLD_SYNC_PUSH_TIMEOUT", 0.25),
)  # their sum is 0.7 of the caller's timeout, leaving room for the local lint and git work


def sync_env(timeout: float) -> dict[str, str]:
    """The environment for a programmatic `stronghold-sync.sh` call that must finish inside `timeout` seconds:
    a short lock wait plus the reconcile, fetch and push bounds, whose sum stays below `timeout`."""
    return {**os.environ, **{name: f"{max(0.1, timeout * share):g}" for name, share in SYNC_ENV_SHARES}}


def mask(text: str) -> str:
    """Hide anything that looks like a credential before it reaches a log or a reason."""
    return SECRET_RE.sub("***", text)


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"{stamp} stage-result: {message}", file=sys.stderr)


def run_full(cmd: list[str], cwd: Path | None = None, timeout: float | None = None) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of one external call with a timeout; 127 when it cannot run, 124 on
    timeout. Logs one stderr line per call: command start, rc, duration, and the masked error text."""
    limit = min(cmd_timeout(), timeout) if timeout else cmd_timeout()
    started = time.monotonic()
    try:
        result = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=False, timeout=limit)
        rc, out, err = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"timed out after {limit:g}s"
    except OSError as exc:
        rc, out, err = 127, "", f"cannot run: {exc}"
    detail = f" err={mask(err.strip())[:200]!r}" if rc != 0 and err.strip() else ""
    log(f"call {mask(' '.join(cmd[:3]))} rc={rc} dur={time.monotonic() - started:.2f}s{detail}")
    return rc, out, err


def run(cmd: list[str], cwd: Path | None = None, timeout: float | None = None) -> tuple[int, str]:
    """(returncode, stdout) of one logged external call; see run_full."""
    rc, out, _ = run_full(cmd, cwd, timeout)
    return rc, out


def git(cwd: Path, *args: str, timeout: float | None = None) -> tuple[int, str]:
    rc, out = run(["git", "-C", str(cwd), *args], timeout=timeout)
    return rc, out.strip()


# ----------------------------------------------------------------------------- plan and repo lookup

def split_plan_arg(value: str) -> tuple[str, str]:
    repo, _, name = value.partition("/")
    if name.endswith(".md"):
        name = name[:-3]
    if not NAME_RE.match(repo) or not NAME_RE.match(name):
        raise Usage(f"--plan must be <repo>/<plan-name>, got {value!r}")
    return repo, name


def find_plan(bucket: str, name: str) -> Path | None:
    """open/ wins over completed/, like plan-status.sh."""
    for state in ("open", "completed"):
        matches = sorted((plans_dir() / bucket / state).glob(f"*/{name}.md"))
        if len(matches) > 1:
            raise Ambiguous(f"{len(matches)} plans named {name} under {bucket}/{state}/")
        if matches:
            return matches[0]
    return None


def plan_branch(plan_path: Path | None) -> str | None:
    """The plan's frontmatter `branch:` (None when absent or the plan cannot be read)."""
    if plan_path is None:
        return None
    try:
        return (plan_parse.parse_plan(plan_path).frontmatter.get("branch") or "").strip() or None
    except OSError:
        return None


def find_repo_dir(bucket: str, plan_path: Path | None = None) -> tuple[str, Path] | None:
    """(repo_dir field, primary checkout). `stronghold` is `~/code` (named `stronghold` for a plan with a `branch:`,
    like a sub-repo's directory, so `/git-push stronghold:<branch>` is a valid command); others by their `Plans bucket`
    seam key."""
    root = stronghold_root()
    if bucket == "stronghold":
        return ("stronghold" if plan_branch(plan_path) else "~/code"), root
    try:
        children = sorted(child for child in root.iterdir() if (child / "CLAUDE.md").is_file())
    except OSError:
        return None
    for child in children:
        if base.Seam(child / "CLAUDE.md").token("Plans bucket") == bucket:
            return child.name, child
    return None


def plan_body_sha(path: Path) -> str | None:
    """sha256 of the plan below its frontmatter (scripts edit `pr_done:` and similar there)."""
    try:
        lines = path.read_bytes().splitlines(keepends=True)
    except OSError:
        return None
    body = lines
    if lines and lines[0].rstrip() == b"---":
        for index in range(1, len(lines)):
            if lines[index].rstrip() == b"---":
                body = lines[index + 1:]
                break
    return hashlib.sha256(b"".join(body)).hexdigest()


class Binding:
    """What a record binds to: branch, head and checkout, resolved from the plan, wt-resolve.sh and git."""

    def __init__(self, bucket: str, repo_dir: str, repo_path: Path, plan_path: Path) -> None:
        self.bucket = bucket
        self.repo_dir = repo_dir
        self.repo_path = repo_path
        self.plan_path = plan_path
        self.doc = plan_parse.parse_plan(plan_path)
        self.branch: str | None = None
        self.head: str | None = None
        self.worktree: Path | None = None
        self.problems: list[str] = []
        self.landed: dict | None = None  # the landing record of a stronghold branch plan whose worktree is gone
        self.branch = (self.doc.frontmatter.get("branch") or "").strip() or None
        if bucket == "stronghold" and self.branch is None:
            self.worktree = repo_path
            rc, out = git(repo_path, "rev-parse", "main")
            self.head = out if rc == 0 and out else None
            if self.head is None:
                self.problems.append(f"cannot read main (git rc {rc})")
            return
        if self.branch is None:
            return
        # A stronghold plan with a `branch:` resolves like a sub-repo's (repo name `stronghold`; its primary clone is ~/code)
        repo_name = "stronghold" if bucket == "stronghold" else repo_path.name
        rc, out, err = run_full([str(SCRIPTS_DIR / "wt-resolve.sh"), repo_name, "--plan", str(plan_path)])
        # wt-resolve.sh reads STRONGHOLD_DIR from the environment; it is inherited by run_full().
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self.problems.append(f"wt-resolve.sh gave no result (rc {rc}): {mask(err.strip())[:100]}")
        else:
            if rc != 0:
                self.problems.append(f"wt-resolve.sh exited {rc}")
            worktree = data.get("worktree_abs")
            if isinstance(worktree, str) and worktree and data.get("kind") != "none":
                self.worktree = Path(worktree)
                rc, out = git(self.worktree, "rev-parse", "HEAD")
                self.head = out if rc == 0 and out else None
                if self.head is None:
                    self.problems.append(f"cannot read the branch commit (git rc {rc})")
        if bucket == "stronghold" and self.worktree is None:
            # `make wt-rm` after the landing: the landing record, which names this branch and this plan, stands in
            landing = stronghold_landed.landing_for(repo_path, self.branch, f"{bucket}/{plan_path.stem}")
            if landing is not None and SHA_RE.match(str(landing.get("sha", ""))):
                self.landed, self.head = landing, str(landing["sha"])
                self.problems.clear()


# ----------------------------------------------------------------------------- split manifest

def read_manifest(plan_path: Path) -> list[dict] | None:
    """Rows of <plan-dir>/split/split-manifest.md (lowercase column names); None when there is no manifest."""
    path = plan_path.parent / "split" / "split-manifest.md"
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    header: list[str] | None = None
    rows: list[dict] = []
    for line in lines:
        if not line.lstrip().startswith("|"):
            if header is not None and rows:
                break
            continue
        cells = [cell.strip().strip("`").strip() for cell in line.strip().strip("|").split("|")]
        if header is None:
            if cells and cells[0].lower() == "part":
                header = [cell.lower() for cell in cells]
            continue
        if not "".join(cells).strip("-: "):
            continue
        rows.append(dict(zip(header, cells)))
    return rows if header is not None else None


def manifest_closed(text: str) -> bool:
    """True when the manifest text carries a `## Closing block` heading after its table (the split session closed it)."""
    seen_table = False
    for line in text.splitlines():
        if line.lstrip().startswith("|"):
            seen_table = True
        elif seen_table and re.match(r"^#{2,}\s+closing block\b", line.strip(), re.IGNORECASE):
            return True
    return False


def all_merged(rows: list[dict]) -> bool:
    """True when there is at least one row and every row's status is merged."""
    return bool(rows) and all(row.get("status") == "merged" for row in rows)


def manifest_is_closed(plan_path: Path) -> bool:
    try:
        return manifest_closed((plan_path.parent / "split" / "split-manifest.md").read_text())
    except (OSError, UnicodeDecodeError):
        return False


def pr_number(cell: object) -> int | None:
    """The PR a manifest `PR#` cell starts with (`12`, `#12`, `[#12](url)`, `#12 (issue #10)`), None for anything else."""
    found = re.match(r"\s*\[?#?([0-9]+)\b", str(cell or ""))
    return int(found.group(1)) if found else None


def row_for_pr(rows: list[dict] | None, pr: int | None) -> dict | None:
    if rows is None or pr is None:
        return None
    return next((row for row in rows if pr_number(row.get("pr#")) == pr), None)


def row_for_part(rows: list[dict] | None, part: str | None) -> dict | None:
    if rows is None or not part:
        return None
    return next((row for row in rows if row.get("part") == part), None)


# ----------------------------------------------------------------------------- external evidence

def gate_status(repo_path: Path, sha: str) -> str | None:
    rc, common = git(repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc != 0 or not common:
        return None
    try:
        data = json.loads((Path(common) / "push-gate" / f"{sha}.json").read_text())
    except (OSError, ValueError):
        return None
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) else None


def gh_command() -> str:
    return seam_env("STAGE_RESULT_GH") or str(SCRIPTS_DIR / "gh-bot.sh")


def pr_view(repo_path: Path, pr: int) -> tuple[dict | None, str]:
    """({head, branch, state} of PR `pr`, "") or (None, why it cannot be read)."""
    rc, out, err = run_full([gh_command(), "pr", "view", str(pr), "--json", "headRefOid,headRefName,state", "--jq",
                             '[.headRefOid,.headRefName,.state]|join(" ")'], repo_path)
    if rc != 0:
        return None, f"gh exited {rc}: {mask(err.strip())[:100]}"
    parts = out.strip().split(" ")
    if len(parts) != 3 or not SHA_RE.match(parts[0]) or not parts[1] or not parts[2]:
        return None, "gh gave an unreadable answer"
    return {"head": parts[0], "branch": parts[1], "state": parts[2]}, ""


def pr_state_problems(info: dict, expected_branch: str | None, *, merged_ok: bool = False) -> list[str]:
    """The PR must be open and, when the branch is known, be that branch's PR. `merged_ok` also takes a merged one: the
    user may merge before the session has written its record, and the watcher reads the PR itself afterwards."""
    problems: list[str] = []
    if info["state"] != "OPEN" and not (merged_ok and info["state"] == "MERGED"):
        problems.append(f"the PR is {info['state']}, not OPEN")
    if expected_branch and info["branch"] != expected_branch:
        problems.append(f"the PR belongs to branch {info['branch']}, not {expected_branch}")
    return problems


def open_pr_count(repo_path: Path, branch: str) -> int | None:
    rc, out = run([gh_command(), "pr", "list", "--head", branch, "--state", "open", "--json", "number",
                   "--jq", "length"], repo_path)
    text = out.strip()
    return int(text) if rc == 0 and text.isdigit() else None


def head_commit_time(repo_path: Path, head: str) -> int | None:
    rc, out = git(repo_path, "log", "-1", "--format=%ct", head)
    return int(out) if rc == 0 and out.isdigit() else None


def fresh_screenshots(plan_dir: Path, since: int) -> bool:
    """True when an image under <plan-dir>/screenshots/ is at least as new as the head commit."""
    root = plan_dir / "screenshots"
    for path in root.rglob("*"):
        if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file() and not path.is_symlink():
            try:
                if path.stat().st_mtime >= since:
                    return True
            except OSError:
                continue
    return False


# ----------------------------------------------------------------------------- record file I/O

def results_dir(bucket: str, name: str) -> Path:
    return state_dir() / "results" / bucket / name


def load_record(path: Path, bucket: str, name: str, now_epoch: int) -> dict:
    """Read and strictly validate one record file; raises Malformed."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise Malformed(f"{path.name}: cannot stat: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise Malformed(f"{path.name}: not a regular file (symlinks are refused)")
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Malformed(f"{path.name}: not owned by this user or writable by others")
    try:
        parent = path.parent.lstat()
    except OSError as exc:
        raise Malformed(f"{path.name}: cannot stat its directory: {exc}") from exc
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise Malformed(f"{path.name}: its directory is not owned by this user or is writable by others")
    if info.st_size == 0:
        raise Malformed(f"{path.name}: empty")
    if info.st_size > MAX_RECORD_BYTES:
        raise Malformed(f"{path.name}: larger than {MAX_RECORD_BYTES} bytes")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise Malformed(f"{path.name}: unreadable or truncated: {exc}") from exc
    if not isinstance(data, dict):
        raise Malformed(f"{path.name}: not a JSON object")
    unknown = sorted(set(data) - set(TOP_TYPES))
    if unknown:
        raise Malformed(f"{path.name}: unknown fields {unknown}")
    for key, kind in TOP_TYPES.items():
        if key not in data:
            raise Malformed(f"{path.name}: missing field {key}")
        value = data[key]
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is int):
            raise Malformed(f"{path.name}: field {key} has the wrong type")
    if data["schema"] != SCHEMA:
        raise Malformed(f"{path.name}: schema {data['schema']!r} is not {SCHEMA}")
    if data["stage"] not in STAGES or data["result"] not in ALLOWED[data["stage"]]:
        raise Malformed(f"{path.name}: unknown stage/result {data['stage']!r}/{data['result']!r}")
    if data["written_at"] > now_epoch:
        raise Malformed(f"{path.name}: written_at is in the future")
    if data["open_items"] < 0:
        raise Malformed(f"{path.name}: negative open_items")
    reason = data["reason"]
    if len(reason) > MAX_REASON or "\n" in reason or "\r" in reason:
        raise Malformed(f"{path.name}: reason is not one line of at most {MAX_REASON} characters")
    if data["result"] != "ready" and not reason.strip():
        raise Malformed(f"{path.name}: reason is required unless the result is ready")
    if data["repo"] != bucket or data["plan"] != name:
        raise Malformed(f"{path.name}: belongs to {data['repo']}/{data['plan']}")
    for key, value in data["evidence"].items():
        kind = EVIDENCE_TYPES.get(key)
        if kind is None:
            raise Malformed(f"{path.name}: unknown evidence field {key}")
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is int):
            raise Malformed(f"{path.name}: evidence field {key} has the wrong type")
    signature = data["evidence"].get("signature")
    if signature is not None and (len(signature) > MAX_SIGNATURE or "\n" in signature or "\r" in signature):
        raise Malformed(f"{path.name}: evidence.signature is not one short line")
    if "retry" in data["evidence"]:
        if data["result"] != "blocked":
            raise Malformed(f"{path.name}: evidence.retry is only allowed on a blocked record")
        if data["evidence"]["retry"] not in RETRY_CAUSES:
            raise Malformed(f"{path.name}: evidence.retry is not one of {', '.join(RETRY_CAUSES)}")
    # `clears` and `repair` are read leniently: record_owner() in stage_chain.py treats an unknown value as the user's.
    if "main_sha" in data["evidence"] and not SHA_RE.match(data["evidence"]["main_sha"]):
        raise Malformed(f"{path.name}: evidence.main_sha is not a 40-hex commit id")
    if "asked" in data["evidence"]:
        if (data["stage"], data["result"]) != ("run-plan", "needs-user"):
            raise Malformed(f"{path.name}: evidence.asked is only allowed on a run-plan needs-user record")
        if data["evidence"]["asked"] not in ASKED_VALUES:
            raise Malformed(f"{path.name}: evidence.asked is not one of {', '.join(ASKED_VALUES)}")
    if "cause" in data["evidence"]:
        if (data["stage"], data["result"]) != ("git-push", "needs-user"):
            raise Malformed(f"{path.name}: evidence.cause is only allowed on a git-push needs-user record")
        if data["evidence"]["cause"] not in STOP_CAUSES:
            raise Malformed(f"{path.name}: evidence.cause is not one of {', '.join(STOP_CAUSES)}")
    match = FILE_RE.match(path.name)
    if not match or (int(match.group(1)), match.group(2), match.group(3)) != (
        data["written_at"], data["stage"], data["record_id"]
    ):
        raise Malformed(f"{path.name}: file name does not match the record")
    gaps = evidence_gaps(data["stage"], data["result"], data["repo"], data["branch"], data["head"], data["evidence"])
    if gaps:
        raise Malformed(f"{path.name}: {'; '.join(gaps)}")
    return data


def evidence_gaps(stage: str, result: str, bucket: str, branch: str | None, head: str | None,
                  evidence: dict) -> list[str]:
    """What a record of this stage and result lacks or gets wrong in its evidence (writer and checker share it)."""
    gaps: list[str] = []
    key = (stage, result)
    required = REQUIRED_EVIDENCE.get(key, ())
    if key == ("run-plan", "ready") and bucket == "stronghold" and not branch:
        required = STRONGHOLD_RUN_EVIDENCE
        if evidence.get("final_review", "clean") != "clean":
            gaps.append("evidence.final_review is not clean")
    if key == ("pr-review-fixer", "pr-opened") and "rerun_of" in evidence:
        required = ("pr", "round", "rerun_of")  # exempt from the UI rule; basis is checked against earlier records
    if key == ("pr-review-fixer", "pr-opened") and "main_run" in evidence:
        required = ("pr", "round", "main_run")  # the red-main fix: a new branch's PR, with no UI basis to inherit
    gaps += [f"evidence.{field} is missing" for field in required if field not in evidence]
    if key in HEAD_BOUND:
        if not (isinstance(head, str) and SHA_RE.match(head)):
            gaps.append("head is not a commit id")
        if (bucket != "stronghold" or key == ("git-push", "ready")) and not branch:
            gaps.append("branch is missing")
    if key == ("git-push", "ready"):
        if bucket != "stronghold":
            gaps.append("a git-push ready record exists only for stronghold plans")
        if not SHA_RE.match(str(evidence.get("landed_sha", ""))):
            gaps.append("evidence.landed_sha is not a commit id")
    change, shots = evidence.get("ui_change"), evidence.get("screenshots")
    if change is not None and change not in UI_VALUES:
        gaps.append("evidence.ui_change is not yes, no or unsure")
    if "ui_reason" in evidence and not one_line(evidence["ui_reason"]):
        gaps.append("evidence.ui_reason is not one non-empty line")
    if shots is not None and not screenshots_valid(shots):
        gaps.append("evidence.screenshots is not captured, not-ui, missing:<reason> or reused:<where>")
    if evidence.get("ui_approved") is True and shots != "captured":
        gaps.append("evidence.ui_approved needs captured screenshots")
    if change in ("yes", "unsure") and "screenshots" in required and shots in (None, "not-ui"):
        gaps.append(f"evidence.ui_change is {change} but there are no screenshots")
    if evidence.get("outcome") == NOTHING_TO_FIX:
        if key != ("pr-review-fixer", "needs-user"):
            gaps.append("evidence.outcome nothing-to-fix is only for a fixer needs-user record")
        gaps += [f"evidence.{field} is missing" for field in ("pr", "round") if field not in evidence]
    if key == ("master-plan-creator", "ready"):
        issue = evidence.get("github_issue")
        if not isinstance(issue, int) or isinstance(issue, bool):
            gaps.append("evidence.github_issue is not an issue number")
    if key == ("plan-reviewer", "ready"):
        outcome = evidence.get("outcome")
        if outcome not in ("clean", "capped"):
            gaps.append("evidence.outcome is not clean or capped")
        if outcome == "capped" and evidence.get("user_accepted") is not True:
            gaps.append("a capped review was not accepted by the user")
    if stage == "after-merge":
        gaps += after_merge_evidence_gaps(evidence)
    return gaps


def after_merge_evidence_gaps(evidence: dict) -> list[str]:
    """Shape of the after-merge evidence fields that are present (their presence is `REQUIRED_EVIDENCE`'s job)."""
    gaps: list[str] = []
    if "checked_at" in evidence and not SHA_RE.match(evidence["checked_at"]):
        gaps.append("evidence.checked_at is not a 40-hex commit id")
    if "boxes_sha" in evidence and not BOXES_SHA_RE.match(evidence["boxes_sha"]):
        gaps.append("evidence.boxes_sha is not a 64-hex hash")
    if "question" in evidence and not 1 <= len(evidence["question"]) <= MAX_QUESTION:
        gaps.append(f"evidence.question is not 1-{MAX_QUESTION} characters")
    gaps += [f"evidence.{field} is negative" for field in ("done_items", "left_items") if evidence.get(field, 0) < 0]
    return gaps


# ----------------------------------------------------------------------------- record order

def record_ms(record_id: str, epoch: int) -> int | None:
    """Millisecond timestamp of a time-ordered (UUID v7) record id, when it agrees with the epoch second."""
    try:
        ident = uuid.UUID(record_id)
    except ValueError:
        return None
    if ident.version != 7 or ident.variant != uuid.RFC_4122:
        return None
    ms = ident.int >> 80
    return ms if ms // 1000 == epoch else None


def new_record_id(stamp: int) -> str:
    """A UUID v7: its first 48 bits are the write time in ms, so ids of one second sort by write order. Under the
    STAGE_CHAIN_NOW seam the ms part is zero, which makes records of one stamp tie (and so fail closed)."""
    real = time.time()
    millis = stamp * 1000 + (int(real * 1000) % 1000 if stamp == int(real) else 0)
    value = (millis << 80) | (0x7 << 76) | (int.from_bytes(os.urandom(2), "big") & 0xFFF) << 64
    value |= (0b10 << 62) | (int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1))
    return str(uuid.UUID(int=value))


def latest_group(items: list[tuple[int, str, dict]]) -> list[tuple[int, str, dict]]:
    """The newest records of (epoch, record_id, payload) items: those of the newest second, narrowed to the newest
    millisecond only when every one of them has a trustworthy time-ordered id. Anything left is a tie."""
    top = max(item[0] for item in items)
    group = [item for item in items if item[0] == top]
    stamps = [record_ms(item[1], top) for item in group]
    if all(stamp is not None for stamp in stamps):
        best = max(stamps)  # type: ignore[type-var]
        return [item for item, stamp in zip(group, stamps) if stamp == best]
    return group


def groups_newest_first(items: list[tuple[int, str, dict]]) -> list[list[tuple[int, str, dict]]]:
    remaining = list(items)
    groups: list[list[tuple[int, str, dict]]] = []
    while remaining:
        group = latest_group(remaining)
        groups.append(group)
        remaining = [item for item in remaining if item not in group]
    return groups


def written_before(old: dict, new: dict) -> bool:
    """Is `old` provably written before `new`: an earlier second, or an earlier trustworthy millisecond."""
    if old["written_at"] != new["written_at"]:
        return old["written_at"] < new["written_at"]
    first, second = record_ms(old["record_id"], old["written_at"]), record_ms(new["record_id"], new["written_at"])
    return first is not None and second is not None and first < second


def rerun_basis(earlier: list[dict], head: str | None) -> bool:
    """May a rerun-only record at `head` skip the UI rule? Only when the newest earlier record(s) for the PR are
    pr-opened or waiting-merge records at the same head that carry UI evidence themselves, or are rerun-only
    records whose own basis traces back that way. A blocked, needs-user or ambiguous (tied) record never qualifies."""
    if head is None:
        return False
    items = [(rec["written_at"], rec["record_id"], rec) for rec in earlier]
    for group in groups_newest_first(items):
        needs_older = False
        for _, _, rec in group:
            evidence = rec["evidence"]
            if rec["result"] not in UI_BASIS_RESULTS or rec["head"] != head:
                return False
            if "ui_change" in evidence and "ui_reason" in evidence:
                continue
            if not evidence.get("rerun_of"):
                return False
            needs_older = True
        if not needs_older:
            return True
    return False


def iter_records(bucket: str, name: str, now_epoch: int) -> list[tuple[Path, dict]]:
    """Every valid record of the plan, oldest first; malformed files are skipped."""
    out: list[tuple[Path, dict]] = []
    try:
        entries = sorted(results_dir(bucket, name).iterdir(), key=lambda p: p.name)
    except OSError:
        return out
    for path in entries:
        if not FILE_RE.match(path.name):
            continue
        try:
            out.append((path, load_record(path, bucket, name, now_epoch)))
        except Malformed:
            continue
    out.sort(key=lambda item: (item[1]["written_at"], record_ms(item[1]["record_id"], item[1]["written_at"]) or 0,
                               item[0].name))
    return out


def supersedes(new: dict, old: dict) -> bool:
    """Does `new` replace `old` for the same PR: a pr-opened record with a new head, or a rerun-only one."""
    pr = new["evidence"].get("pr")
    if pr is None or pr != old["evidence"].get("pr") or new["result"] != "pr-opened":
        return False
    if new["head"] != old["head"]:
        return new["written_at"] >= old["written_at"] and new["record_id"] != old["record_id"]
    return bool(new["evidence"].get("rerun_of")) and new["written_at"] > old["written_at"]


# ----------------------------------------------------------------------------- write

def one_line(value: str) -> bool:
    return bool(value.strip()) and "\n" not in value and "\r" not in value


REUSED_MAX = 200


def screenshots_valid(value: object) -> bool:
    """The screenshots grammar: captured | not-ui | missing:<reason> | reused:<where> (one line, 1-200 chars)."""
    if not isinstance(value, str):
        return False
    if value in ("captured", "not-ui"):
        return True
    if value.startswith("missing:"):
        return one_line(value[8:])
    if value.startswith("reused:"):
        where = value[7:]
        return one_line(where) and len(where.strip()) <= REUSED_MAX
    return False


def final_review_path(plan_path: Path) -> Path:
    return plan_path.parent / "reviews" / f"{plan_path.stem}-final-review.md"


def read_final_review(path: Path) -> tuple[list[str], list[str]]:
    """(changed files, problems) of a stronghold plan's final review: exactly one `Verdict: CLEAN` line and the files
    the plan changed, one backticked stronghold-relative path per bullet under `## Files changed`."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return [], [f"no readable final review at reviews/{path.name}"]
    problems: list[str] = []
    if [line.strip() for line in lines if line.startswith("Verdict:")] != ["Verdict: CLEAN"]:
        problems.append("the final review does not say exactly one `Verdict: CLEAN`")
    files: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            inside = line.strip() == "## Files changed"
        elif inside and line.strip():
            found = FILE_BULLET_RE.match(line)
            name = found.group(1) if found else ""
            if not name or name.startswith("/") or ".." in Path(name).parts:
                problems.append(f"the final review has an unusable file line: {line.strip()[:60]}")
            else:
                files.append(name)
    if not files:
        problems.append("the final review lists no changed files")
    return files, problems


def not_on_main(root: Path, files: list[str]) -> list[str]:
    """Problems for the files whose content here is not what the last push or fetch saw on GitHub's main. Only the
    given files are looked at: `~/code` is shared, and another session's unfinished files are not this plan's."""
    folders = [name for name in files if (root / name).is_dir()]
    if folders:
        return [f"the final review lists a folder, not a file: {', '.join(folders)}"]
    rc, changed = git(root, "--literal-pathspecs", "diff", "--name-only", "-z", "origin/main", "--", *files)
    rc_tree, tree = git(root, "ls-tree", "-r", "--name-only", "-z", "origin/main", "--", *files)
    if rc != 0 or rc_tree != 0:
        return ["cannot compare the changed files with origin/main"]
    bad, tracked = {name for name in changed.split("\0") if name}, set(tree.split("\0"))
    for name in files:
        if name in tracked or name in bad:
            continue
        if os.path.lexists(root / name):
            bad.add(name)
            continue
        rc, seen = git(root, "--literal-pathspecs", "log", "-1", "--format=%H", "origin/main", "--", name)
        if rc != 0 or not seen:  # a deleted file has history on main; a misspelled one has none
            bad.add(name)
    return [f"not on GitHub's main: {', '.join(sorted(bad))}"] if bad else []


def stronghold_run_problems(args: argparse.Namespace, evidence: dict, bind: Binding) -> list[str]:
    """What /git-push would have checked for a sub-repo: the whole change was reviewed, it is on main, and a UI
    change has screenshots. Fills the final_review and UI evidence."""
    root, review = bind.repo_path, final_review_path(bind.plan_path)
    files, problems = read_final_review(review)
    code_files = [name for name in files if stronghold_paths.classify(name) == "code"]
    if not problems:
        evidence["final_review"] = "clean"
        own = [str(path.relative_to(root)) for path in (bind.plan_path, review) if path.is_relative_to(root)]
        problems += not_on_main(root, sorted({*files, *own}))
        if code_files and not problems:  # only a branch plan is built in a worktree, reviewed by /git-push and landed
            evidence.pop("final_review", None)
            problems.append(f"a code change needs a `branch:` (final review lists code: {', '.join(code_files[:3])})")
    # main moves with every sync, so screenshots are compared with the last commit of the plan's own code
    code = [name for name in files if not name.startswith(("plans/", "changelog/"))]
    rc, last = git(root, "--literal-pathspecs", "log", "-1", "--format=%H", "main", "--", *code) if code else (0, "")
    return problems + ui_problems(args, evidence, bind, last if rc == 0 and last else bind.head, root)


def stronghold_push_problems(args: argparse.Namespace, evidence: dict, bind: Binding) -> list[str]:
    """A stronghold `git-push ready` claim: the plan's branch landed. The landing record must name this branch and plan
    and `--landed-sha`, the branch head must be that sha (a plan whose worktree was removed takes the landing's sha),
    and the sha must be on the stronghold's origin/main."""
    sha = args.landed_sha
    if bind.bucket != "stronghold":
        return ["a git-push ready record exists only for stronghold plans"]
    if bind.branch is None:
        return ["the stronghold plan has no branch"]
    if sha is None or not SHA_RE.match(sha):
        return ["--landed-sha must be the 40-hex commit that landed"]
    evidence["landed_sha"] = sha
    problems: list[str] = []
    if stronghold_landed.landing_for(bind.repo_path, bind.branch, f"{bind.bucket}/{bind.plan_path.stem}", sha) is None:
        problems.append(f"no landing record for branch {bind.branch} and this plan at {sha[:7]}")
    if bind.head != sha:
        problems.append("the branch head is not the landed commit")
    rc, _ = git(bind.repo_path, "merge-base", "--is-ancestor", sha, "origin/main")
    if rc != 0:
        problems.append(f"{sha[:7]} is not on origin/main")
    return problems


def ui_problems(args: argparse.Namespace, evidence: dict, bind: Binding, head: str | None, repo_path: Path) -> list[str]:
    """The UI evidence rule; fills evidence ui_change, ui_reason and screenshots."""
    problems: list[str] = []
    change, reason, shots = args.ui_change, args.ui_reason, args.screenshots
    if change not in UI_VALUES:
        problems.append("ui_change must be yes, no or unsure")
    else:
        evidence["ui_change"] = change
    if reason is None or not one_line(reason):
        problems.append("ui_reason must be one non-empty line")
    else:
        evidence["ui_reason"] = reason.strip()
    if shots is not None and not screenshots_valid(shots):
        problems.append("screenshots must be captured, not-ui, missing:<reason> or reused:<where>")
        shots = None
    if shots is None and change == "no":
        shots = "not-ui"
    if shots is not None:
        evidence["screenshots"] = shots
    if change in ("yes", "unsure") and shots in (None, "not-ui"):
        problems.append(f"ui_change is {change} but no screenshots were captured")
    if shots == "captured":
        since = head_commit_time(repo_path, head) if head else None
        if since is None:
            problems.append("cannot read the head commit time to check screenshots")
        elif not fresh_screenshots(bind.plan_path.parent, since):
            problems.append("screenshots is captured but no image under screenshots/ is newer than the head commit")
    return problems


def one_pr_split_problems(doc: plan_parse.PlanDoc) -> list[str]:
    """A plan that says one PR (or says it badly) is never handed to /split-pr; fail closed on anything but `absent`."""
    one_pr = plan_parse.one_pr(doc)
    if one_pr.state == "valid":
        return [f"plan says one PR: {one_pr.reason}"]
    if one_pr.state != "absent":
        return [f"plan one_pr is invalid: {one_pr.error}"]
    return []


def box_gap_problems(doc: plan_parse.PlanDoc) -> list[str]:
    """`ticked gap or bad marker: step N` per failing step (stray boxes as `step -`); empty when `box-check` passes."""
    return [f"ticked gap or bad marker: step {label}" for label in plan_parse.failing_step_labels(doc)]


def refusal_note_path(bucket: str, name: str, session_id: str) -> Path | None:
    """`<state>/refusals/<repo>/<plan>/<session_id>.json`, or None when the session id is not a safe file name."""
    if not SAFE_SESSION_RE.match(session_id):
        return None
    return state_dir() / "refusals" / bucket / name / f"{session_id}.json"


def write_refusal_note(bucket: str, name: str, session_id: str) -> None:
    """Leave the fixed-value note the chain acts on after a refused run-plan `needs-user` (one file per session,
    overwritten). Never raises: a note that cannot be written must not change the refusal itself."""
    path = refusal_note_path(bucket, name, session_id)
    if path is None:
        return
    note = {"schema": 1, "at": now(), "stage": "run-plan", "session_id": session_id, "cause": REFUSAL_CAUSE}
    try:
        root = state_dir()
        root.parent.mkdir(parents=True, exist_ok=True)
        for level in (root, root / "refusals", path.parent.parent, path.parent):
            private_dir(level)
        temp = path.parent / f".tmp-{uuid.uuid4().hex}"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(note, handle, sort_keys=True)
            handle.write("\n")
        os.replace(temp, path)
    except OSError as exc:
        log(f"cannot write the refusal note: {mask(str(exc))}")


def remove_refusal_note(bucket: str, name: str, session_id: str) -> None:
    """A later record from the session ends its refusal note."""
    path = refusal_note_path(bucket, name, session_id)
    if path is not None:
        path.unlink(missing_ok=True)


def refuse_finished_needs_user(args: argparse.Namespace, bind: Binding) -> None:
    """A run-plan `needs-user` while every step is done must name a question the user was asked (`--asked`), and for
    a UI change (or an unclear one) fresh screenshots or `--screenshots missing:<reason>`. Otherwise nothing is
    recorded (a refusal note is left) and the session is told what to do. Steps still open: today's behaviour."""
    rc, _ = run([str(SCRIPTS_DIR / "plan-status.sh"), str(bind.plan_path), "--verify"])
    if rc != 0 or box_gap_problems(bind.doc):
        return
    change = args.ui_change if args.ui_change in UI_VALUES else "unsure"
    shots_ok = True
    if change in ("yes", "unsure"):
        since = head_commit_time(bind.repo_path, bind.head) if bind.head else None
        fresh = since is not None and fresh_screenshots(bind.plan_path.parent, since)
        missing = (args.screenshots is not None and screenshots_valid(args.screenshots)
                   and args.screenshots.startswith("missing:"))
        shots_ok = fresh or missing
    if args.asked is not None and shots_ok:
        return
    write_refusal_note(bind.bucket, bind.plan_path.stem, os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    if not shots_ok:
        action = ("this build changes the UI (or it is unclear whether it does): run the real app locally (seed data "
                  "and use the dev identity when there is no test login), capture it 1280px and 420px wide, send the "
                  "images to the user, ask them to approve, then write the record again with --asked "
                  "<declined|dismissed|unanswered> if they did not answer, or --result ready --screenshots captured "
                  "--ui-approved if they approved. If the app cannot be run, write --result blocked with the error "
                  "(or needs-user --asked ... --screenshots missing:<reason>)")
    else:
        action = ("do the remaining work now (rerun, sync, capture) and write ready, or ask the user and write "
                  "needs-user --asked <declined|dismissed|unanswered>. If it cannot be done, write --result blocked "
                  "with the error")
    raise Usage(f"nothing was recorded: every step is done and no question was put to the user. {action}")


def evaluate(args: argparse.Namespace, bind: Binding) -> tuple[dict, list[str], dict]:
    """(evidence, problems, overrides for branch/head) for the claimed stage and result."""
    stage, result = args.stage, args.result
    if stage == "after-merge":
        return (*after_merge_claim(args, bind), {})  # starts from no problems: the merged branch's worktree is gone
    evidence: dict = {}
    problems: list[str] = list(bind.problems)
    over: dict = {}
    doc, plan_path, repo_path = bind.doc, bind.plan_path, bind.repo_path
    head = bind.head
    stronghold = bind.bucket == "stronghold"

    if (stage, result) == ("plan-creator", "ready"):
        if not doc.steps:
            problems.append("plan has no steps")
        if doc.finished is not False:
            problems.append("plan is not `finished: false`")
        evidence["github_issue"] = doc.github_issue if isinstance(doc.github_issue, int) else None

    elif (stage, result) == ("master-plan-creator", "ready"):
        if doc.finished is not False:
            problems.append("plan is not `finished: false`")
        evidence["github_issue"] = doc.github_issue if isinstance(doc.github_issue, int) else None

    elif (stage, result) == ("plan-reviewer", "ready"):
        evidence["outcome"] = args.outcome or ""
        evidence["passes"] = args.passes if args.passes is not None else 0
        evidence["user_accepted"] = bool(args.user_accepted)
        if args.outcome == "capped" and not args.user_accepted:
            problems.append("review hit its pass cap and the user did not accept it")
        if args.outcome not in ("clean", "capped"):
            problems.append("--outcome clean|capped is required")
        if args.passes is None:
            problems.append("--passes is required")
        if args.open_items is None or args.open_items != 0:
            problems.append(f"open items remain ({args.open_items}); ready needs --open-items 0")
        review = plan_path.parent / "reviews" / f"{bind.plan_path.stem}-review.md"
        if args.since is None:
            problems.append("--since is required")
        else:
            try:
                fresh = review.stat().st_mtime >= args.since
            except OSError:
                fresh = False
            if not fresh:
                problems.append("review file was not modified during this session")

    elif (stage, result) == ("run-plan", "needs-user"):
        refuse_finished_needs_user(args, bind)

    elif (stage, result) == ("run-plan", "ready"):
        rc, _ = run([str(SCRIPTS_DIR / "plan-status.sh"), str(plan_path), "--verify"])
        if rc != 0:
            problems.append(f"plan-status.sh --verify exited {rc}: unticked steps remain")
        problems += box_gap_problems(doc)
        # after-merge boxes cannot be done before the push, so a plan left open only for them is ready
        after_merge = any(box.state in ("post-merge", "manual-post-merge")
                          for box in [*doc.stray_boxes, *(b for step in doc.steps for b in step.boxes)])
        if doc.finished is not True and not (doc.finished is False and after_merge):
            problems.append("plan is not `finished: true`")
        if stronghold and bind.branch is None:
            problems += stronghold_run_problems(args, evidence, bind)
        else:
            if bind.branch is None:
                problems.append("plan has no branch")
            elif bind.worktree is None:
                problems.append("the plan branch is checked out nowhere")
            else:
                rc, status = git(bind.worktree, "status", "--porcelain")
                if rc != 0 or status:
                    problems.append("checkout is not clean")
                rc, current = git(bind.worktree, "branch", "--show-current")
                if rc != 0 or current != bind.branch:
                    problems.append(f"checkout is on {current!r}, not the plan branch")
            if args.ui_change not in UI_VALUES:
                problems.append("ui_change must be yes, no or unsure")
            if args.ui_reason is None or not one_line(args.ui_reason):
                problems.append("ui_reason must be one non-empty line")
            if args.ui_change in UI_VALUES:
                evidence["ui_change"] = args.ui_change
            if args.ui_reason is not None and one_line(args.ui_reason):
                evidence["ui_reason"] = args.ui_reason.strip()
                if args.ui_change in ("yes", "unsure") and not problems:
                    require_ui_approval(args, bind)
                    evidence.update({"screenshots": "captured", "ui_approved": True})

    elif stage == "git-push" and result == "pr-opened":
        evidence["pr"] = args.pr
        problems += pr_opened_problems(args, bind, evidence, head, repo_path, exempt=False)

    elif (stage, result) == ("git-push", "split-handoff"):
        handoff = Path(os.path.expanduser(args.handoff)) if args.handoff else None
        if handoff is None:
            problems.append("--handoff is required")
        else:
            evidence["handoff"] = str(handoff)
            try:
                text = handoff.read_text()
            except (OSError, UnicodeDecodeError):
                text = None
            if text is None:
                problems.append("handoff file does not exist")
            elif head is None or head not in text:
                problems.append("handoff file does not name the head commit")
        problems += one_pr_split_problems(bind.doc)

    elif (stage, result) == ("git-push", "ready"):
        problems += stronghold_push_problems(args, evidence, bind)

    elif (stage, result) == ("git-push", "needs-user") and args.wait:
        evidence.update({"wait": args.wait, "ui_change": args.ui_change, "ui_reason": args.ui_reason.strip()})
        if stronghold:  # a stronghold branch never gets a PR, so there is nothing to look up (and gh could fail)
            if bind.branch is None:
                problems.append("the stronghold plan has no branch")
        else:
            count = open_pr_count(repo_path, bind.branch) if bind.branch else None
            if count is None:
                problems.append("cannot check whether a PR exists for the branch")
            elif count > 0:
                problems.append("a PR already exists for the branch")

    elif (stage, result) == ("split-pr", "waiting-merge"):
        rows = read_manifest(plan_path)
        row = row_for_part(rows, args.part)
        evidence["pr"] = args.pr
        if args.part:
            evidence["part"] = args.part
        if args.pr is None or not args.part:
            problems.append("--pr and --part are required")
        elif row is None:
            problems.append(f"manifest has no row for part {args.part}")
        else:
            over["branch"] = row.get("branch") or None
            if pr_number(row.get("pr#")) != args.pr:
                problems.append("manifest row has a different PR number")
            if row.get("status") not in WAITING_ROW_STATUSES:
                problems.append(f"manifest row status is {row.get('status')!r}, not pushed")
            head = part_pr_head(args.pr, row, repo_path, over, problems)
            problems += ui_problems(args, evidence, bind, head, repo_path)

    elif (stage, result) == ("split-pr", "split-complete"):
        rows = read_manifest(plan_path)
        if not rows:
            problems.append("no split manifest rows")
        elif any(row.get("status") != "merged" for row in rows):
            problems.append("a manifest row is not merged")

    elif (stage, result) == ("pr-review-fixer", "pr-opened") and args.main_run is not None:
        main_fixer_claim(args, repo_path, evidence, over, problems)

    elif (stage, result) == ("pr-review-fixer", "pr-opened"):
        rows = read_manifest(plan_path)
        row = row_for_pr(rows, args.pr)
        evidence["pr"] = args.pr
        if args.round is None:
            problems.append("--round is required")
        else:
            evidence["round"] = args.round
        if args.rerun_of:
            evidence["rerun_of"] = args.rerun_of
        if args.signature:
            evidence["signature"] = args.signature
        exempt = False
        if row is not None:
            head = part_pr_head(args.pr, row, repo_path, over, problems) if args.pr is not None else None
        if args.rerun_of and head is not None and args.pr is not None:
            earlier = [rec for _, rec in iter_records(bind.bucket, bind.plan_path.stem, now())
                       if rec["evidence"].get("pr") == args.pr]
            exempt = rerun_basis(earlier, head)
        problems += pr_opened_problems(args, bind, evidence, head, repo_path, exempt=exempt, part_row=row)

    elif stage == "pr-review-fixer":  # needs-user or blocked: name the PR so the watcher can match the record to it
        if args.main_run is not None:
            evidence["main_run"] = args.main_run  # the chain ends its main watch on any record naming its run
        if args.pr is not None:
            evidence["pr"] = args.pr
            row = row_for_pr(read_manifest(plan_path), args.pr)
            if row is not None and row.get("branch"):
                over["branch"] = row["branch"]  # a part PR binds to its part branch, like its pr-opened record
        if args.round is not None:
            evidence["round"] = args.round
        if args.signature:
            evidence["signature"] = args.signature
        if args.outcome == NOTHING_TO_FIX:
            evidence["outcome"] = NOTHING_TO_FIX
            problems += nothing_to_fix_problems(args, bind, head, repo_path, over)

    return evidence, problems, over


MAIN_FIX_BRANCH = "fix/main-ci-{run}"


def main_fixer_claim(args: argparse.Namespace, repo_path: Path, evidence: dict, over: dict, problems: list[str]) -> None:
    """Evidence of a red-main fixer's pr-opened: the new PR of `fix/main-ci-<run>`, its head and that head's push gate.
    It never reads the plan's own branch: that PR merged, and the fix lives on a new branch."""
    branch = MAIN_FIX_BRANCH.format(run=args.main_run)
    evidence["main_run"] = args.main_run
    evidence["round"] = args.round if args.round is not None else 0
    evidence["pr"] = args.pr
    over["branch"] = branch
    if args.pr is None:
        problems.append("--pr is required")
        return
    info, note = pr_view(repo_path, args.pr)
    if info is None:
        problems.append(f"cannot read the PR head ({note})")
        return
    over["head"] = info["head"]
    problems += pr_state_problems(info, branch)
    status = gate_status(repo_path, info["head"])
    if status not in GATE_PASS:
        problems.append(f"push-gate result for the head is {status!r}, not pass or na")


def after_merge_claim(args: argparse.Namespace, bind: Binding) -> tuple[dict, list[str]]:
    """(evidence, problems) of an after-merge claim. Never reads `bind.problems`: once the PR has merged the plan's
    branch and worktree are normally gone, so a broken branch resolution says nothing about this stage."""
    result = args.result
    evidence: dict = {}
    problems: list[str] = []
    if args.pr is not None:
        evidence["pr"] = args.pr
    if args.checked_at is not None:
        if SHA_RE.match(args.checked_at):
            evidence["checked_at"] = args.checked_at
        else:
            problems.append("--checked-at is not a 40-hex commit id")
    if args.done_items is not None:
        evidence["done_items"] = args.done_items
    if args.left_items is not None:
        evidence["left_items"] = args.left_items
    if args.question is not None:
        evidence["question"] = args.question
    try:
        bind.plan_path.read_bytes()
    except OSError:
        problems.append("the plan file cannot be read")
        boxes = None
    else:
        boxes = plan_parse.after_merge_boxes(bind.doc)
        evidence["boxes_sha"] = plan_parse.after_merge_boxes_sha(bind.doc)
    if result in ("ready", "needs-user"):
        if args.pr is None:
            problems.append("--pr is required")
        if args.checked_at is None:
            problems.append("--checked-at is required")
    if result == "ready" and boxes:
        problems.append(f"{len(boxes)} after-merge boxes are still unticked")
    if result == "needs-user":
        if "question" not in evidence:
            problems.append("--question is required")
        count = len(boxes) if boxes is not None else 0
        if count < 1:
            problems.append("needs-user needs at least one unticked after-merge box")
        elif not (args.open_items == args.left_items == count):
            problems.append(f"--open-items and --left-items must both equal the {count} unticked after-merge boxes")
    return evidence, problems


def require_ui_approval(args: argparse.Namespace, bind: Binding) -> None:
    """A sub-repo build that changes the UI is ready only once the user approved screenshots of the real app. Refused
    without a record (not downgraded), so the same session can still take them, ask, and run the command again."""
    since = head_commit_time(bind.repo_path, bind.head) if bind.head else None
    if args.screenshots == "captured" and since is not None and fresh_screenshots(bind.plan_path.parent, since):
        missing = "" if args.ui_approved else "the user has not approved the screenshots"
    else:
        missing = f"no screenshot of the built app under {bind.plan_path.parent}/screenshots/ is newer than the last commit"
    if missing:
        raise Usage(f"nothing was recorded: this branch changes the UI and {missing}. Run the real app locally (seed data "
                    "and use the dev identity when there is no test login), capture it 1280px and 420px wide, send the "
                    "images to the user, ask them to approve, then run this again with --screenshots captured "
                    "--ui-approved. If the app cannot be run, write --result blocked with the reason")


def nothing_to_fix_problems(args: argparse.Namespace, bind: Binding, head: str | None, repo_path: Path,
                            over: dict) -> list[str]:
    """What stops a fixer's `nothing-to-fix` claim from being recorded: it names the open PR and the round it used, and
    the PR head is the head this checkout is on (a moved head is an ordinary stop, never this outcome). A claim that
    fails is downgraded to `blocked` like any other failed claim, so an old or forged one never reads as a go-ahead."""
    problems: list[str] = []
    if args.result != "needs-user":
        return ["--outcome nothing-to-fix is only for a needs-user record"]
    if args.pr is None or args.round is None:
        return ["nothing-to-fix needs --pr and --round"]
    row = row_for_pr(read_manifest(bind.plan_path), args.pr)
    if row is not None:
        # open PR on the part branch, its head
        pr_head = part_pr_head(args.pr, row, repo_path, over, problems, merged_ok=False)
        if pr_head is not None and head is not None and pr_head != head:
            problems.append("the PR head is not this checkout's head: the branch moved, which is not nothing-to-fix")
        return problems
    info, note = pr_view(repo_path, args.pr)
    if info is None:
        return [f"cannot read the PR head ({note})"]
    problems += pr_state_problems(info, bind.branch if bind.bucket != "stronghold" else None)
    if head is None or info["head"] != head:
        problems.append("the PR head is not this checkout's head: the branch moved, which is not nothing-to-fix")
    return problems


def pr_opened_problems(
    args: argparse.Namespace, bind: Binding, evidence: dict, head: str | None, repo_path: Path,
    exempt: bool, part_row: dict | None = None,
) -> list[str]:
    problems: list[str] = []
    if head is None:
        problems.append("head commit is unknown")
    else:
        status = gate_status(repo_path, head)
        if status not in GATE_PASS:
            problems.append(f"push-gate result for the head is {status!r}, not pass or na")
    if args.pr is None:
        problems.append("--pr is required")
    elif part_row is None:
        info, note = pr_view(repo_path, args.pr)
        if info is None:
            problems.append(f"cannot read the PR head ({note})")
        else:
            if info["head"] != head:
                problems.append("the PR head is not the recorded head")
            problems += pr_state_problems(info, bind.branch if bind.bucket != "stronghold" else None, merged_ok=True)
    if not exempt:  # an exempt (rerun-only) record reports no UI fields: its basis is the earlier record's
        problems += ui_problems(args, evidence, bind, head, repo_path)
    return problems


def part_pr_head(pr: int | None, row: dict, repo_path: Path, over: dict, problems: list[str], *,
                 merged_ok: bool = True) -> str | None:
    """The pushed head of a split part's PR; binds the record to the part branch and records what is wrong."""
    branch = row.get("branch") or None
    over["branch"] = branch
    if branch is None:
        problems.append("manifest row has no branch")
    info, note = pr_view(repo_path, pr) if pr is not None else (None, "no --pr")
    head = info["head"] if info else None
    over["head"] = head
    if info is None:
        problems.append(f"cannot read the part PR head ({note})")
    else:
        problems += pr_state_problems(info, branch, merged_ok=merged_ok)
    return head


def validate_write_args(args: argparse.Namespace) -> None:
    if args.stage not in STAGES:
        raise Usage(f"unknown stage {args.stage!r}")
    if args.result not in RESULTS:
        raise Usage(f"unknown result {args.result!r}")
    if args.result not in ALLOWED[args.stage]:
        raise Usage(f"stage {args.stage} cannot write result {args.result}")
    reason = args.reason
    if reason is None:
        reason = ""
    if args.result != "ready" and not reason.strip():
        raise Usage("--reason is required unless the result is ready")
    if reason and (not one_line(reason) or len(reason) > MAX_REASON):
        raise Usage(f"--reason must be one line of at most {MAX_REASON} characters")
    if args.signature is not None:
        if args.stage != "pr-review-fixer":
            raise Usage("--signature is only for pr-review-fixer records")
        if not one_line(args.signature) or len(args.signature) > MAX_SIGNATURE:
            raise Usage(f"--signature must be one line of at most {MAX_SIGNATURE} characters")
    if args.rerun_of is not None and args.stage != "pr-review-fixer":
        raise Usage("--rerun-of is only for pr-review-fixer records")
    validate_after_merge_args(args)
    if args.retry is not None:
        if args.result != "blocked":
            raise Usage("--retry is only for a blocked record")
        if args.retry not in RETRY_CAUSES:
            raise Usage(f"--retry must be one of {', '.join(RETRY_CAUSES)}")
    validate_owner_args(args)
    for name in ("open_items", "passes", "pr", "round", "since", "done_items", "left_items"):
        value = getattr(args, name)
        if value is not None and value < 0:
            raise Usage(f"--{name.replace('_', '-')} must not be negative")
    if args.outcome not in (None, "clean", "capped", NOTHING_TO_FIX):
        raise Usage("--outcome must be clean or capped")
    if args.outcome == NOTHING_TO_FIX and (args.stage, args.result) != ("pr-review-fixer", "needs-user"):
        raise Usage("--outcome nothing-to-fix is only for a pr-review-fixer needs-user record")
    if args.landed_sha is not None and (args.stage, args.result) != ("git-push", "ready"):
        raise Usage("--landed-sha is only for a git-push ready record")
    if args.ui_approved and (args.stage, args.result) != ("run-plan", "ready"):
        raise Usage("--ui-approved is only for a run-plan ready record")
    if args.wait is not None:
        if args.wait != "ui-push" or (args.stage, args.result) != ("git-push", "needs-user"):
            raise Usage("--wait ui-push is only for a git-push needs-user record")
        if args.ui_change not in ("yes", "unsure"):
            raise Usage("--wait ui-push needs --ui-change yes or unsure")
        if args.ui_reason is None or not one_line(args.ui_reason):
            raise Usage("--wait ui-push needs a one-line --ui-reason")


def validate_owner_args(args: argparse.Namespace) -> None:
    """`--clears`, `--repair` and `--asked`: who can clear a stop, and which repair the chain may run."""
    if args.clears is not None:
        if args.result not in ("blocked", "needs-user"):
            raise Usage("--clears is only for a blocked or needs-user record")
        if args.clears not in CLEARS_VALUES:
            raise Usage(f"--clears must be one of {', '.join(CLEARS_VALUES)}")
    if args.repair is not None and args.clears != "claude":
        raise Usage("--repair is only allowed with --clears claude")
    if args.clears == "claude":
        if args.repair is None:
            raise Usage("--clears claude needs --repair")
        if args.repair not in REPAIRS:
            raise Usage(f"--repair must be one of {', '.join(REPAIRS)}")
        if args.stage not in REPAIR_STAGES[args.repair]:
            raise Usage(f"--repair {args.repair} is not allowed for stage {args.stage}")
    if args.asked is not None:
        if (args.stage, args.result) != ("run-plan", "needs-user"):
            raise Usage("--asked is only for a run-plan needs-user record")
        if args.asked not in ASKED_VALUES:
            raise Usage(f"--asked must be one of {', '.join(ASKED_VALUES)}")
    if args.cause is not None:
        if (args.stage, args.result) != ("git-push", "needs-user"):
            raise Usage("--cause is only for a git-push needs-user record")
        if args.cause not in STOP_CAUSES:
            raise Usage(f"--cause must be one of {', '.join(STOP_CAUSES)}")


def validate_after_merge_args(args: argparse.Namespace) -> None:
    """The after-merge-only flags: refused for any other stage; `--question` is bounded here (newlines are allowed)."""
    flags = {"--question": args.question, "--done-items": args.done_items, "--left-items": args.left_items,
             "--checked-at": args.checked_at}
    if args.stage != "after-merge":
        for flag, value in flags.items():
            if value is not None:
                raise Usage(f"{flag} is only for after-merge records")
    if args.question is not None and not 1 <= len(args.question) <= MAX_QUESTION:
        raise Usage(f"--question must be 1-{MAX_QUESTION} characters")


def origin_default_sha(repo_path: Path) -> str | None:
    """The 40-hex commit of `origin/<default>` in the repo, or None when it does not resolve (never an error)."""
    rc, ref = git(repo_path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    candidates = [ref] if rc == 0 and ref.startswith("origin/") else ["origin/main", "origin/master"]
    for candidate in candidates:
        rc, sha = git(repo_path, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
        if rc == 0 and SHA_RE.match(sha):
            return sha
    return None


def downgrade_is_claude_fixable(stage: str, claimed: str, problems: list[str]) -> bool:
    """A `claim failed:` downgrade names the same session as its repairer only under all three conditions."""
    return (stage in REPAIR_STAGES["finish-own-work"] and claimed != "needs-user" and bool(problems)
            and all(item.startswith(CLAUDE_FIXABLE) for item in problems))


def cmd_write(args: argparse.Namespace) -> int:
    validate_write_args(args)
    bucket, name = split_plan_arg(args.plan)
    try:
        plan_path = find_plan(bucket, name)
    except Ambiguous as exc:
        print(f"stage-result: ambiguous plan {bucket}/{name}: {exc}", file=sys.stderr)
        return 4
    if plan_path is None:
        print(f"stage-result: plan not found: {bucket}/{name}", file=sys.stderr)
        return 4
    if (args.stage, args.result) == ("git-push", "ready") and bucket != "stronghold":
        raise Usage("git-push ready is only for stronghold plans (a sub-repo push ends with pr-opened)")
    found = find_repo_dir(bucket, plan_path)
    if found is None:
        print(f"stage-result: no repo declares Plans bucket {bucket!r}", file=sys.stderr)
        return 4
    repo_dir, repo_path = found
    bind = Binding(bucket, repo_dir, repo_path, plan_path)
    evidence, problems, over = evaluate(args, bind)
    if args.retry is not None:
        evidence["retry"] = args.retry
    for key in ("clears", "repair", "asked", "cause"):
        if getattr(args, key) is not None:
            evidence[key] = getattr(args, key)
    main_sha = origin_default_sha(repo_path)
    if main_sha is not None:
        evidence["main_sha"] = main_sha
    if (args.open_items or 0) > 0 and args.result in CONTINUING and not any("open items" in item for item in problems):
        problems.append(f"open items remain ({args.open_items}); a continuing result needs --open-items 0")
    if not problems and args.result in CONTINUING:
        problems += evidence_gaps(args.stage, args.result, bucket, over.get("branch", bind.branch),
                                  over.get("head", bind.head), evidence)
    result, reason, code = args.result, (args.reason or "").strip(), 0
    if problems:
        result, code = "blocked", 7
        if evidence.get("outcome") == NOTHING_TO_FIX:
            evidence.pop("outcome")  # a failed claim never carries the outcome that the watcher acts on
        for key in ("clears", "repair", "asked", "cause"):
            evidence.pop(key, None)  # a failed claim carries only what the downgrade rule below decides
        if downgrade_is_claude_fixable(args.stage, args.result, problems):
            evidence["clears"], evidence["repair"] = "claude", "finish-own-work"
        reason =("claim failed: " + "; ".join(problems))[:MAX_REASON]
        print(f"stage-result: downgraded to blocked: {reason}", file=sys.stderr)
    stamp = now()
    record = {
        "schema": SCHEMA,
        "record_id": new_record_id(stamp),
        "written_at": stamp,
        "stage": args.stage,
        "result": result,
        "reason": reason,
        "repo": bucket,
        "repo_dir": repo_dir,
        "plan": name,
        "plan_sha256": plan_body_sha(plan_path),
        "branch": over.get("branch", bind.branch),
        "head": over.get("head", bind.head),
        "session_id": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
        "open_items": args.open_items or 0,
        "evidence": evidence,
    }
    try:
        path = write_record(record)
    except OSError as exc:
        print(f"stage-result: cannot write the record: {exc}", file=sys.stderr)
        return 6
    try:
        remove_refusal_note(bucket, name, record["session_id"])
    except OSError as exc:
        log(f"cannot remove the refusal note: {mask(str(exc))}")
    print(path)
    return code


def private_dir(path: Path) -> None:
    """Create `path` (or accept an existing directory of ours) and force mode 0700, whatever the umask."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"{path} is not a directory")
    if info.st_uid != os.getuid():
        raise OSError(f"{path} is not owned by this user")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)


def write_record(record: dict) -> Path:
    """Temp file then os.replace, mode 0600; the record is never edited afterwards."""
    directory = results_dir(record["repo"], record["plan"])
    root = state_dir()
    root.parent.mkdir(parents=True, exist_ok=True)
    for level in (root, root / "results", directory.parent, directory):
        private_dir(level)
    final = directory / f"{record['written_at']}-{record['stage']}-{record['record_id']}.json"
    temp = directory / f".tmp-{uuid.uuid4().hex}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, final)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    return final


# ----------------------------------------------------------------------------- check

def stale_reasons(record: dict, bind: Binding, plan_path: Path) -> list[str]:
    """Why a valid record no longer describes the world; empty when current."""
    if record["stage"] == "after-merge":
        return after_merge_stale(record, bind, plan_path)
    if record["stage"] == "pr-review-fixer" and "main_run" in record["evidence"]:
        return []  # the plan's PR merged long ago: this record names a run on main and its own branch, not the plan's
    reasons: list[str] = []
    if record["plan_sha256"] is None or record["plan_sha256"] != plan_body_sha(plan_path):
        reasons.append("plan text changed since the record")
    if bind.bucket == "stronghold" and bind.branch is None and record["branch"] is None:
        return reasons  # a branchless plan: sync commits move main constantly, so only the plan text counts
    evidence = record["evidence"]
    stage, result = record["stage"], record["result"]
    if stage == "split-pr":
        rows = read_manifest(plan_path)
        if rows is None:
            return reasons + ["split manifest is missing"]
        if result == "split-complete":
            if not rows or any(row.get("status") != "merged" for row in rows):
                reasons.append("a manifest row is no longer merged")
            return reasons
        if evidence.get("part") is None and result in ("needs-user", "blocked"):
            return reasons  # a part-less stop names no row, so no row can be gone
        part = row_for_part(rows, evidence.get("part"))
        if part is None and evidence.get("part") is not None and manifest_is_closed(plan_path) and all_merged(rows):
            return reasons  # the split closed with every part merged: the row's absence is not an error
        return reasons + part_reasons(record, part, WAITING_ROW_STATUSES if result == "waiting-merge" else None)
    if stage == "pr-review-fixer":
        part = row_for_pr(read_manifest(plan_path), evidence.get("pr"))
        if part is not None:
            return reasons + part_reasons(record, part, WAITING_ROW_STATUSES if result == "pr-opened" else None)
    reasons += [f"cannot resolve the plan branch: {problem}" for problem in bind.problems]
    if record["branch"] != bind.branch:
        reasons.append("plan branch changed since the record")
    if record["head"] != bind.head:
        reasons.append("branch commit changed since the record")
    return reasons


def after_merge_stale(record: dict, bind: Binding, plan_path: Path) -> list[str]:
    """An after-merge record is current while the plan's after-merge boxes are what they were when it was written.

    Nothing else counts: the merge already happened, so the branch and worktree may be gone and the plan may sit in
    `completed/`, and an unrelated plan edit must not stop the chain. A record with no hash fails closed."""
    recorded = record["evidence"].get("boxes_sha")
    if not recorded:
        return ["record has no boxes_sha"]
    try:
        plan_path.read_bytes()
    except OSError:
        return ["the plan file cannot be read"]
    if recorded != plan_parse.after_merge_boxes_sha(bind.doc):
        return ["after-merge boxes changed since the record"]
    return []


def part_reasons(record: dict, row: dict | None, statuses: tuple[str, ...] | None) -> list[str]:
    if row is None:
        return ["manifest row is gone"]
    reasons: list[str] = []
    if (row.get("branch") or None) != record["branch"]:
        reasons.append("manifest row branch changed")
    if pr_number(row.get("pr#")) != record["evidence"].get("pr"):
        reasons.append("manifest row PR number changed")
    if statuses is not None and row.get("status") not in statuses:
        reasons.append(f"manifest row status is {row.get('status')!r}, not {statuses[0]}")
    return reasons


def cmd_check(args: argparse.Namespace) -> int:
    if args.stage not in STAGES:
        raise Usage(f"unknown stage {args.stage!r}")
    bucket, name = split_plan_arg(args.plan)
    try:
        plan_path = find_plan(bucket, name)
    except Ambiguous as exc:
        return emit(args, 4, "missing", reasons=[f"ambiguous plan {bucket}/{name}: {exc}"])
    found = find_repo_dir(bucket, plan_path)
    if plan_path is None or found is None:
        return emit(args, 4, "missing", reasons=[f"plan not found: {bucket}/{name}"])
    stamp = now()
    candidates: list[tuple[int, str, str]] = []  # (epoch, record id, file name)
    try:
        names = [entry.name for entry in results_dir(bucket, name).iterdir()]
    except OSError:
        names = []
    for entry in names:
        match = FILE_RE.match(entry)
        if match and match.group(2) == args.stage and int(match.group(1)) >= (args.after or 0):
            candidates.append((int(match.group(1)), match.group(3), entry))
    # Newest group first; records the order cannot separate (one second without distinct time-ordered ids) are all
    # examined, and a malformed one among them is the answer. A group with no record of --session is passed over.
    chosen: list[tuple[Path, dict]] = []
    for group in groups_newest_first(candidates):  # type: ignore[arg-type]
        loaded: list[tuple[Path, dict]] = []
        for _, _, entry in group:
            path = results_dir(bucket, name) / entry
            try:
                loaded.append((path, load_record(path, bucket, name, stamp)))
            except Malformed as exc:
                return emit(args, 5, "malformed", reasons=[str(exc)], path=path)
        loaded = [item for item in loaded if not args.session or item[1]["session_id"] == args.session]
        if loaded:
            chosen = loaded
            break
    if not chosen:
        return emit(args, 4, "missing", reasons=[f"no {args.stage} record for {bucket}/{name}"])
    bind = Binding(bucket, found[0], found[1], plan_path)
    all_records = iter_records(bucket, name, stamp)
    verdicts = [(judge(rec, bind, plan_path, all_records), path, rec) for path, rec in chosen]
    (code, status, reasons), path, record = max(verdicts, key=lambda item: item[0][0])  # worst one wins a tie
    older = [rec["record_id"] for _, rec in all_records
             if rec["record_id"] != record["record_id"] and supersedes(record, rec)]
    return emit(args, code, status, reasons=reasons, path=path, record=record, supersedes=older)


def cmd_rerun_basis(args: argparse.Namespace) -> int:
    """Would a rerun-only fixer record for --pr skip the UI rule? Exit 0 `exempt` (pass no UI fields), 1 `needs-ui`
    (judge the PR's diff and pass them), 6 when the PR or the plan cannot be read (treat as needs-ui)."""
    bucket, name = split_plan_arg(args.plan)
    plan_path = find_plan(bucket, name)
    found = find_repo_dir(bucket)
    if plan_path is None or found is None:
        print(f"stage-result: plan not found: {bucket}/{name}", file=sys.stderr)
        return 6
    info, note = pr_view(found[1], args.pr)
    if info is None:
        print(f"stage-result: cannot read the PR head ({note})", file=sys.stderr)
        return 6
    earlier = [rec for _, rec in iter_records(bucket, name, now()) if rec["evidence"].get("pr") == args.pr]
    if rerun_basis(earlier, info["head"]):
        print("exempt")
        return 0
    print("needs-ui")
    return 1


def judge(record: dict, bind: Binding, plan_path: Path, all_records: list[tuple[Path, dict]]) -> tuple[int, str, list[str]]:
    """(exit code, status, reasons) of one loaded record against the world."""
    evidence = record["evidence"]
    if ((record["stage"], record["result"]) == ("pr-review-fixer", "pr-opened") and "ui_change" not in evidence
            and "main_run" not in evidence):
        earlier = [rec for _, rec in all_records
                   if rec["evidence"].get("pr") == evidence.get("pr") and written_before(rec, record)]
        if not rerun_basis(earlier, record["head"]):
            return 5, "malformed", ["rerun-only record has no earlier pr-opened record with UI evidence at its head"]
    reasons = stale_reasons(record, bind, plan_path)
    if reasons:
        return 3, "stale", reasons
    if record["result"] not in CONTINUING:
        return 1, "not-continuing", [record["reason"]]
    if record["open_items"] > 0:
        return 1, "not-continuing", [f"open items remain ({record['open_items']})"]
    return 0, "current", []


def emit(args: argparse.Namespace, code: int, status: str, reasons: list[str], path: Path | None = None,
         record: dict | None = None, supersedes: list[str] | None = None) -> int:
    if args.json:
        print(json.dumps({"status": status, "exit": code, "path": str(path) if path else None, "reasons": reasons,
                          "supersedes": supersedes or [], "record": record}, sort_keys=True))
    else:
        detail = f" {record['result']}" if record else ""
        print(f"{status}{detail}: {'; '.join(reasons) if reasons else 'ok'}" + (f" ({path})" if path else ""))
    return code


# ----------------------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stage-result.sh", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write", help="write a result record")
    write.add_argument("--stage", required=True)
    write.add_argument("--result", required=True)
    write.add_argument("--plan", required=True)
    write.add_argument("--reason")
    write.add_argument("--open-items", dest="open_items", type=int)
    write.add_argument("--outcome")
    write.add_argument("--passes", type=int)
    write.add_argument("--user-accepted", dest="user_accepted", action="store_true")
    write.add_argument("--pr", type=int)
    write.add_argument("--part")
    write.add_argument("--handoff")
    write.add_argument("--round", type=int)
    write.add_argument("--rerun-of", dest="rerun_of")
    write.add_argument("--main-run", dest="main_run", type=int, help="pr-review-fixer only: the red push run on main this fix answers")
    write.add_argument("--signature")
    write.add_argument("--since", type=int)
    write.add_argument("--wait")
    write.add_argument("--ui-change", dest="ui_change")
    write.add_argument("--ui-reason", dest="ui_reason")
    write.add_argument("--screenshots")
    write.add_argument("--question", help="after-merge only: the consolidated ask with copyable steps, 1-1500 chars")
    write.add_argument("--done-items", dest="done_items", type=int, help="after-merge only")
    write.add_argument("--left-items", dest="left_items", type=int, help="after-merge only")
    write.add_argument("--checked-at", dest="checked_at", help="after-merge only: 40-hex sha of the default branch checked")
    write.add_argument("--retry", help="blocked only: a cause that can clear by itself (outside-check, low-memory, lock-busy)")
    write.add_argument("--clears", help="blocked/needs-user only: who can clear the stop (user, claude)")
    write.add_argument("--repair", help="with --clears claude: the repair the chain may run (finish-own-work, rerun-stage, push-again)")
    write.add_argument("--cause", help="git-push needs-user only: why it stopped (merge-conflict, chain-check); a chain may answer it with a fresh push")
    write.add_argument("--asked", help="run-plan needs-user only: how the user's question ended (declined, dismissed, unanswered)")
    write.add_argument("--landed-sha", dest="landed_sha", help="git-push ready (stronghold) only: the 40-hex commit that landed on main")
    write.add_argument("--ui-approved", dest="ui_approved", action="store_true",
                       help="the user approved the screenshots of the built app in this session")
    check = sub.add_parser("check", help="validate the newest record of a stage")
    check.add_argument("plan")
    check.add_argument("--stage", required=True)
    check.add_argument("--session")
    check.add_argument("--after", type=int)
    check.add_argument("--json", action="store_true")
    basis = sub.add_parser("rerun-basis", help="may a rerun-only fixer record for a PR skip the UI fields?")
    basis.add_argument("plan")
    basis.add_argument("--pr", type=int, required=True)
    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        if args.command == "rerun-basis":
            return cmd_rerun_basis(args)
        return cmd_write(args) if args.command == "write" else cmd_check(args)
    except Usage as exc:
        print(f"stage-result: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - never let a crash exit 1 ("valid but not continuing")
        message = mask(f"{type(exc).__name__}: {exc}")[:MAX_REASON]
        log(f"internal error: {message}")
        if args.command == "check":
            return emit(args, 5, "malformed", reasons=[f"internal error: {message}"])
        return 6


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
