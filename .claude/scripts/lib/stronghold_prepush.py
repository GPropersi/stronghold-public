#!/usr/bin/env python3
"""Core of .claude/githooks/pre-push: the stronghold push rule (stdlib plus the stronghold lib modules).
Reads git's pre-push stdin lines `<local_ref> <local_sha> <remote_ref> <remote_sha>` and refuses (exit 1, one
`pre-push: refused:` line on stderr) any update of `main` that changes code without the records the gate and
the review leave. Fails closed: any exception, timeout or unreadable record is a refusal.

Trust model: the gate, review and landed records are plain files that attest a process, not an identity, and
this hook is an accident guard (it stops a wrong push by mistake), not a security boundary against someone
who can write the record folder or skip the hook.

Rule per ref update whose remote ref is refs/heads/main (lib/stronghold_paths.py decides docs vs code):
  1. a deleted main, a main with no remote sha, or a non-fast-forward is refused (docs-only ranges too);
  2. the range secret scan must be clean, docs-only ranges included (the hook is the backstop for every push);
  3. a range whose commits touch only `docs` paths is then allowed; otherwise either
     (a) a passing gate record exists for the gate tree of local_sha AND either a CLEAN review record has
         the patch id of local_sha, or a landed record has that gate tree (it passed both before), or
     (b) rollback: every `code` path of local_sha (same set, content and mode) equals that of
         previous_main_sha of the newest landed record.
A push of any other branch is refused from the primary clone and allowed from a linked worktree (backups).
Records live in <git-common-dir>/stronghold-gate/ (see lib/stronghold_gate.py).
Env: SP_GIT_TIMEOUT (30, every git call; the secret scan runs under the total timeout only), SP_TOTAL_TIMEOUT
(240, whole run).
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import stronghold_gate  # noqa: E402
import stronghold_paths  # noqa: E402
import wf_lint_hygiene  # noqa: E402

MAIN_REF = "refs/heads/main"
SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
GIT_TIMEOUT = float(os.environ.get("SP_GIT_TIMEOUT", "30"))
TOTAL_TIMEOUT = int(os.environ.get("SP_TOTAL_TIMEOUT", "240"))


class Deny(Exception):
    pass


def git(root: Path, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root, input=stdin,
                          capture_output=True, timeout=GIT_TIMEOUT)


def git_text(root: Path, *args: str) -> str:
    result = git(root, *args)
    if result.returncode != 0:
        raise Deny(f"git {' '.join(args[:2])} failed: {result.stderr.decode(errors='replace').strip()[:200]}")
    return result.stdout.decode(errors="replace").strip()


def is_zero(sha: str) -> bool:
    return bool(sha) and set(sha) == {"0"}


def is_primary(root: Path) -> bool:
    git_dir = git_text(root, "rev-parse", "--path-format=absolute", "--git-dir")
    common = git_text(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(git_dir) == os.path.realpath(common)


def changed_paths(root: Path, remote: str, local: str) -> list[str]:
    """Every path touched by any commit of remote..local (a merge commit against each parent)."""
    commits = git_text(root, "rev-list", f"{remote}..{local}")
    if not commits:
        return []
    result = git(root, "diff-tree", "--stdin", "-r", "-m", "--root", "--no-renames", "--name-only", "-z",
                 "--no-commit-id", stdin=(commits + "\n").encode())
    if result.returncode != 0:
        raise Deny("cannot list the paths of the pushed commits")
    return [p.decode(errors="surrogateescape") for p in result.stdout.split(b"\0") if p]


def scan_range(root: Path, remote: str, local: str) -> None:
    allow = git(root, "show", f"{remote}:{stronghold_gate.ALLOWLIST}")
    text = allow.stdout.decode(errors="replace") if allow.returncode == 0 else ""
    findings = wf_lint_hygiene.scan_range(root, f"{remote}..{local}", text)
    if findings:
        shown = "; ".join(f"{f.location}: {f.message}" for f in findings[:3])
        raise Deny(f"the pushed commits fail the secret scan ({len(findings)} finding(s): {shown})")


def code_entries(root: Path, sha: str) -> set[bytes] | None:
    """The `ls-tree -r` entries (mode, type, object, path) of every code-class path, or None if git fails."""
    result = git(root, "ls-tree", "-r", "-z", sha)
    if result.returncode != 0:
        return None
    kept = set()
    for entry in result.stdout.split(b"\0"):
        if entry and stronghold_paths.classify(entry.split(b"\t", 1)[-1].decode(errors="surrogateescape")) == "code":
            kept.add(entry)
    return kept


def landed_records(root: Path) -> list[dict]:
    return [record for _path, record in stronghold_gate.landed_files(root)]


def is_rollback(root: Path, local: str) -> bool:
    """Every code path of `local` equals that of previous_main_sha of the newest landed record."""
    dated = [r for r in landed_records(root) if isinstance(r.get("landed_at"), str)
             and isinstance(r.get("previous_main_sha"), str) and SHA.match(r["previous_main_sha"])]
    if not dated:
        return False
    previous = max(dated, key=lambda r: r["landed_at"])["previous_main_sha"]
    before, now = code_entries(root, previous), code_entries(root, local)
    return before is not None and now is not None and before == now


def check_records(root: Path, remote: str, local: str) -> None:
    try:
        tree = stronghold_paths.gate_tree(root, local)
    except RuntimeError as exc:
        raise Deny(str(exc)) from None
    gate = stronghold_gate.read_record(stronghold_gate.record_path(root, tree))
    if stronghold_gate.is_pass(gate, tree):
        if stronghold_gate.review_matches(root, stronghold_gate.patch_id(root, local, remote, GIT_TIMEOUT)):
            return
        if any(r.get("gate_tree") == tree for r in landed_records(root)):
            return
        missing = "a CLEAN review record for this change (run /git-push, which records the review)"
    else:
        missing = f"a passing gate record for tree {tree[:12]} (run stronghold-gate.sh run <branch>)"
    if is_rollback(root, local):
        return
    raise Deny(f"main would change code and there is no {missing}")


def check_ref(root: Path, primary: bool, remote_ref: str, local_sha: str, remote_sha: str) -> None:
    if remote_ref != MAIN_REF:
        if remote_ref.startswith("refs/heads/") and primary:
            raise Deny(f"pushing {remote_ref} from the primary clone is not allowed: push from a stronghold worktree")
        return
    if not SHA.match(local_sha) or is_zero(local_sha):
        raise Deny("deleting main is not allowed")
    if not SHA.match(remote_sha) or is_zero(remote_sha):
        raise Deny("the remote main sha is unknown, so the push cannot be verified")
    if git(root, "merge-base", "--is-ancestor", remote_sha, local_sha).returncode != 0:
        raise Deny("not a fast-forward of main (fetch and merge origin/main first)")
    scan_range(root, remote_sha, local_sha)
    paths = changed_paths(root, remote_sha, local_sha)
    if all(stronghold_paths.classify(p) == "docs" for p in paths):
        return
    check_records(root, remote_sha, local_sha)


def raise_timeout(_signum: int, _frame: object) -> None:
    raise TimeoutError(f"the pre-push check took longer than {TOTAL_TIMEOUT}s")


def run(lines: list[str]) -> None:
    root = Path(git_text(Path.cwd(), "rev-parse", "--show-toplevel"))
    primary = is_primary(root)
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            raise Deny(f"unreadable pre-push line: {line[:80]!r}")
        check_ref(root, primary, fields[2], fields[1], fields[3])


def main() -> int:
    signal.signal(signal.SIGALRM, raise_timeout)
    signal.alarm(TOTAL_TIMEOUT)
    try:
        run([line for line in sys.stdin.read().splitlines() if line.strip()])
    except Deny as exc:
        print(f"pre-push: refused: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unexpected
        print(f"pre-push: refused: internal error ({type(exc).__name__}: {str(exc)[:200]})", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
