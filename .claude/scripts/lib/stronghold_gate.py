#!/usr/bin/env python3
"""Core of stronghold-gate.sh: runs the full stronghold check (`make scripts-check` plus a range secret
scan) for the exact tree of a stronghold branch and writes a gate record (stdlib plus the stronghold lib
modules). Every verdict comes from git state and exit codes. The cwd selects the checkout; nothing is
derived from where this file lives except the lib directory. The expected hooks path is the live tree's
(the git common dir's parent), the same for the live and the worktree copy of this script.

    stronghold_gate.py run <branch> [--sha <sha>]  preconditions, fetch, suites, record
    stronghold_gate.py precheck <branch>           the preconditions only: no suite, no record
    stronghold_gate.py check <sha>                 pass|fail|interrupted|running|missing; exit 0 only for pass
    stronghold_gate.py status <branch>             the record JSON for the branch HEAD, or `none`
    stronghold_gate.py scan <rev-range>            the range secret scan (a gate suite); exit 1 on a finding
    stronghold_gate.py review-record <branch> --review <file>   record the CLEAN review of the branch HEAD
    stronghold_gate.py review-check <branch>       exit 0 when a review record covers the branch's change

Record: <git-common-dir>/stronghold-gate/gate-<gate_tree>.json (schema 1), keyed to the gate tree of
lib/stronghold_paths.py so plans/changelog changes never invalidate it. Status `running` is written
first, then `pass`/`fail`; SIGTERM/SIGINT/SIGHUP stop the suite and leave `interrupted` (never a pass).
Exit codes: 0 ok, 1 a suite failed, 2 usage, 3 precondition (primary clone, wrong branch, dirty tracked
files, branch main, live_only change, a main conflict or a failed review-check after merging a moved main,
HEAD moved or files changed while running), 4 could not run (fetch failed, core.hooksPath not the expected
path, git failure), 5 the range secret scan found something (precheck and run; findings on stdout, no suite
runs; the `scan` subcommand itself keeps exit 1), 128+N interrupted.
A main that moved is merged by `run` inside the job, before any suite (`gate: merged main, HEAD now <sha>`);
`precheck` stays read-only and never stops for it.
Env: SG_LOG_DIR (suite logs, default /tmp/claude), SG_HOOKS_PATH (explicit override of the expected core.hooksPath, default
<live tree>/.claude/githooks), SG_FETCH_TIMEOUT (60), SG_SUITE_TIMEOUT (3600),
SG_SCAN_TIMEOUT (300).
"""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import main_merge  # noqa: E402
import stronghold_paths  # noqa: E402
import wf_lint_hygiene  # noqa: E402

SCHEMA = 1
MAIN = "main"
ALLOWLIST = ".claude/secret-scan-allow.txt"
HOOK_PATH = ".claude/githooks/pre-push"
VERDICT_HEADER = "## Stronghold verdict"
VERDICT_LINE = re.compile(r"^Verdict: (CLEAN|BLOCKED)$")
HEAD_LINE = re.compile(r"^Reviewed-HEAD: ([0-9a-f]{40})$")


class Stop(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Interrupted(Exception):
    def __init__(self, signum: int):
        super().__init__(f"signal {signum}")
        self.signum = signum


def git(root: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, timeout=timeout)


def git_out(root: Path, *args: str) -> str:
    result = git(root, *args)
    return result.stdout.strip() if result.returncode == 0 else ""


def now_iso(precise: bool = False) -> str:
    """UTC ISO time; `precise` adds microseconds (orders two events inside one second)."""
    pattern = "%Y-%m-%dT%H:%M:%S.%fZ" if precise else "%Y-%m-%dT%H:%M:%SZ"
    return datetime.datetime.now(datetime.timezone.utc).strftime(pattern)


def checkout_root() -> Path:
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], text=True, capture_output=True)
    if result.returncode != 0:
        raise Stop(4, "not inside a git checkout")
    return Path(result.stdout.strip())


def gate_dir(root: Path) -> Path:
    out = git_out(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not out:
        raise Stop(4, "cannot find the git common dir")
    return Path(os.path.realpath(out)) / "stronghold-gate"


def record_path(root: Path, tree: str) -> Path:
    return gate_dir(root) / f"gate-{tree}.json"


def write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def read_record(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def landed_files(root: Path) -> list[tuple[Path, dict]]:
    """Every readable schema-1 `landed-*.json` record with its file."""
    found = []
    for path in sorted(gate_dir(root).glob("landed-*.json")):
        record = read_record(path)
        if record and record.get("schema") == SCHEMA:
            found.append((path, record))
    return found


def is_reverted(record: dict) -> bool:
    return bool(record.get("reverted"))


def is_pass(record: dict | None, tree: str) -> bool:
    """A pass needs the matching tree, status pass and a non-empty suite list that all exited 0."""
    if not record or record.get("schema") != SCHEMA or record.get("gate_tree") != tree:
        return False
    suites = record.get("suites")
    return (
        record.get("status") == "pass"
        and isinstance(suites, list)
        and bool(suites)
        and all(isinstance(s, dict) and s.get("exit") == 0 for s in suites)
    )


def tracked_dirty(root: Path) -> bool:
    result = git(root, "status", "--porcelain", "--untracked-files=no")
    return result.returncode != 0 or bool(result.stdout.strip())


def expected_hooks_path(root: Path) -> Path:
    """The LIVE githooks dir: <git-common-dir parent>/.claude/githooks (never this script's own location, so
    the worktree copy of the gate used for the first landing expects the same path as the live one).
    SG_HOOKS_PATH overrides it explicitly."""
    override = os.environ.get("SG_HOOKS_PATH")
    if override:
        return Path(override)
    return gate_dir(root).parent.parent / ".claude" / "githooks"


def check_hooks_path(root: Path) -> None:
    """core.hooksPath must be the expected path (run `make githooks`); needs no fetch."""
    configured = git_out(root, "config", "--get", "core.hooksPath")
    expected = expected_hooks_path(root)
    absolute = os.path.expanduser(configured)
    if not configured or not os.path.isabs(absolute) or os.path.realpath(absolute) != os.path.realpath(expected):
        raise Stop(4, f"core.hooksPath is {configured or 'unset'}, expected {expected}: run `make githooks`")


def check_hook_file(root: Path) -> None:
    """The pre-push hook must exist and be executable (git skips a non-executable hook, which would let
    every push through). Once origin/main carries the hook the live file is checked; before that (the first
    landing) the branch's committed copy must have mode 100755. Needs origin/main fetched."""
    hook = expected_hooks_path(root) / "pre-push"
    if git(root, "cat-file", "-e", f"origin/{MAIN}:{HOOK_PATH}").returncode == 0:
        if not (hook.is_file() and os.access(hook, os.X_OK)):
            raise Stop(4, f"{hook} is missing or not executable")
        return
    entry = git_out(root, "ls-tree", "HEAD", "--", HOOK_PATH)
    if not entry.startswith("100755 "):
        raise Stop(4, f"origin/{MAIN} has no {HOOK_PATH} yet, and the branch's committed copy is "
                      f"{'missing' if not entry else 'not mode 100755'}")


def fetch_main(root: Path) -> None:
    timeout = float(os.environ.get("SG_FETCH_TIMEOUT", "60"))
    try:
        result = git(root, "fetch", "origin", MAIN, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Stop(4, f"git fetch origin {MAIN} timed out after {timeout:g}s") from None
    if result.returncode != 0:
        raise Stop(4, f"git fetch origin {MAIN} failed: {result.stderr.strip()}")


def check_checkout(root: Path, branch: str) -> None:
    """The checkout must be a linked worktree on `branch` (not main) with no dirty tracked file."""
    git_dir = git_out(root, "rev-parse", "--path-format=absolute", "--git-dir")
    common = git_out(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not git_dir or os.path.realpath(git_dir) == os.path.realpath(common):
        raise Stop(3, "this is the primary clone: build in a stronghold worktree (make wt-new)")
    if branch == MAIN:
        raise Stop(3, f"the branch must not be {MAIN}")
    if git_out(root, "symbolic-ref", "-q", "HEAD") != f"refs/heads/{branch}":
        raise Stop(3, f"HEAD is not refs/heads/{branch}")
    if tracked_dirty(root):
        raise Stop(3, "tracked files are dirty: commit or discard them first")


def check_live_only(root: Path) -> None:
    """A code branch must not change plans/ or changelog/ against its merge base with origin/main."""
    base = git_out(root, "merge-base", f"origin/{MAIN}", "HEAD")
    names = git(root, "diff", "--name-only", "--no-renames", "-z", base, "HEAD").stdout.split("\0")
    live = sorted(n for n in names if n and stronghold_paths.is_live_only(n))
    if live:
        raise Stop(3, "a code branch must not change plans/ or changelog/ (the live tree owns them): "
                      + ", ".join(live[:5]) + (" ..." if len(live) > 5 else ""))


def preconditions(root: Path, branch: str) -> None:
    """Every refusal that applies before any suite runs (fetches origin/main)."""
    check_checkout(root, branch)
    check_hooks_path(root)
    fetch_main(root)
    check_hook_file(root)
    # A main that moved is not a refusal here: `run` merges it inside the job (merge_main_for_run).
    check_live_only(root)


def merge_main_for_run(root: Path, branch: str) -> str:
    """Merge a moved origin/main before any suite when the review still holds; returns the (new) HEAD sha.

    Exit 3 only on a conflict or a failed review-check; the merge stays in HEAD when only the review fails."""
    try:
        merged = main_merge.merge_clean_main(root)
    except main_merge.MainMergeBlocked as exc:
        raise Stop(3, exc.message) from None
    if merged is None:
        return git_out(root, "rev-parse", "HEAD")
    check_live_only(root)
    if cmd_review_check(branch) != 0:
        raise Stop(3, f"merged origin/{MAIN} (HEAD now {merged[:7]}) but no review record covers the merged change: "
                      "review it again, then run the gate again")
    print(f"gate: merged main, HEAD now {merged}")
    return merged


def make_record(root: Path, branch: str, sha: str, tree: str, status: str, suites: list[dict]) -> dict:
    return {
        "schema": SCHEMA,
        "sha": sha,
        "branch": branch,
        "base_sha": git_out(root, "merge-base", f"origin/{MAIN}", sha),
        "gate_tree": tree,
        "checked_at": now_iso(),
        "status": status,
        "suites": suites,
        "hostq_job": os.environ.get("HOSTQ_JOB_ID") or None,
    }


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        return
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


def run_suite(argv: list[str], cwd: Path, log_path: Path, timeout: float) -> tuple[int, float]:
    """Run one suite in its own process group with a timestamped start and end line in its log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with open(log_path, "a") as log:
        log.write(f"[{now_iso()}] START {' '.join(argv)} (timeout {timeout:g}s)\n")
        log.flush()
        proc = subprocess.Popen(argv, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            rc = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            rc = 124
            log.write(f"[{now_iso()}] TIMEOUT after {timeout:g}s\n")
        except Interrupted:
            kill_group(proc)
            log.write(f"[{now_iso()}] INTERRUPTED after {time.monotonic() - started:.1f}s\n")
            raise
        duration = time.monotonic() - started
        log.write(f"[{now_iso()}] END rc={rc} duration={duration:.1f}s\n")
    return rc, duration


def raise_interrupted(signum: int, _frame: object) -> None:
    raise Interrupted(signum)


def suite_commands(sha: str) -> list[tuple[list[str], float]]:
    suite_timeout = float(os.environ.get("SG_SUITE_TIMEOUT", "3600"))
    scan_timeout = float(os.environ.get("SG_SCAN_TIMEOUT", "300"))
    return [
        (["make", "scripts-check"], suite_timeout),
        ([sys.executable, str(Path(__file__).resolve()), "scan", f"origin/{MAIN}..{sha}"], scan_timeout),
    ]


def unchanged(root: Path, sha: str) -> bool:
    return git_out(root, "rev-parse", "HEAD") == sha and not tracked_dirty(root)


def cmd_run(branch: str, expect_sha: str | None) -> int:
    root = checkout_root()
    if expect_sha and not unchanged(root, expect_sha):
        mark_interrupted(root, branch, expect_sha, [])
        raise Stop(3, "HEAD moved or tracked files changed while the gate was queued")
    preconditions(root, branch)
    sha = merge_main_for_run(root, branch)
    tree = stronghold_paths.gate_tree(root, sha)
    path = record_path(root, tree)
    if is_pass(read_record(path), tree):
        # A valid pass for this very tree (e.g. after merging a plans-only main) stays; never overwrite it with
        # `running`, which would refuse the push and the landing for the whole re-run.
        print(f"pass {tree[:12]} {sha[:7]}")
        return 0
    findings = scan_findings(root, f"origin/{MAIN}..{sha}")
    if findings:
        for line in findings:
            print(line)
        write_atomic(path, make_record(root, branch, sha, tree, "fail", [
            {"command": f"scan origin/{MAIN}..{sha}", "exit": 5, "started_at": now_iso(), "duration_s": 0.0,
             "log_path": ""}]))
        print("stronghold-gate: fail: the range secret scan found something (no suite was run)", file=sys.stderr)
        return 5
    suites: list[dict] = []
    write_atomic(path, make_record(root, branch, sha, tree, "running", suites))
    log_dir = Path(os.environ.get("SG_LOG_DIR", "/tmp/claude"))
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, raise_interrupted)
    try:
        for number, (argv, timeout) in enumerate(suite_commands(sha), start=1):
            log_path = log_dir / f"stronghold-gate-{sha[:7]}-{number}.txt"
            started_at = now_iso()
            rc, duration = run_suite(argv, root, log_path, timeout)
            suites.append({"command": " ".join(argv), "exit": rc, "started_at": started_at,
                           "duration_s": round(duration, 1), "log_path": str(log_path)})
            if not unchanged(root, sha):
                write_atomic(path, make_record(root, branch, sha, tree, "interrupted", suites))
                raise Stop(3, "HEAD moved or tracked files changed while the suites ran")
            if rc != 0:
                write_atomic(path, make_record(root, branch, sha, tree, "fail", suites))
                print(f"stronghold-gate: fail: `{argv[0]} {argv[1]}` exited {rc} (log {log_path})", file=sys.stderr)
                return 1
            write_atomic(path, make_record(root, branch, sha, tree, "running", suites))
    except Interrupted as exc:
        write_atomic(path, make_record(root, branch, sha, tree, "interrupted", suites))
        print(f"stronghold-gate: interrupted by signal {exc.signum}", file=sys.stderr)
        return 128 + exc.signum
    write_atomic(path, make_record(root, branch, sha, tree, "pass", suites))
    print(f"pass {tree[:12]} {sha[:7]}")
    return 0


def mark_interrupted(root: Path, branch: str, sha: str, suites: list[dict]) -> None:
    try:
        tree = stronghold_paths.gate_tree(root, sha)
    except RuntimeError:
        return
    write_atomic(record_path(root, tree), make_record(root, branch, sha, tree, "interrupted", suites))


def cmd_precheck(branch: str) -> int:
    """Refusals only: read-only (fetch aside), never changes the checkout, never stops for a moved main alone."""
    root = checkout_root()
    preconditions(root, branch)
    findings = scan_findings(root, f"origin/{MAIN}..HEAD")
    if findings:
        for line in findings:
            print(line)
        return 5
    print("ok")
    return 0


def cmd_check(sha: str) -> int:
    root = checkout_root()
    try:
        tree = stronghold_paths.gate_tree(root, sha)
    except RuntimeError:
        print("missing")
        return 1
    record = read_record(record_path(root, tree))
    if record is None or record.get("gate_tree") != tree:
        print("missing")
        return 1
    if is_pass(record, tree):
        print("pass")
        return 0
    status = record.get("status")
    print(status if status in ("running", "interrupted") else "fail")
    return 1


def cmd_status(branch: str) -> int:
    root = checkout_root()
    sha = git_out(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
    if not sha:
        print("none")
        return 0
    try:
        record = read_record(record_path(root, stronghold_paths.gate_tree(root, sha)))
    except RuntimeError:
        record = None
    print(json.dumps(record) if record else "none")
    return 0


class ReviewError(Exception):
    """A review file whose last verdict block is missing or malformed."""


def _verdict_blocks(text: str) -> list[list[str]]:
    """The body lines of every `## Stronghold verdict` block outside a code fence; a block ends at the next
    heading line."""
    blocks: list[list[str]] = []
    current: list[str] | None = None
    fenced = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line == VERDICT_HEADER:
            current = []
            blocks.append(current)
        elif line.startswith("#"):
            current = None
        elif current is not None:
            current.append(line)
    return blocks


def parse_verdict(text: str) -> tuple[str, str]:
    """(verdict, reviewed_head) of the LAST `## Stronghold verdict` block. Exactly one well-formed
    `Verdict:` line (CLEAN or BLOCKED) and one `Reviewed-HEAD:` line (40 lowercase hex) are required."""
    blocks = _verdict_blocks(text)
    if not blocks:
        raise ReviewError(f"no `{VERDICT_HEADER}` block in the review file")
    body = blocks[-1]
    verdicts = [line for line in body if line.startswith("Verdict:")]
    heads = [line for line in body if line.startswith("Reviewed-HEAD:")]
    if len(verdicts) != 1 or not VERDICT_LINE.match(verdicts[0]):
        raise ReviewError("the last verdict block needs exactly one `Verdict: CLEAN` or `Verdict: BLOCKED` line")
    if len(heads) != 1 or not HEAD_LINE.match(heads[0]):
        raise ReviewError("the last verdict block needs exactly one `Reviewed-HEAD: <40-character sha>` line")
    return VERDICT_LINE.match(verdicts[0]).group(1), HEAD_LINE.match(heads[0]).group(1)


def patch_id(root: Path, sha: str, base_ref: str, timeout: float = 30) -> str:
    """`git diff --binary <merge-base(base_ref, sha)> <sha> | git patch-id --verbatim`, first field; an empty
    string when git fails or there is no change (never matches a record)."""
    try:
        base = subprocess.run(["git", "merge-base", base_ref, sha], cwd=root, text=True, capture_output=True,
                              timeout=timeout)
        if base.returncode != 0 or not base.stdout.strip():
            return ""
        diff = subprocess.run(
            ["git", "diff", "--binary", "--no-ext-diff", "--no-textconv", base.stdout.strip(), sha],
            cwd=root, capture_output=True, timeout=timeout)
        if diff.returncode != 0 or not diff.stdout:
            return ""
        result = subprocess.run(["git", "patch-id", "--verbatim"], cwd=root, input=diff.stdout,
                                capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    fields = result.stdout.decode(errors="replace").split()
    return fields[0] if result.returncode == 0 and fields else ""


def review_path(root: Path, sha: str) -> Path:
    return gate_dir(root) / f"review-{sha}.json"


def review_matches(root: Path, pid: str) -> bool:
    """True when some review record is a CLEAN schema-1 record with exactly this patch id."""
    if not pid:
        return False
    for path in sorted(gate_dir(root).glob("review-*.json")):
        record = read_record(path)
        if (record and record.get("schema") == SCHEMA and record.get("verdict") == "CLEAN"
                and record.get("patch_id") == pid):
            return True
    return False


def branch_tip(root: Path, branch: str) -> str:
    sha = git_out(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
    if not sha:
        raise Stop(3, f"no local branch {branch}")
    return sha


def cmd_review_record(branch: str, review_file: str) -> int:
    root = checkout_root()
    sha = branch_tip(root, branch)
    try:
        text = Path(review_file).read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise Stop(3, f"cannot read the review file {review_file}: {exc}") from None
    try:
        verdict, reviewed = parse_verdict(text)
    except ReviewError as exc:
        raise Stop(3, str(exc)) from None
    if verdict != "CLEAN":
        raise Stop(3, f"the last verdict in {review_file} is {verdict}, not CLEAN")
    if reviewed != sha:
        raise Stop(3, f"the review covers {reviewed[:12]} but {branch} is at {sha[:12]}")
    pid = patch_id(root, sha, f"origin/{MAIN}")
    if not pid:
        raise Stop(3, f"cannot compute a patch id for {branch} against origin/{MAIN} (no changes, or no origin/{MAIN})")
    write_atomic(review_path(root, sha), {
        "schema": SCHEMA, "sha": sha, "branch": branch, "base_sha": git_out(root, "merge-base", f"origin/{MAIN}", sha),
        "patch_id": pid, "review_path": str(Path(review_file).resolve()), "verdict": "CLEAN",
        "recorded_at": now_iso(),
    })
    print(f"review recorded {sha[:7]} patch {pid[:12]}")
    return 0


def cmd_review_check(branch: str) -> int:
    root = checkout_root()
    sha = branch_tip(root, branch)
    if review_matches(root, patch_id(root, sha, f"origin/{MAIN}")):
        print("review ok")
        return 0
    print("no review record matches this change")
    return 3


def scan_findings(root: Path, rev_range: str) -> list[str]:
    """One `<commit12>:<path>:<line>: <message>` per finding of the range secret scan (allowlist from origin/main)."""
    allow = git(root, "show", f"origin/{MAIN}:{ALLOWLIST}")
    found = wf_lint_hygiene.scan_range(root, rev_range, allow.stdout if allow.returncode == 0 else "")
    return [f"{finding.location}: {finding.message}" for finding in found]


def cmd_scan(rev_range: str) -> int:
    findings = scan_findings(checkout_root(), rev_range)
    for line in findings:
        print(line)
    return 1 if findings else 0


def main(argv: list[str]) -> int:
    values: dict[str, str | None] = {"--sha": None, "--review": None}
    for flag in values:
        if flag in argv:
            index = argv.index(flag)
            if index + 1 >= len(argv):
                print(f"stronghold_gate.py: {flag} needs a value", file=sys.stderr)
                return 2
            values[flag] = argv[index + 1]
            argv = argv[:index] + argv[index + 2:]
    expect_sha, review_file = values["--sha"], values["--review"]
    commands = ("run", "precheck", "check", "status", "scan", "review-record", "review-check")
    if len(argv) != 2 or argv[0] not in commands or (review_file is not None) != (argv[0] == "review-record"):
        print("usage: stronghold_gate.py run|precheck|check|status|scan|review-check <arg> [--sha <sha>] | "
              "review-record <branch> --review <path>", file=sys.stderr)
        return 2
    command, arg = argv
    try:
        if command == "review-record":
            return cmd_review_record(arg, review_file or "")
        if command == "review-check":
            return cmd_review_check(arg)
        if command == "run":
            return cmd_run(arg, expect_sha)
        if command == "precheck":
            return cmd_precheck(arg)
        if command == "check":
            return cmd_check(arg)
        if command == "status":
            return cmd_status(arg)
        return cmd_scan(arg)
    except Stop as stop:
        print(f"stronghold-gate: {stop.message}", file=sys.stderr)
        return stop.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
