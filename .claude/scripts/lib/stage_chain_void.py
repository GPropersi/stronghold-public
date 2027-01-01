"""`void-split`: set aside the unbuilt part of a plan's split so git-push can push the branch again (stdlib only).

One function (`void_split`) with two callers: the chain's `void-split` action (the chain then clears its split keys) and
`stage-chain.sh void-split <repo>/<plan> [--in-session]` for `split-pr` (see `cmd_void_split`). Parts already `pushed`
with an open PR, or `merged`, are never voided: the only edit to one is recording a `pushed` row whose PR GitHub confirms
merged as `merged`. An open original PR is closed first (comment, then close, never `--delete-branch`). Every refusal
leaves the plan folder exactly as it was.

Outcomes (`Outcome.kind`): `voided`, `nothing` (a retried repair finds nothing left to void), `held` (a part's PR is not
confirmed merged, or GitHub could not be asked: nothing changed, ask again later), `refused` (an unreadable manifest, a
`pushed` row with no PR number, disagreeing launch inputs, the in-session limit: nothing changed, the user is told).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import stage_chain_pr  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_result  # noqa: E402

EXIT_OK, EXIT_USAGE, EXIT_NO_PLAN, EXIT_REFUSED, EXIT_HELD = 0, 2, 3, 20, 25
GH_TIMEOUT = 60  # one `gh` call (lookup, comment, close) may take this long
IN_SESSION_LIMIT = 2  # marked `split-void/<epoch>/` folders after which an in-session heal stops
SAFE_ARG = stage_result.SAFE_ARG
HANDOFF_LINE = re.compile(r"^\W*(?P<key>repo-dir|branch)\W*?:\W*(?P<value>[A-Za-z0-9][A-Za-z0-9._/-]*)", re.IGNORECASE)
PR_LINE = re.compile(r"^[0-9]+$")
TO_VOID = ("planned", "built-and-verified")
MAX_LAUNCH_BYTES = 65536  # most of a handoff or manifest `read_launch_lines` reads
DEFAULT_BRANCH_NAMES = ("main", "master")  # always counted as a default branch, whatever `origin/HEAD` says


@dataclass
class Outcome:
    kind: str  # voided | nothing | held | refused
    message: str
    folder: str | None = None  # the `split-void/<epoch>` folder a void made


def read_launch_lines(path: Path) -> dict | None:
    """`{repo_dir, branch}` from the `repo-dir:` and `branch:` lines of a split handoff or manifest file (backticks and
    bullets tolerated), the first of each. None when the file cannot be read or names neither."""
    try:
        with path.open("rb") as handle:
            text = handle.read(MAX_LAUNCH_BYTES).decode()  # the lines sit at the top; a huge file is never read whole
    except (OSError, UnicodeDecodeError):
        return None
    found: dict = {}
    for line in text.splitlines():
        match = HANDOFF_LINE.match(line)
        if match and match["key"].lower().replace("-", "_") not in found:
            found[match["key"].lower().replace("-", "_")] = match["value"]
    return found or None


def verb_inputs(plan_path: Path) -> tuple[str, str] | str:
    """(repo_dir, branch) for the verb, from the manifest's `repo-dir:`/`branch:` lines and `split/split-handoff.md`; the
    reason text when a value is missing, two sources disagree or a value is not a plain argument."""
    split = plan_path.parent / "split"
    sources = [read_launch_lines(split / "split-manifest.md"), read_launch_lines(split / "split-handoff.md")]
    values: dict = {}
    for key in ("repo_dir", "branch"):
        seen = {part[key] for part in sources if isinstance(part, dict) and key in part}
        if len(seen) != 1:
            return f"the manifest and the handoff {'disagree on' if seen else 'do not name'} the {key.replace('_', ' ')}"
        value = next(iter(seen))
        if not SAFE_ARG.match(value):
            return f"the {key.replace('_', ' ')} is not a plain argument"
        values[key] = value
    return values["repo_dir"], values["branch"]


def status_word(row: dict) -> str:
    words = str(row.get("status", "")).strip().lower().split()
    return words[0] if words else ""


def data_line_indexes(lines: list[str]) -> tuple[int | None, list[int]]:
    """(status column, line index of every data row) of a manifest table, walked as `stage_result.read_manifest` does."""
    header: list[str] | None = None
    column: int | None = None
    found: list[int] = []
    for number, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            if header is not None and found:
                break
            continue
        cells = [cell.strip().strip("`").strip() for cell in line.strip().strip("|").split("|")]
        if header is None:
            if cells and cells[0].lower() == "part":
                header = [cell.lower() for cell in cells]
                column = header.index("status") if "status" in header else None
            continue
        if not "".join(cells).strip("-: "):
            continue
        found.append(number)
    return column, found


def rewritten_lines(path: Path, changes: dict[int, str]) -> list[str] | None:
    """The manifest's lines with `changes` {data row index: new status} applied, or None when the table cannot be
    walked the way `read_manifest` reads it (or the file cannot be read)."""
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    lines = text.split("\n")
    column, rows = data_line_indexes(lines)
    if column is None or any(index >= len(rows) for index in changes):
        return None
    for index, status in changes.items():
        parts = lines[rows[index]].split("|")
        if len(parts) < column + 3:
            return None
        ticked = parts[1 + column].strip().startswith("`")
        parts[1 + column] = f" `{status}` " if ticked else f" {status} "
        lines[rows[index]] = "|".join(parts)
    return lines


def rewrite_statuses(path: Path, changes: dict[int, str]) -> bool:
    """Atomically rewrite the manifest with `changes` {data row index: new status}. False (nothing written) when the table
    cannot be walked the way `read_manifest` reads it."""
    lines = rewritten_lines(path, changes)
    if lines is None:
        return False
    temp = path.parent / f".tmp-{os.getpid()}-{path.name}"
    try:
        temp.write_text("\n".join(lines))
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        return False
    return True


def pr_merged(reader: stage_chain_pr.PrReader, repo_dir: str, pr: int) -> bool | None:
    """True when GitHub says PR `pr` merged, False when it says open or closed unmerged, None when it could not be read."""
    try:
        answer = reader.read(repo_dir, pr, stage_chain_pr.timeout_for(None) or 60.0)
    except Exception as exc:  # noqa: BLE001 - a crash in the reader reads as "cannot tell"
        stage_result.log(f"void-split: PR {pr} could not be read ({type(exc).__name__})")
        return None
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, dict) or answer.get("exit") not in (0, 1, 3, 5):
        return None
    return answer.get("exit") == 0 and data.get("state") == "MERGED" and bool(data.get("merged_at"))


def gh(argv: list[str], cwd: Path) -> tuple[int, str]:
    rc, out, _err = stage_result.run_full([stage_result.gh_command(), *argv], cwd, GH_TIMEOUT)
    return rc, out


def is_default_branch(cwd: Path, branch: str) -> bool:
    """Is `branch` the repo's default branch (`origin/HEAD`, or one of DEFAULT_BRANCH_NAMES when it cannot be read)?"""
    rc, out, _err = stage_result.run_full(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd, GH_TIMEOUT)
    head = out.strip().removeprefix("origin/") if rc == 0 else ""
    return branch in DEFAULT_BRANCH_NAMES or branch == head


def open_pr_numbers(cwd: Path, branch: str) -> list[int] | None:
    """The numbers of the open PRs of this repo whose head is `branch` (a PR from a fork is never one); None when the
    lookup failed or printed anything else."""
    rc, out = gh(["pr", "list", "--head", branch, "--state", "open", "--json", "number,isCrossRepository",
                  "--jq", ".[] | select(.isCrossRepository | not) | .number"], cwd)
    if rc != 0:
        return None
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not all(PR_LINE.match(line) for line in lines):
        return None
    return [int(line) for line in lines]


def close_original_pr(cwd: Path, branch: str, plan: str) -> str | None:
    """Comment on, then close, every open PR of the original branch (the branch is kept). None when done or when there is
    none; the failure text when anything failed (nothing else has been changed by then)."""
    numbers = open_pr_numbers(cwd, branch)
    if numbers is None:
        return f"the open PRs of {branch} could not be listed"
    for number in numbers:
        body = (f"Closed so the change can be pushed again: `main` moved while {plan} was being split. The branch `{branch}` "
                "is kept, and this PR's review threads are saved under the plan's `split-void/` folder.\n")
        with tempfile.TemporaryDirectory() as folder:
            note = Path(folder) / "comment.md"
            note.write_text(body)
            rc, _out = gh(["pr", "comment", str(number), "--body-file", str(note)], cwd)
        if rc != 0:
            return f"PR {number} could not be commented on"
        rc, _out = gh(["pr", "close", str(number)], cwd)
        if rc != 0:
            return f"PR {number} could not be closed"
        stage_result.log(f"void-split: closed original PR {number} ({branch})")
    return None


def marked_folders(void_dir: Path) -> list[Path]:
    try:
        return sorted(child for child in void_dir.iterdir() if (child / "in-session").exists())
    except OSError:
        return []


def classify(rows: list[dict]) -> tuple[list[tuple[int, int | None]], list[int], bool]:
    """(pushed rows as (row index, PR number or None), row indexes to void, whether a row is merged)."""
    pushed = [(i, stage_result.pr_number(row.get("pr#"))) for i, row in enumerate(rows) if status_word(row) == "pushed"]
    to_void = [i for i, row in enumerate(rows) if status_word(row) in TO_VOID]
    return pushed, to_void, any(status_word(row) == "merged" for row in rows)


def void_split(bucket: str, name: str, repo_dir: str, branch: str, reader: stage_chain_pr.PrReader,
               in_session: bool = False) -> Outcome:
    """Void the unbuilt remainder of `<bucket>/<name>`'s split (see the module text). Never raises for a condition it
    knows; everything it refuses leaves the plan folder as it was."""
    plan = f"{bucket}/{name}"
    try:
        plan_path = stage_result.find_plan(bucket, name)
    except stage_result.Ambiguous as exc:
        return Outcome("refused", f"{plan}: {exc}")
    if plan_path is None:
        return Outcome("refused", f"{plan} was not found")
    cwd = stage_result.resolve_repo_dir(repo_dir)
    if cwd is None or not stage_result.SAFE_ARG.match(branch):
        return Outcome("refused", f"the repo directory {repo_dir!r} or branch {branch!r} is not a plain name, so nothing was voided")
    split_dir, void_dir = plan_path.parent / "split", plan_path.parent / "split-void"
    manifest = split_dir / "split-manifest.md"
    if not manifest.exists():
        stage_result.log(f"void-split: {plan} has no split manifest: nothing to void")
        return Outcome("nothing", "no split manifest: nothing left to void")
    rows = stage_result.read_manifest(plan_path)
    if not rows:
        return Outcome("refused", f"the split manifest of {plan} cannot be read, so nothing was voided")
    pushed, to_void, has_merged = classify(rows)
    if any(number is None for _i, number in pushed):
        return Outcome("refused", f"a pushed part of the {plan} split has no readable PR number, so nothing was voided")
    if in_session and len(marked_folders(void_dir)) >= IN_SESSION_LIMIT:
        return Outcome("refused", f"{plan} was already re-split in this session {IN_SESSION_LIMIT} times; stopping")
    stale: list[int] = []
    for index, number in pushed:
        state = pr_merged(reader, repo_dir, number)
        if state is not True:
            why = "is still open or closed unmerged" if state is False else "could not be read"
            stage_result.log(f"void-split: part PR {number} {why}: nothing voided")
            return Outcome("held", f"part PR {number} of the {plan} split {why}, so nothing was voided yet")
        stale.append(index)
    if not to_void and not stale:
        if not has_merged:
            stage_result.log(f"void-split: {plan} has no row to void")
        return Outcome("nothing", "no unbuilt part is left to void")
    if is_default_branch(cwd, branch):
        return Outcome("refused", f"{branch} is the default branch of {repo_dir}: its PRs are never closed, so nothing was voided")
    # every manifest rewrite the void will make is checked before the PR is closed, so a refusal leaves the PR open
    needed = {i: "merged" for i in stale}
    if stale or has_merged:
        needed.update({i: "void" for i in to_void})
    if needed and rewritten_lines(manifest, needed) is None:
        return Outcome("refused", f"the split manifest of {plan} cannot be rewritten, so nothing was voided")
    failed = close_original_pr(cwd, branch, plan)
    if failed:
        return Outcome("held", f"{failed}, so nothing was voided yet")
    if stale and not rewrite_statuses(manifest, {i: "merged" for i in stale}):
        return Outcome("refused", f"the split manifest of {plan} cannot be rewritten, so nothing was voided")
    rows = stage_result.read_manifest(plan_path) or []
    _pushed, to_void, has_merged = classify(rows)
    if not to_void and has_merged:
        return Outcome("nothing", "every part of the split is merged: nothing left to void")
    return _set_aside(plan, plan_path, split_dir, void_dir, rows, to_void, has_merged, in_session)


def _set_aside(plan: str, plan_path: Path, split_dir: Path, void_dir: Path, rows: list[dict], to_void: list[int],
               has_merged: bool, in_session: bool) -> Outcome:
    epoch = stage_result.now()
    target = void_dir / str(epoch)
    renamed = False
    try:
        void_dir.mkdir(parents=True, exist_ok=True)
        while target.exists():
            epoch += 1
            target = void_dir / str(epoch)
        if has_merged:
            shutil.copytree(split_dir, target)
            if to_void and not rewrite_statuses(split_dir / "split-manifest.md", {i: "void" for i in to_void}):
                shutil.rmtree(target, ignore_errors=True)
                return Outcome("refused", f"the split manifest of {plan} cannot be rewritten, so nothing was voided")
        else:
            os.rename(split_dir, target)
            renamed = True
            split_dir.mkdir()
            if (target / "flakes.md").is_file():
                shutil.copy2(target / "flakes.md", split_dir / "flakes.md")
        if in_session:
            (target / "in-session").touch()
    except OSError as exc:
        stage_result.log(f"void-split: {plan}: {type(exc).__name__}: {stage_result.mask(str(exc))[:160]}")
        if renamed:
            _restore_split(plan, split_dir, target)
        return Outcome("held", f"the split of {plan} could not be set aside ({type(exc).__name__}); it will be tried again")
    stage_result.log(f"void-split: {plan} set aside as {target.name}")
    return Outcome("voided", f"the unbuilt part of the {plan} split was set aside", str(target))


def _restore_split(plan: str, split_dir: Path, target: Path) -> None:
    """Put the split folder back after `_set_aside` failed once it had been renamed, so a held void changes nothing."""
    try:
        shutil.rmtree(split_dir, ignore_errors=True)  # the fresh, partly filled folder made after the rename
        os.rename(target, split_dir)
    except OSError as exc:
        stage_result.log(f"void-split: {plan}: the split folder could not be restored ({type(exc).__name__})")


def split_voided_event(chain_id: str | None, plan: str, outcome: Outcome, stamp: int) -> dict:
    event = {"ts": stamp, "event": "split-voided", "plan": plan, "folder": outcome.folder}
    if chain_id is not None:
        event["chain"] = chain_id
    return event


def cmd_void_split(args: argparse.Namespace, reader: stage_chain_pr.PrReader | None = None) -> int:
    """`stage-chain.sh void-split <repo>/<plan> [--in-session]`: 0 = voided or nothing to void, 20 = refused (nothing
    changed, the reason on stderr), 25 = held (a part's PR is open or GitHub could not be asked; nothing changed), 3 = no
    plan, 2 = usage."""
    try:
        bucket, name = stage_result.split_plan_arg(args.plan)
        plan_path = stage_result.find_plan(bucket, name)
    except stage_result.Usage as exc:
        print(f"stage-chain: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except stage_result.Ambiguous as exc:
        print(f"stage-chain: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if plan_path is None:
        print(f"stage-chain: no plan {bucket}/{name}", file=sys.stderr)
        return EXIT_NO_PLAN
    inputs = verb_inputs(plan_path)
    if isinstance(inputs, str):
        print(f"stage-chain: {inputs}; nothing was changed", file=sys.stderr)
        return EXIT_REFUSED
    outcome = void_split(bucket, name, inputs[0], inputs[1], reader or stage_chain_pr.RealPrReader(), args.in_session)
    print(f"void-split: {outcome.kind}: {outcome.message}")
    if outcome.kind in ("voided", "nothing"):
        if outcome.kind == "voided":
            store.append_events_quietly([split_voided_event(None, f"{bucket}/{name}", outcome, stage_result.now())])
        return EXIT_OK
    return EXIT_HELD if outcome.kind == "held" else EXIT_REFUSED
