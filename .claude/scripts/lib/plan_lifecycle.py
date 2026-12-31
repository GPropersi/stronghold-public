#!/usr/bin/env python3
"""Core of plan-lifecycle.sh: deterministic open -> completed lifecycle for the central plans store (stdlib only).

    plan_lifecycle.py [--stronghold <root>] <command> ...

Commands (<repo> is a sub-repo DIRECTORY name or `stronghold`, mapped to a bucket via the `Plans bucket` seam key):
  complete <repo> <topic> [--dry-run] [--close-issues]
                                        every topic-root plan must not say `finished: false` and at least one must say
                                        `finished: true`; `git mv` open/<topic> -> completed/<topic>. The topic's GitHub
                                        issues are closed here only for the stronghold (no PRs); a PR-based repo closes
                                        them through the PR's `Closes #N`, or pass --close-issues / run close-issues later.
  close-issues <repo> [<topic>] [--dry-run]
                                        close the OPEN GitHub issue of every completed plan (one topic or all). An issue
                                        also named by a plan still in open/, or by an OPEN PR's closing references, is
                                        left open. In a PR repo an issue is closed only once a MERGED PR is found for the
                                        plan's `branch:` or closing the issue (finished plans are archived before merging).
                                        A stronghold plan whose `branch:` starts with `stronghold/` keeps its issue open
                                        (here and in close-issues, audit) until a landing record names its branch and plan.
  close-plan <repo> <plan>              close that one plan's issue and run `reconcile --merged` for its topic (status
                                        `merged — landed <sha7> (date)`); works while the topic is still in open/. Exit 3
                                        when the plan's branch has not landed, 4 when the issue could not be closed.
  audit [<repo>]                        report drift, exit 1 when any: a completed plan whose issue is still open
                                        (ISSUE-OPEN) and a review-only open/ topic: no plan file, a push review, no research/mocks (ORPHAN). Info only: a
                                        closed issue on a still-open plan (ISSUE-CLOSED), an open issue awaiting an open
                                        PR (ISSUE-PENDING).
  sweep [<repo>] [--dry-run]            `git mv` every ORPHAN open/ topic to completed/ (skipped when completed/<topic> exists).
  reconcile <repo> [<topic>] [--merged] [--dry-run]
                                        keep master plans in sync with their sub-plans. For each master step (sub-plan found
                                        by its **Sub-plan:** link, else by frontmatter `branch:` equal to the step's **Branch:**)
                                        whose sub-plan says `finished: true`: tick the step's unmarked boxes and set
                                        **Status:** done (PR repos: `done — awaiting merge (date)`); a no-PR bucket also
                                        converts `(post-merge)` boxes. --merged (PR repos) also scans completed/ topics, looks
                                        up the sub-plan branch's merged PR via gh and sets `merged — PR #N (date, sha)`,
                                        ticking `(post-merge)` boxes. A sub-plan with `split_into:` (its branch was never
                                        pushed) is merged only when EVERY part PR is, and gets `merged — PRs #A–#B (date, sha)`.
                                        Never unticks; `(manual, post-merge)` is never touched.
                                        Exit 1 when a named topic matches no master step.
  next <repo> [<topic>]                 for each OPEN master plan, name the steps that can start now (every **Depends on:** item is
                                        satisfied, judged by the shared resolver in `plan_deps`: step, other-plan, plan and date
                                        items, each at its level) and the command for each: `/plan-creator` when the step has no
                                        sub-plan, `/run-plan` when it has an unfinished one, `/git-push` when its sub-plan is
                                        finished but unmerged. A step that cannot start gets a detail line: `waiting: step N on
                                        <target> (<status>; needs <level>)` (or `on after <date> (UTC)`), `blocked: step N by
                                        <text>` (an `event:` item or **Blocked by:**, cut at 80 chars) or `broken: step N:
                                        <reason>` (missing or unparseable line, bad reference, cycle; never startable).
                                        `reconcile --merged` prints the same block last.
  board [<repo>]                        every open master step across all repos in one lane (READY, IN FLIGHT, WAITING ON YOU,
                                        WAITING ON DATE, WAITING ON ANOTHER STEP, STANDALONE, BROKEN), decided by the plan_deps
                                        resolver, ready work first by how many steps it unblocks. First line is a summary
                                        `READY n | IN FLIGHT n | WAITING n | BROKEN n`; `Nothing open.` when empty. <repo> only
                                        filters which entries are listed; dependencies and `unblocks` span the whole store.
  backfill [--dry-run] [--only <rule>] [--force]
                                        idempotent migration of every plan in the store to the plan schema (rules a-g, see
                                        plan_backfill.py); skips dirty/untracked plan files unless --force; prints a per-rule summary.
  review-topic <repo> <name>            ensure plans/<bucket>/completed/<name>/{reviews,tmp} exists for a plan-less push
                                        review (an existing open/ or completed/ topic of that name is reused); prints its path.

A plan whose `github_issue_url` names a different repo than the bucket's `Repo slug` is ignored everywhere: a repo
that moved restarts issue numbering, so its recorded number could hit an unrelated issue in the new repo.

Env: PLAN_LIFECYCLE_GH  gh wrapper to run (default: gh-bot.sh beside this script's parent); it runs with the repo
                        directory as cwd because the bot installation is picked from the cwd's origin.
Exit: 0 ok | 1 audit found drift | 2 usage | 3 topic not finishable | 4 unavailable (missing bucket/topic/slug, gh failed)
      | 6 a plan file was locked or unwritable and skipped (non-fatal, rerun is safe)
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import plan_backfill  # noqa: E402
import plan_deps  # noqa: E402
import plan_mark  # noqa: E402
import plan_parse  # noqa: E402
import stronghold_landed  # noqa: E402
import wf_frontmatter  # noqa: E402
import wf_lint_base as base  # noqa: E402

STATES = ("open", "completed")
NUMBER_RE = re.compile(r"^[0-9]+$")
STEP_REPO_RE = re.compile(r"^([a-z0-9][a-z0-9_-]*):\s")
SLUG_RE = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$")
ISSUE_URL_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/[0-9]+")
GH_TIMEOUT = 90
NON_PLAN_TYPES = plan_backfill.NON_PLAN_TYPES

OK, DRIFT, USAGE, UNFINISHED, UNAVAILABLE, LOCKED = 0, 1, 2, 3, 4, 6


class Unavailable(Exception):
    pass


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.plans = root / "plans"
        self.ctx = base.Context(root, Path(os.environ.get("HOME", str(Path.home()))), base.load_config(root))
        self.gh = os.environ.get("PLAN_LIFECYCLE_GH") or str(LIB_DIR.parent / "gh-bot.sh")
        self._states: dict[str, dict[int, str]] = {}

    # --- repo / bucket resolution -------------------------------------------------------------

    def bucket_for(self, repo: str) -> str:
        if repo in self.ctx.cfg["fixed_buckets"]:
            return self.ctx.cfg["fixed_buckets"][repo]
        bucket = self.ctx.bucket_of(repo)
        if not bucket:
            raise Unavailable(f'missing seam key "Plans bucket" in {self.root / repo / "CLAUDE.md"}')
        return bucket

    def repo_dir_for_bucket(self, bucket: str) -> tuple[Path, str] | None:
        """(directory to run gh in, display name) for a bucket; None when no repo owns it."""
        if bucket in self.ctx.cfg["fixed_buckets"].values():
            return self.root, "stronghold"
        repo = self.ctx.repo_for_bucket(bucket)
        return (self.root / repo, repo) if repo else None

    def slug_for(self, bucket: str) -> str:
        found = self.repo_dir_for_bucket(bucket)
        if found is None:
            raise Unavailable(f"no repo owns the plans bucket `{bucket}`")
        directory, name = found
        if name == "stronghold":
            code, out = base.git(directory, "remote", "get-url", "origin")
            match = SLUG_RE.search(out.strip()) if code == 0 else None
            if not match:
                raise Unavailable("stronghold origin remote has no owner/repo slug")
            return match.group(1)
        slug = self.ctx.seam(name).token("Repo slug")
        if not slug:
            raise Unavailable(f'missing seam key "Repo slug" in {directory / "CLAUDE.md"}')
        return slug

    # --- plans --------------------------------------------------------------------------------

    def buckets(self, repo: str | None) -> list[str]:
        if repo:
            return [self.bucket_for(repo)]
        try:
            return sorted(p.name for p in self.plans.iterdir() if p.is_dir())
        except OSError:
            return []

    def topics(self, bucket: str, state: str) -> list[Path]:
        try:
            return sorted(p for p in (self.plans / bucket / state).iterdir() if p.is_dir())
        except OSError:
            return []

    @staticmethod
    def topic_markdown(topic: Path) -> list[Path]:
        """Every topic-root `*.md`, whatever its `type:` (unfiltered)."""
        return sorted(p for p in topic.glob("*.md") if p.is_file())

    @staticmethod
    def plan_files(topic: Path) -> list[Path]:
        """Topic-root markdown that counts as a plan: skips only the six explicit non-plan types
        (fail closed: untyped or unrecognised `type:` is a plan)."""
        return [p for p in Store.topic_markdown(topic) if wf_frontmatter.parse(p).get("type") not in NON_PLAN_TYPES]

    def issue_of(self, plan: Path, bucket: str) -> int | None:
        """The plan's issue number; None when absent or when its `github_issue_url` names a different repo
        than the bucket's (a repo that moved restarts numbering, so the number would hit an unrelated issue)."""
        meta = wf_frontmatter.parse(plan)
        value = meta.get("github_issue", "")
        if not NUMBER_RE.match(value):
            return None
        match = ISSUE_URL_RE.search(meta.get("github_issue_url", ""))
        if match and match.group(1).lower() != self.slug_for(bucket).lower():
            return None
        return int(value)

    def open_issue_numbers(self, bucket: str, ignore_topic: str | None = None) -> set[int]:
        found: set[int] = set()
        for topic in self.topics(bucket, "open"):
            if topic.name == ignore_topic:
                continue
            for plan in self.plan_files(topic):
                number = self.issue_of(plan, bucket)
                if number is not None:
                    found.add(number)
        return found

    # --- gh -----------------------------------------------------------------------------------

    def run_gh(self, bucket: str, *args: str) -> str:
        found = self.repo_dir_for_bucket(bucket)
        if found is None:
            raise Unavailable(f"no repo owns the plans bucket `{bucket}`")
        try:
            result = subprocess.run(
                [self.gh, *args], cwd=found[0], text=True, capture_output=True, check=False, timeout=GH_TIMEOUT
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable(f"gh could not run for {found[1]}: {exc}") from exc
        if result.returncode != 0:
            raise Unavailable(f"gh {' '.join(args[:2])} failed for {found[1]}: {(result.stderr or result.stdout).strip()}")
        return result.stdout

    def issue_states(self, bucket: str) -> dict[int, str]:
        if bucket not in self._states:
            slug = self.slug_for(bucket)
            out = self.run_gh(bucket, "issue", "list", "--repo", slug, "--state", "all", "--limit", "5000", "--json", "number,state")
            try:
                self._states[bucket] = {int(row["number"]): str(row["state"]).upper() for row in json.loads(out or "[]")}
            except (ValueError, KeyError, TypeError) as exc:
                raise Unavailable(f"unparsable issue list for {bucket}: {exc}") from exc
        return self._states[bucket]

    def pr_held(self, bucket: str) -> dict[int, int]:
        """issue number -> number of an OPEN PR that will close it on merge (none for a no-PR bucket)."""
        if bucket in self.ctx.cfg["fixed_buckets"].values():
            return {}
        out = self.run_gh(bucket, "pr", "list", "--repo", self.slug_for(bucket), "--state", "open", "--limit", "500", "--json", "number,closingIssuesReferences")
        held: dict[int, int] = {}
        try:
            for pr in json.loads(out or "[]"):
                for ref in pr.get("closingIssuesReferences") or []:
                    held.setdefault(int(ref["number"]), int(pr["number"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise Unavailable(f"unparsable PR list for {bucket}: {exc}") from exc
        return held

    def merged_evidence(self, bucket: str) -> tuple[set[str], set[int]] | None:
        """(head branches, closing-reference issue numbers) of MERGED PRs; None for a no-PR bucket."""
        if bucket in self.ctx.cfg["fixed_buckets"].values():
            return None
        out = self.run_gh(bucket, "pr", "list", "--repo", self.slug_for(bucket), "--state", "merged", "--limit", "1000", "--json", "number,headRefName,closingIssuesReferences")
        branches: set[str] = set()
        issues: set[int] = set()
        try:
            for pr in json.loads(out or "[]"):
                if pr.get("headRefName"):
                    branches.add(str(pr["headRefName"]))
                issues.update(int(ref["number"]) for ref in pr.get("closingIssuesReferences") or [])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise Unavailable(f"unparsable merged PR list for {bucket}: {exc}") from exc
        return branches, issues

    def close_issue(self, bucket: str, number: int, why: str) -> None:
        self.run_gh(bucket, "issue", "close", str(number), "--repo", self.slug_for(bucket), "--reason", "completed", "--comment", why)
        self._states.get(bucket, {})[number] = "CLOSED"

    # --- moves --------------------------------------------------------------------------------

    def move(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        code, _ = base.git(self.root, "mv", str(src), str(dst))
        if code != 0:
            src.rename(dst)


def master_phases_merged(plan: Path, no_pr: bool) -> bool:
    """True for a real master whose every phase step (numbered or lettered) carries a merged `**Status:**`.

    A master has no branch, and its umbrella issue is closed by no PR of its own (a split final phase closes only its
    own sub-issue), so `close_for_plans` accepts this as the merge evidence the branch/closing-reference check lacks.
    """
    doc = plan_parse.parse_plan(plan)
    if plan_parse.reconcile_skip_reason(doc, plan) is not None:
        return False
    try:
        lines = plan.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    phases = [s for s in (*doc.steps, *lettered_steps(lines)) if s.sub_plan_link is not None or s.branch is not None]
    return bool(phases) and all(step_settled(s, plan_deps.step_no_pr(no_pr, plan, doc, s)) for s in phases)


def close_for_plans(
    store: Store, bucket: str, plans: list[tuple[Path, int]], dry_run: bool, ignore_topic: str | None = None
) -> tuple[int, int]:
    """Close the open issue of each (plan, number); returns (closed, failed)."""
    states = store.issue_states(bucket)
    held_open = store.open_issue_numbers(bucket, ignore_topic)
    held_by_pr = store.pr_held(bucket)
    merged = store.merged_evidence(bucket)
    closed = failed = 0
    done: set[int] = set()
    for plan, number in plans:
        if number in done:
            continue
        done.add(number)
        state = states.get(number)
        if state is None:
            print(f"issue    #{number} not found ({plan.relative_to(store.root)})")
            failed += 1
        elif state != "OPEN":
            print(f"issue    #{number} already {state.lower()}")
        elif number in held_open:
            print(f"issue    #{number} left open: a plan still in open/ names it")
        elif number in held_by_pr:
            print(f"issue    #{number} left open: PR #{held_by_pr[number]} will close it on merge")
        elif (
            merged is not None
            and number not in merged[1]
            and wf_frontmatter.parse(plan).get("branch", "") not in merged[0]
            and not master_phases_merged(plan, False)
        ):
            print(f"issue    #{number} left open: no merged PR found for its branch or issue")
        elif dry_run:
            print(f"issue    #{number} would be closed ({plan.parent.parent.name}/{plan.parent.name}/{plan.stem})")
        else:
            why = f"Closing: plan `{plan.parent.name}/{plan.stem}` is finished and archived under plans/{bucket}/completed/."
            try:
                store.close_issue(bucket, number, why)
                print(f"issue    #{number} closed")
                closed += 1
            except Unavailable as exc:
                print(f"issue    #{number} NOT closed: {exc}", file=sys.stderr)
                failed += 1
    return closed, failed


def awaits_landing(store: Store, bucket: str, plan: Path) -> bool:
    """A stronghold plan with a `stronghold/` branch whose landing record does not exist yet: its issue stays open."""
    return plan_deps.plan_awaits_landing(
        bucket, plan.stem, plan, plan_parse.parse_plan(plan), bucket in store.ctx.cfg["fixed_buckets"].values()
    )


def completed_plans(store: Store, bucket: str, topic_name: str | None) -> list[tuple[Path, int]]:
    out: list[tuple[Path, int]] = []
    for topic in store.topics(bucket, "completed"):
        if topic_name and topic.name != topic_name:
            continue
        for plan in store.plan_files(topic):
            if wf_frontmatter.parse(plan).get("finished") is False:
                continue
            if awaits_landing(store, bucket, plan):
                print(f"issue    {plan.stem} left open: its branch has not landed on main yet")
                continue
            number = store.issue_of(plan, bucket)
            if number is not None:
                out.append((plan, number))
    return out


# --- commands ---------------------------------------------------------------------------------


def cmd_complete(store: Store, args: argparse.Namespace) -> int:
    bucket = store.bucket_for(args.repo)
    src = store.plans / bucket / "open" / args.topic
    dst = store.plans / bucket / "completed" / args.topic
    if not src.is_dir():
        raise Unavailable(f"no open topic {src.relative_to(store.root)}")
    if dst.exists():
        raise Unavailable(f"{dst.relative_to(store.root)} already exists; merge by hand")
    plans = store.plan_files(src)
    states = {p: wf_frontmatter.parse(p).get("finished") for p in plans}
    unfinished = [p.name for p, v in states.items() if v is False]
    if unfinished:
        print("not finishable: finished: false in " + ", ".join(unfinished), file=sys.stderr)
        return UNFINISHED
    if not any(v is True for v in states.values()):
        print("not finishable: no plan in the topic says `finished: true`", file=sys.stderr)
        return UNFINISHED
    for p, v in states.items():
        if v is None:
            print(f"note     {p.name} has no `finished:` line; ignored")
    pairs = []
    for p in plans:
        if (n := store.issue_of(p, bucket)) is None:
            continue
        if awaits_landing(store, bucket, p):  # the landing closes it (`close-plan`), never this finish
            print(f"issue    #{n} left open: {p.stem}'s branch has not landed on main yet")
            continue
        pairs.append((dst / p.name, n))
    if args.dry_run:
        print(f"would move {src.relative_to(store.root)} -> {dst.relative_to(store.root)}")
    else:
        store.move(src, dst)
        print(f"moved    {src.relative_to(store.root)} -> {dst.relative_to(store.root)}")
    no_pr_bucket = bucket in store.ctx.cfg["fixed_buckets"].values()
    if pairs and not (no_pr_bucket or args.close_issues):
        print("note     issues are closed by the PR's `Closes #N` on merge; run `close-issues` afterwards for any left open")
    elif pairs:
        try:
            _, failed = close_for_plans(store, bucket, pairs, args.dry_run, ignore_topic=args.topic)
        except Unavailable as exc:
            print(f"plan-lifecycle: {exc}", file=sys.stderr)
            failed = 1
        if failed:
            print(f"moved, but issue closing failed: rerun `plan-lifecycle.sh close-issues {args.repo} {args.topic}`", file=sys.stderr)
            return UNAVAILABLE
    return OK


def cmd_close_issues(store: Store, args: argparse.Namespace) -> int:
    bucket = store.bucket_for(args.repo)
    pairs = completed_plans(store, bucket, args.topic)
    if not pairs:
        print("no completed plans with a github_issue")
        return OK
    _, failed = close_for_plans(store, bucket, pairs, args.dry_run)
    return UNAVAILABLE if failed else OK


def find_plan_file(store: Store, bucket: str, name: str) -> tuple[Path, str] | None:
    """(plan file, state) of the plan named `name` (stem, open before completed); None when unknown or ambiguous."""
    for state in STATES:
        found = [p for topic in store.topics(bucket, state) for p in store.plan_files(topic) if p.stem == name]
        if len(found) == 1:
            return found[0], state
        if found:
            return None
    return None


def cmd_close_plan(store: Store, args: argparse.Namespace) -> int:
    """Close one landed plan's issue and update its master status, while its topic is still in `open/`.

    Needs the plan's landing record (branch and plan both match); without one nothing is closed or marked. A failed
    issue close exits 4 so the caller can print the retry; the status update is a separate, idempotent reconcile."""
    bucket = store.bucket_for(args.repo)
    found = find_plan_file(store, bucket, args.plan)
    if found is None:
        print(f"close-plan: no single plan named `{args.plan}` in {bucket}", file=sys.stderr)
        return USAGE
    plan, state = found
    if awaits_landing(store, bucket, plan):
        print(f"close-plan: {args.plan} has not landed on main (no landing record for its branch and plan): nothing closed", file=sys.stderr)
        return UNFINISHED
    number = store.issue_of(plan, bucket)
    failed = 0
    if number is None:
        print(f"issue    {args.plan} has no usable github_issue; nothing to close")
    else:
        try:
            _, failed = close_for_plans(store, bucket, [(plan, number)], False,
                                        ignore_topic=plan.parent.name if state == "open" else None)
        except Unavailable as exc:
            print(f"plan-lifecycle: {exc}", file=sys.stderr)
            failed = 1
    reconciled = cmd_reconcile(store, argparse.Namespace(repo=args.repo, topic=plan.parent.name, merged=True, dry_run=False))
    if failed:
        print(f"close-plan: issue not closed: rerun `plan-lifecycle.sh close-plan {args.repo} {args.plan}`", file=sys.stderr)
        return UNAVAILABLE
    return LOCKED if reconciled == LOCKED else OK


PLAN_IN_PROGRESS_DIRS = ("research", "mocks", "mockup", "mockups")


def has_files(directory: Path) -> bool:
    return directory.is_dir() and any(p.is_file() for p in directory.rglob("*"))


def is_review_only(topic: Path) -> bool:
    """No plan file, a push review on disk, and no research/mocks (those mean a plan is still being written)."""
    return (
        not Store.topic_markdown(topic)
        and has_files(topic / "reviews")
        and not any(has_files(topic / name) for name in PLAN_IN_PROGRESS_DIRS)
    )


def orphans(store: Store, bucket: str) -> list[Path]:
    return [t for t in store.topics(bucket, "open") if is_review_only(t)]


def cmd_audit(store: Store, args: argparse.Namespace) -> int:
    drift = unavailable = 0
    for bucket in store.buckets(args.repo):
        for topic in orphans(store, bucket):
            print(f"ORPHAN        {bucket}: open/{topic.name} is review-only, no plan (sweep it to completed/)")
            drift += 1
        wanted = [(p, n, "completed") for p, n in completed_plans(store, bucket, None)]
        wanted += [(p, n, "open") for t in store.topics(bucket, "open") for p in store.plan_files(t) if (n := store.issue_of(p, bucket)) is not None]
        if not wanted:
            continue
        try:
            states = store.issue_states(bucket)
        except Unavailable as exc:
            print(f"UNAVAILABLE   {bucket}: {exc}")
            unavailable += 1
            continue
        held_open = store.open_issue_numbers(bucket)
        try:
            held_by_pr = store.pr_held(bucket)
        except Unavailable as exc:
            print(f"UNAVAILABLE   {bucket}: {exc}")
            unavailable += 1
            continue
        for plan, number, state in wanted:
            where = f"{bucket}: {state}/{plan.parent.name}/{plan.stem} -> #{number}"
            issue = states.get(number)
            if issue is None:
                print(f"ISSUE-MISSING {where} not found in the repo")
            elif state == "completed" and issue == "OPEN" and number in held_by_pr:
                print(f"ISSUE-PENDING {where} awaits PR #{held_by_pr[number]}")
            elif state == "completed" and issue == "OPEN" and number not in held_open:
                print(f"ISSUE-OPEN    {where} is still open")
                drift += 1
            elif state == "open" and issue == "CLOSED":
                print(f"ISSUE-CLOSED  {where} is closed but the plan is still open")
    print(f"audit: {drift} drift finding(s), {unavailable} bucket(s) unavailable")
    return DRIFT if drift else (UNAVAILABLE if unavailable else OK)


def cmd_sweep(store: Store, args: argparse.Namespace) -> int:
    skipped = 0
    for bucket in store.buckets(args.repo):
        for topic in orphans(store, bucket):
            dst = store.plans / bucket / "completed" / topic.name
            if dst.exists():
                print(f"skipped  {topic.relative_to(store.root)}: {dst.relative_to(store.root)} exists", file=sys.stderr)
                skipped += 1
            elif args.dry_run:
                print(f"would move {topic.relative_to(store.root)} -> {dst.relative_to(store.root)}")
            else:
                store.move(topic, dst)
                print(f"moved    {topic.relative_to(store.root)} -> {dst.relative_to(store.root)}")
    return UNAVAILABLE if skipped else OK


def cmd_review_topic(store: Store, args: argparse.Namespace) -> int:
    bucket = store.bucket_for(args.repo)
    if not re.match(r"^[a-z0-9][a-z0-9._-]*$", args.name):
        print(f"review-topic: invalid topic name `{args.name}`", file=sys.stderr)
        return USAGE
    for state in STATES:
        existing = store.plans / bucket / state / args.name
        if existing.is_dir():
            (existing / "reviews").mkdir(exist_ok=True)
            print(existing)
            return OK
    target = store.plans / bucket / "completed" / args.name
    (target / "reviews").mkdir(parents=True)
    (target / "tmp").mkdir()
    print(target)
    return OK


# --- reconcile --------------------------------------------------------------------------------

UNTICKED_RE = re.compile(r"^[ \t]*- \[ \]")
MARKER_RE = re.compile(r"^([ \t]*- \[)[ xX~]")
NON_BRANCHES = ("", "main", "none")


def split_pr_numbers(plan: Path) -> list[int]:
    """PR numbers in a plan's `split_into:` frontmatter key (inline list or block of `pr:`/bare items)."""
    lines = plan.read_text().splitlines()
    if not lines or lines[0].rstrip() != "---":
        return []
    chunk: list[str] = []
    capturing = False
    for line in lines[1:]:
        if line.rstrip() == "---":
            break
        if line.startswith("split_into:"):
            capturing = True
            chunk.append(line.split(":", 1)[1])
        elif capturing and line[:1] in (" ", "\t"):
            chunk.append(line)
        else:
            capturing = False
    text = "\n".join(chunk)
    # Prefer explicit PR references: a bare-digit fallback also grabs the `4` of `ORG` in a URL or the `5` of `5 PRs`.
    found = (
        re.findall(r"\bpr:\s*(\d+)", text)
        or re.findall(r"(?:/pull/|#)(\d+)", text)
        or re.findall(r"\d+", text)
    )
    return sorted({int(n) for n in found})


AUTO_DONE_RE = re.compile(r"^done(?: — awaiting merge \(\d{4}-\d{2}-\d{2}\))?$")


def hand_written_detail(status: str) -> str:
    """What a person wrote after `done` on a master step's Status line ('' for the script's own `done` forms)."""
    status = status.strip()
    if AUTO_DONE_RE.match(status):
        return ""
    detail = status[len("done"):].strip(" —-")
    if detail.startswith("(") and detail.endswith(")") and detail.count("(") == 1:
        detail = detail[1:-1].strip()
    return detail


def pr_label(numbers: list[int]) -> str:
    if len(numbers) == 1:
        return f"PR #{numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"PRs #{numbers[0]}–#{numbers[-1]}"
    return "PRs " + ", ".join(f"#{n}" for n in numbers)


def field_line(lines: list[str], step: plan_parse.Step, regex: re.Pattern) -> int | None:
    """1-based line of the first `regex` match inside the step body, outside fenced code blocks."""
    fence: str | None = None
    for number in range(step.start + 1, min(step.end, len(lines)) + 1):
        line = lines[number - 1]
        fenced = plan_parse.FENCE_RE.match(line)
        if fence is not None:
            if fenced and fenced.group(1)[0] == fence[0] and len(fenced.group(1)) >= len(fence):
                fence = None
            continue
        if fenced:
            fence = fenced.group(1)
            continue
        if regex.match(line):
            return number
    return None


class Reconciler:
    def __init__(self, store: Store, bucket: str, merged: bool, dry_run: bool) -> None:
        self.store = store
        self.bucket = bucket
        self.merged = merged
        self.dry_run = dry_run
        self.matched = 0
        self.lookups_ok = 0
        self.lookups_failed = 0
        self.today = datetime.date.today().isoformat()
        self._sub_lines: dict[Path, list[str]] = {}
        self._sub_dirty: set[Path] = set()
        self._lookups: dict[str, dict | None] = {}
        # phase: "live" prints directly; "record" (unlocked prefetch) is silent and leaves no sub-plan state; "lock"
        # (inside locked_rewrite) buffers prints and never calls gh; "quiet" is silent.
        self.phase = "live"
        self._buffer: list[tuple[str, bool]] = []
        self._stamped: list[tuple[Path, int, str]] = []  # (master, step number, ts) of `**Done:**` stamps inserted under the lock
        self.lock_failed = False

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.store.root))
        except ValueError:
            return str(path)

    def say(self, message: str, err: bool = False) -> None:
        if self.phase in ("record", "quiet"):
            return
        if self.phase == "lock":
            self._buffer.append((message, err))
            return
        print(message, file=sys.stderr if err else sys.stdout)

    def locked(self, path: Path, fn) -> bool:
        """locked_rewrite with buffered prints; a lock failure or vanished file is a stderr note and a skip."""
        self._buffer = []
        self._stamped = []
        dirty_before = set(self._sub_dirty)
        try:
            wrote = plan_mark.locked_rewrite(path, fn)
        except plan_mark.LockError as exc:
            self.lock_failed = True
            self._sub_dirty = dirty_before
            self._stamped = []
            print(f"note     {self.rel(path)}: locked or unwritable, skipped ({exc}); rerun to converge", file=sys.stderr)
            return False
        except FileNotFoundError:
            self._sub_dirty = dirty_before
            self._stamped = []
            print(f"note     {self.rel(path)}: vanished before the locked re-read; skipped", file=sys.stderr)
            return False
        finally:
            self.phase = "live"
        buffered, self._buffer = self._buffer, []
        for message, err in buffered:
            print(message, file=sys.stderr if err else sys.stdout)
        stamped, self._stamped = self._stamped, []
        if wrote and stamped:
            self.log_done(stamped)
        return wrote

    def log_done(self, stamped: list[tuple[Path, int, str]]) -> None:
        """Append the `**Done:**` events for stamps just written; a failure is a stderr line, never a lock failure."""

        def build() -> list[dict]:
            records: list[dict] = []
            for master, number, ts in stamped:
                records.extend(plan_mark.activity_records(master, number, "done", ts))
            return records

        plan_mark.log_activity("plan-lifecycle", self.store.plans, build)

    def tick(self, lines: list[str], path: Path, box: plan_parse.Box) -> bool:
        if not UNTICKED_RE.match(lines[box.line - 1]):
            return False
        lines[box.line - 1] = MARKER_RE.sub(r"\1x", lines[box.line - 1], count=1)
        verb = "would tick" if self.dry_run else "ticked    "
        self.say(f"{verb}{' ' if self.dry_run else ''}{self.rel(path)}:{box.line} {box.text}")
        return True

    def sub_lines(self, path: Path) -> list[str]:
        if path not in self._sub_lines:
            self._sub_lines[path] = path.read_text(encoding="utf-8").splitlines()
        return self._sub_lines[path]

    def find_sub(self, master: Path, step: plan_parse.Step) -> Path | None:
        # Keep in step with plan_mark.match_master_step (the roll-up's reimplementation: plan_lifecycle imports
        # plan_mark, so it cannot import this). This scans only the master's own topic folder, so the two can differ
        # for cross-topic masters.
        link = step.sub_plan_link
        if link and link != "none":
            found = plan_parse.resolve_link(master, link)
            if found.kind == "dangling":
                self.say(f"note     {self.rel(master)}: step {step.n} sub-plan link `{link}` is dangling; left untouched")
                return None
            return found.path if found.path is not None and found.path.is_file() else None
        branch = step.branch
        if branch is None or branch in NON_BRANCHES:
            return None
        for candidate in Store.plan_files(master.parent):
            if candidate != master and plan_parse.parse_plan(candidate).frontmatter.get("branch") == branch:
                return candidate
        return None

    def sub_bucket(self, sub: Path) -> str:
        """The plans bucket a sub-plan lives in (a master's phase may sit in another repo's bucket)."""
        try:
            return sub.relative_to(self.store.plans).parts[0]
        except (ValueError, IndexError):
            return self.bucket

    def links_into(self, master: Path, bucket: str) -> bool:
        """True when a phase of `master` links a sub-plan that lives in `bucket` (read-only, silent on a dangling link)."""
        if plan_parse.reconcile_skip_reason(plan_parse.parse_plan(master), master) is not None:
            return False
        for step in plan_parse.parse_plan(master).steps:
            link = step.sub_plan_link
            if not link or link == "none":
                continue
            found = plan_parse.resolve_link(master, link)
            if found.path is not None and self.sub_bucket(found.path) == bucket:
                return True
        return False

    def merged_pr(self, branch: str, bucket: str) -> dict | None:
        key = f"{bucket}:{branch}"
        if key in self._lookups:
            return self._lookups[key]
        if self.phase == "lock":  # gh never runs under the lock: treat a miss as no hit, next run picks it up
            self.say(f"note     merged-PR lookup for `{branch}` was not prefetched (plan changed); skipped this run", err=True)
            return None
        found: dict | None = None
        try:
            out = self.store.run_gh(
                bucket, "pr", "list", "--repo", self.store.slug_for(bucket), "--head", branch,
                "--state", "merged", "--limit", "20", "--json", "number,mergedAt,mergeCommit",
            )
            rows = [r for r in json.loads(out or "[]") if r.get("mergedAt")]
            found = max(rows, key=lambda r: str(r["mergedAt"])) if rows else None
            self.lookups_ok += 1
        except (Unavailable, ValueError, TypeError, AttributeError) as exc:
            print(f"note     merged-PR lookup for `{branch}` failed: {exc}", file=sys.stderr)
            self.lookups_failed += 1
        self._lookups[key] = found
        return found

    def landed_hit(self, sub: Path, bucket: str, branch: str) -> dict | None:
        """The `merged_pr`-shaped answer for a landing-gated plan: its landing record, read in place of a PR lookup."""
        record = stronghold_landed.landing_for(self.store.root, branch, f"{bucket}/{sub.stem}")
        if record is None:
            return None
        self.lookups_ok += 1
        return {"number": 0, "label": f"landed {str(record.get('sha') or '')[:7]}",
                "mergedAt": record.get("landed_at") or "", "mergeCommit": {"oid": ""}}

    def merged_split(self, prs: list[int], bucket: str) -> dict | None:
        key = f"{bucket}:split:" + ",".join(map(str, prs))
        if key in self._lookups:
            return self._lookups[key]
        if self.phase == "lock":
            self.say(f"note     split-PR lookup for {prs} was not prefetched (plan changed); skipped this run", err=True)
            return None
        found: dict | None = None
        try:
            rows = []
            for number in prs:
                out = self.store.run_gh(
                    bucket, "pr", "view", str(number), "--repo", self.store.slug_for(bucket),
                    "--json", "number,mergedAt,mergeCommit",
                )
                rows.append(json.loads(out or "{}"))
            if rows and all(r.get("mergedAt") for r in rows):
                last = max(rows, key=lambda r: str(r["mergedAt"]))
                found = {**last, "label": pr_label(sorted(prs))}
            self.lookups_ok += 1
        except (Unavailable, ValueError, TypeError, AttributeError) as exc:
            print(f"note     split-PR lookup for {prs} failed: {exc}", file=sys.stderr)
            self.lookups_failed += 1
        self._lookups[key] = found
        return found

    def convert_post_merge(self, lines: list[str], path: Path, boxes: list[plan_parse.Box]) -> bool:
        changed = False
        for box in boxes:
            if box.state == "post-merge" and self.tick(lines, path, box):
                changed = True
        return changed

    def set_status(self, lines: list[str], master: Path, step: plan_parse.Step, value: str) -> None:
        text = f"**Status:** {value}"
        number = field_line(lines, step, plan_parse.STATUS_RE)
        if number is not None:
            lines[number - 1] = text
        else:
            after = field_line(lines, step, plan_parse.BRANCH_RE) or field_line(lines, step, plan_parse.SUBPLAN_RE) or step.start
            lines.insert(after, text)
            number = after + 1
        verb = "would set " if self.dry_run else "status    "
        self.say(f"{verb}{self.rel(master)}:{number} {value}")

    def stamp_done(self, master: Path, step: plan_parse.Step, lines: list[str]) -> None:
        """Add `**Done:**` to the step when absent (a malformed existing stamp is a note, never an abort)."""
        ts = plan_mark.now_stamp()
        try:
            stamped = plan_mark.stamp_step("\n".join(lines), step.n, "done", ts)
        except (plan_mark.MalformedStamp, plan_mark.PlanNotFound) as exc:
            self.say(f"note     {self.rel(master)}: step {step.n} **Done:** stamp skipped: {exc}", err=True)
            return
        if stamped is not None:
            lines[:] = stamped.split("\n")
            if self.phase == "lock":  # raw fact only; the record is built after the write, outside the lock
                self._stamped.append((master, step.n, ts))

    def reconcile_step(self, master: Path, step: plan_parse.Step, lines: list[str]) -> bool:
        sub = self.find_sub(master, step)
        if sub is None:
            return False
        sub_doc = plan_parse.parse_plan(sub)
        if sub_doc.finished is not True:
            return False
        sub_boxes = [b for s in sub_doc.steps for b in s.boxes] + sub_doc.stray_boxes
        # The PR flow and the gh repo follow the sub-plan's bucket, not the master's: a stronghold master can hold a
        # phase whose work merged by PR in a sub-repo.
        sub_bucket = self.sub_bucket(sub)
        no_pr = sub_bucket in self.store.ctx.cfg["fixed_buckets"].values()
        # A landing-gated step (a `stronghold/` branch) is not done-and-merged at once: it waits for its landing record.
        gated = no_pr and not plan_deps.step_no_pr(True, master, plan_parse.parse_plan(master), step)
        no_pr = no_pr and not gated
        current = step.status
        new_status: str | None = None
        if current is None or current.startswith(("todo", "in-progress")):
            new_status = "done" if no_pr else f"done — awaiting merge ({self.today})"
        effective = new_status or current or ""
        convert = no_pr
        if self.merged and not no_pr and effective.startswith(("done", "merged", "deployed", "live-checked")):
            settled = effective.startswith(("merged", "deployed", "live-checked")) and not any(
                b.state == "post-merge" for b in [*step.boxes, *sub_boxes]
            )
            branch = str(sub_doc.frontmatter.get("branch") or step.branch or "")
            split_prs = split_pr_numbers(sub)
            if settled:
                hit = None
            elif gated:
                hit = self.landed_hit(sub, sub_bucket, branch)
            elif split_prs:
                hit = self.merged_split(split_prs, sub_bucket)
            else:
                hit = None if branch in NON_BRANCHES else self.merged_pr(branch, sub_bucket)
            if hit is not None:
                convert = True
                if effective.startswith("done"):
                    commit = (hit.get("mergeCommit") or {}).get("oid") or ""
                    sha = f", {commit[:7]}" if commit else ""
                    label = hit.get("label") or f"PR #{hit['number']}"
                    new_status = f"merged — {label} ({str(hit['mergedAt'])[:10]}{sha})"
                    detail = hand_written_detail(effective)
                    if detail:  # only the done/merged signal changes; what a person wrote about the phase stays
                        new_status += f" — {detail}"
        changed = False
        for box in step.boxes:
            if box.state == "open" and self.tick(lines, master, box):
                changed = True
        if convert:
            changed = self.convert_post_merge(lines, master, step.boxes) or changed
            sub_lines = self.sub_lines(sub)
            if self.convert_post_merge(sub_lines, sub, sub_boxes):
                self._sub_dirty.add(sub)
        if new_status is not None:
            self.set_status(lines, master, step, new_status)
            changed = True
            unsettled = current is None or current.startswith(("todo", "in-progress"))
            if unsettled and new_status.startswith(("done", "merged")):
                self.stamp_done(master, step, lines)
        return changed

    def reconcile_master(self, master: Path) -> None:
        doc = plan_parse.parse_plan(master)
        reason = plan_parse.reconcile_skip_reason(doc, master)
        if reason == "orchestrator":
            print(f"note     {self.rel(master)}: orchestrator master ignored")
        elif reason == "legacy":
            print(f"note     {self.rel(master)}: legacy plan ignored")
        if reason is not None:
            return
        try:
            text = master.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"note     {self.rel(master)}: unreadable ({exc}); skipped", file=sys.stderr)
            return
        if self.dry_run:  # unlocked, live gh, prints "would ...", never writes
            self._apply(master, text, "live")
            return
        # Prefetch: the same step loop on the unlocked read learns which gh lookups are needed (and counts `matched`).
        self._apply(master, text, "record")
        # The text that gets edited is the text re-read under the lock, so a concurrent stamp is never lost.
        self.locked(master, lambda current: self._apply(master, current, "lock"))

    def _apply(self, master: Path, text: str, phase: str) -> str | None:
        """Run the step loop over `text`; returns the new text or None when nothing changed."""
        self.phase = phase
        saved = ({k: list(v) for k, v in self._sub_lines.items()}, set(self._sub_dirty))
        try:
            doc = plan_parse.parse_text(text, master)
            lines = text.splitlines()
            changed = False
            # `plan_parse` folds a lettered phase (`### 6b. ...`) into the numbered step above it, so that step's
            # merge must not tick or convert the lettered phase's boxes: it has its own, separate, unbuilt work.
            lettered = lettered_steps(lines)
            # Last step first: a Status line inserted in one step must not shift the line numbers of earlier steps.
            for step in reversed(doc.steps):
                if step.sub_plan_link is None and step.branch is None:
                    continue
                step.boxes = [b for b in step.boxes if not any(s.start <= b.line <= s.end for s in lettered)]
                if phase != "lock":
                    self.matched += 1
                if self.reconcile_step(master, step, lines):
                    changed = True
            if not changed:
                return None
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        finally:
            if phase == "record":
                self._sub_lines, self._sub_dirty = saved
            if phase != "lock":
                self.phase = "live"

    def flush(self) -> None:
        """Write converted sub-plans, each through the lock on the re-read text."""
        if self.dry_run:
            return
        for path in sorted(self._sub_dirty):

            def rewrite(text: str, path: Path = path) -> str | None:
                self.phase = "quiet"
                doc = plan_parse.parse_text(text, path)
                boxes = [b for s in doc.steps for b in s.boxes] + doc.stray_boxes
                lines = text.splitlines()
                if not self.convert_post_merge(lines, path, boxes):
                    return None
                return "\n".join(lines) + ("\n" if text.endswith("\n") else "")

            self.locked(path, rewrite)


lettered_steps = plan_deps.lettered_steps  # moved to plan_deps; re-exported for existing callers


def step_settled(step: plan_parse.Step, no_pr: bool) -> bool:
    """Merged or beyond (`merged`/`deployed`/`live-checked`, or a done that needs no merge); `moved` is not settled."""
    rank = plan_deps.status_rank(step.status, no_pr)
    return plan_deps.RANKS["merged"] <= rank < plan_deps.MOVED_RANK


def next_actions(store: Store, bucket: str, repo: str, topic_name: str | None) -> list[str]:
    """Lines naming the master steps that can start now (all Depends-on steps settled) and the command for each."""
    no_pr_buckets = set(store.ctx.cfg["fixed_buckets"].values())
    no_pr = bucket in no_pr_buckets
    today = datetime.datetime.now(datetime.timezone.utc).date()
    resolved: dict[str, plan_deps.StepResult] | None = None
    out: list[str] = []
    for topic in store.topics(bucket, "open"):
        if topic_name and topic.name != topic_name:
            continue
        for master in store.plan_files(topic):
            doc = plan_parse.parse_plan(master)
            if doc.effective_type == "orchestrator" or doc.legacy:
                continue
            if not (doc.type == "master" or (doc.type is None and "master" in master.stem.lower())):
                continue
            lines = master.read_text(encoding="utf-8").splitlines()
            steps = sorted([*doc.steps, *lettered_steps(lines)], key=lambda s: s.start)
            # `moved` is the closed-out status (dropped or moved elsewhere): nothing to start, nothing to wait on.
            moved = {str(s.n) for s in steps if (s.status or "").lower().startswith("moved")}
            settled = moved | {str(s.n) for s in steps if step_settled(s, plan_deps.step_no_pr(no_pr, master, doc, s))}
            pending = [s for s in steps if str(s.n) not in settled and (s.branch or s.sub_plan_link)]
            if not pending:
                out.append(f"NEXT [{master.stem}]: every step is merged; complete the master with plan-lifecycle.sh complete")
                continue
            if resolved is None:  # one resolver pass over the whole store, so cross-plan items resolve
                res = plan_deps.Resolver(plan_index(store), no_pr_buckets, today)
                resolved = {f"{r.bucket}/{r.stem}/{r.label}": r for r in res.results}
            results = {str(s.n): resolved.get(f"{bucket}/{master.stem}/{s.n}") for s in pending}
            ready = [s for s in pending if results[str(s.n)] is not None and results[str(s.n)].state == "ready"]
            if not ready:
                blocked = ", ".join(f"step {s.n} ({s.status or 'no status'})" for s in pending)
                out.append(f"NEXT [{master.stem}]: nothing can start yet; waiting on {blocked}")
            else:
                out.append(f"NEXT [{master.stem}]: {len(ready)} step(s) can start now")
                for step in ready:
                    out.append(f"  step {step.n} {step.title} (branch {step.branch or 'none'}, status {step.status or 'todo'})")
                    out.append(f"    {step_command(master, step, repo, store.plans).text}")
            for step in pending:
                out.extend(_wait_lines(step, results[str(step.n)]))
    return out


def _wait_lines(step: plan_parse.Step, result: plan_deps.StepResult | None) -> list[str]:
    """`broken:` / `waiting:` / `blocked:` detail lines for a pending step that is not ready (fail closed when unresolved)."""
    if result is None:
        return [f"  broken: step {step.n}: not resolved"]
    out = [f"  broken: step {step.n}: {reason}" for reason in result.reasons]
    for unmet in result.unmet:
        dep = unmet.dep
        if dep.kind == "event":
            text = dep.text or ""
            out.append(f"  blocked: step {step.n} by {text if len(text) <= 80 else text[:77] + '...'}")
        elif dep.kind == "after":
            out.append(f"  waiting: step {step.n} on after {dep.date} (UTC)")
        else:
            if dep.kind == "plan":
                target = f"{dep.bucket}/{dep.stem}"
            else:
                bucket, stem, label = unmet.target or ("", "", "")
                target = f"Step {label}" if (bucket, stem) == (result.bucket, result.stem) else f"{bucket}/{stem} step {label}"
            out.append(f"  waiting: step {step.n} on {target} ({unmet.current_status}; needs {unmet.needed_level or plan_deps.DEFAULT_LEVEL})")
    return out


class StepCommand(NamedTuple):
    """What to do for a step: `text` is a runnable command, or a prose note when `is_note` (nothing to run)."""

    text: str
    is_note: bool


def inside(path: Path, root: Path) -> bool:
    """True when `path`, symlinks resolved, lies inside `root` (also resolved); the one containment rule for the plans store."""
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def step_command(master: Path, step: plan_parse.Step, repo: str, plans_root: Path) -> StepCommand:
    """The command (or note) for a master step; a sub-plan link resolving outside `plans_root` counts as unresolved."""
    link = step.sub_plan_link
    if (not link or link == "none") and (step.status or "").lower().startswith("done"):
        return StepCommand("done and awaiting merge; nothing to start", True)
    if not link or link == "none":
        # A cross-repo master titles each step `<repo>: ...`; that repo, not the master's bucket, owns the sub-plan.
        prefix = STEP_REPO_RE.match(step.title)
        return StepCommand(f"/plan-creator step {step.n} of {master.stem} (repo {prefix.group(1) if prefix else repo})", False)
    found = plan_parse.resolve_link(master, link)
    if found.path is None or not found.path.is_file() or not inside(found.path, plans_root):
        return StepCommand(f"sub-plan link `{link}` does not resolve; fix it in {master.name}", True)
    sub = plan_parse.parse_plan(found.path)
    # A cross-repo master (stronghold master, sub-repo phase) links sub-plans in another bucket: name theirs.
    sub_repo = sub.frontmatter.get("repo") or repo
    if sub.finished is True:
        return StepCommand(f"sub-plan finished but not merged; push it: /git-push {sub_repo}:{sub.frontmatter.get('branch') or step.branch}", False)
    return StepCommand(f"/run-plan {sub_repo}/{found.path.stem}", False)


# ---------------------------------------------------------------------------------------------------------------
# Board: every open master step in one lane, from the shared resolver.

LANES = ("ready", "in_flight", "waiting_on_you", "waiting_on_date", "waiting_on_step", "standalone", "broken")
LANE_HEADINGS = {
    "ready": "READY",
    "in_flight": "IN FLIGHT",
    "waiting_on_you": "WAITING ON YOU",
    "waiting_on_date": "WAITING ON DATE",
    "waiting_on_step": "WAITING ON ANOTHER STEP",
    "standalone": "STANDALONE",
    "broken": "BROKEN",
}
RECORD_LEVELS = ("deployed", "live-checked")
IN_FLIGHT_RANKS = (plan_deps.RANKS["in-progress"], plan_deps.RANKS["done"])


def plan_index(store: Store) -> list[plan_deps.IndexEntry]:
    """Every plan file of the store as `(bucket, state, topic, path)`, dropping anything whose resolved path leaves `store.plans`."""
    root = store.plans.resolve()
    index: list[plan_deps.IndexEntry] = []
    for bucket in store.buckets(None):
        if not inside(store.plans / bucket, root):
            continue
        for state in STATES:
            if not inside(store.plans / bucket / state, root):
                continue
            for topic in store.topics(bucket, state):
                if not inside(topic, root):
                    continue
                for plan in Store.topic_markdown(topic):
                    if inside(plan, root) and wf_frontmatter.parse(plan).get("type") not in NON_PLAN_TYPES:
                        index.append((bucket, state, topic.name, plan))
    return index


def _label_key(label: str) -> tuple[int, str]:
    digits = re.match(r"[0-9]+", label)
    return (int(digits.group(0)) if digits else 0, label)


def _step_value(label: str) -> int | str:
    return int(label) if label.isdigit() else label


def _entry_order(entry: dict) -> tuple[str, str, tuple[int, str]]:
    return (entry["bucket"], entry["stem"], _label_key("" if entry["step"] is None else str(entry["step"])))


_LEVEL_BY_RANK = {rank: level for level, rank in plan_deps.LEVEL_MIN.items()}


def entry_id(entry: dict) -> str:
    """The DOM id of a lane entry (the graph's `entry` field); the page derives the same string from kind, bucket, stem, step."""
    raw = "-".join([entry["kind"], entry["bucket"], entry["stem"], "" if entry["step"] is None else str(entry["step"])])
    return "e-" + re.sub(r"[^A-Za-z0-9_-]", "_", raw)


def _node_id(key: plan_deps.StepKey, master: plan_deps.PlanKey) -> str:
    """A step of the master is its label; a step of another plan is `<bucket>/<stem>#<label>`."""
    return key[2] if (key[0], key[1]) == master else f"{key[0]}/{key[1]}#{key[2]}"


def _node_order(bucket: str, stem: str):
    """Sort key: the master's own steps by label first, then other plans' steps by bucket, stem, label."""

    def order(key: plan_deps.StepKey) -> tuple[int, str, str, tuple[int, str]]:
        own = (key[0], key[1]) == (bucket, stem)
        return (0 if own else 1, "" if own else key[0], "" if own else key[1], _label_key(key[2]))

    return order


def _reduced(wanted: dict[tuple[plan_deps.StepKey, plan_deps.StepKey], int]) -> set[tuple[plan_deps.StepKey, plan_deps.StepKey]]:
    """Level-aware transitive reduction: an edge is hidden only when another path implies at least its level.

    A path implies the weakest level among its edges (widest path), so a merged-level chain never hides a
    `deployed` edge. Bellman-Ford style relaxation terminates on cycles too (bounded by the node count).
    """
    nodes = {k for pair in wanted for k in pair}
    hidden: set[tuple[plan_deps.StepKey, plan_deps.StepKey]] = set()
    for (src, dst), rank in wanted.items():
        best: dict[plan_deps.StepKey, int] = {src: max(plan_deps.LEVEL_MIN.values())}
        for _ in range(len(nodes) + 1):
            changed = False
            for (u, v), w in wanted.items():
                if (u, v) == (src, dst) or u not in best:
                    continue
                cand = min(best[u], w)
                if cand > best.get(v, -1):
                    best[v] = cand
                    changed = True
            if not changed:
                break
        if best.get(dst, -1) >= rank:
            hidden.add((src, dst))
    return hidden


def _entry(kind: str, bucket: str, stem: str, title: str, step: int | str | None, step_title: str = "", **extra: object) -> dict:
    entry: dict = {
        "kind": kind,
        "bucket": bucket,
        "stem": stem,
        "title": title,
        "step": step,
        "step_title": step_title,
        "detail": [],
        "command": None,
        "level": None,
        "unblocks": None,
        "path": None,
        "reason": None,
    }
    entry.update(extra)
    return entry


class _Board:
    """One scan of the whole store: resolver results sorted into lanes, then filtered by bucket for listing only."""

    def __init__(self, store: Store, today: datetime.date, bucket: str | None) -> None:
        self.store = store
        self.bucket = bucket
        self.no_pr = set(store.ctx.cfg["fixed_buckets"].values())
        self.index = plan_index(store)
        self.res = plan_deps.Resolver(self.index, self.no_pr, today)

    def rel(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.store.root.resolve()))
        except ValueError:
            return str(path)

    def listed(self, bucket: str) -> bool:
        return self.bucket is None or bucket == self.bucket

    def plan_title(self, bucket: str, stem: str, front: dict | None) -> str:
        return str((front or {}).get("short_title") or stem)

    # -- lane rules --------------------------------------------------------------------------------------------
    def actionable(self, unmet: plan_deps.Unmet) -> bool:
        """An unmet item the user can act on now: an outside event, or a deployed/live-checked level on a merged target."""
        if unmet.dep.kind == "event":
            return True
        if unmet.dep.kind == "step" and unmet.needed_level in RECORD_LEVELS and unmet.target is not None:
            found = self.res.lookup(*unmet.target)
            return found is not None and found[2] >= plan_deps.RANKS["merged"]
        return False

    def lane_of(self, result: plan_deps.StepResult) -> str:
        if result.state == "broken":
            return "broken"
        if result.rank in IN_FLIGHT_RANKS:
            return "in_flight"
        if result.state == "ready":
            return "ready"
        if result.unmet and all(self.actionable(u) for u in result.unmet):
            return "waiting_on_you"
        if result.unmet and all(u.dep.kind == "after" for u in result.unmet):
            return "waiting_on_date"
        return "waiting_on_step"

    def unblocks(self) -> dict[plan_deps.StepKey, int]:
        dependents: dict[plan_deps.StepKey, set[plan_deps.StepKey]] = {}
        for dependent, deps in self.res.edges.items():
            for dep in deps:
                dependents.setdefault(dep, set()).add(dependent)
        counts: dict[plan_deps.StepKey, int] = {}
        for key in dependents:
            seen: set[plan_deps.StepKey] = set()
            todo = [key]
            while todo:
                for nxt in dependents.get(todo.pop(), ()):
                    if nxt not in seen and nxt != key:
                        seen.add(nxt)
                        todo.append(nxt)
            counts[key] = len(seen)
        return counts

    def target_name(self, result: plan_deps.StepResult, unmet: plan_deps.Unmet) -> str:
        dep = unmet.dep
        if dep.kind == "plan":
            return f"{dep.bucket}/{dep.stem}"
        bucket, stem, label = unmet.target or ("", "", "")
        if (bucket, stem) == (result.bucket, result.stem):
            return f"Step {label}"
        return f"{bucket}/{stem} step {label}"

    def unmet_line(self, result: plan_deps.StepResult, unmet: plan_deps.Unmet, ready: set[plan_deps.StepKey]) -> str:
        dep = unmet.dep
        if dep.kind == "event":
            return f"event: {dep.text}"
        if dep.kind == "after":
            return f"after {dep.date} (UTC)"
        name = self.target_name(result, unmet)
        if dep.kind == "plan":
            return f"{name} not finished"
        line = f"{name} is {unmet.current_status}; needs {unmet.needed_level or plan_deps.DEFAULT_LEVEL}"
        return line + (" (ready)" if unmet.target in ready else "")

    def command(self, result: plan_deps.StepResult) -> tuple[str | None, list[str]]:
        """`(command, detail)`: a note result goes into detail with a null command."""
        found = self.res.lookup(result.bucket, result.stem, result.label)
        if found is None:
            return None, []
        doc, step, _rank = found
        repo = str(doc.frontmatter.get("repo") or result.bucket)
        cmd = step_command(result.path, step, repo, self.store.plans)
        return (None, [cmd.text]) if cmd.is_note else (cmd.text, [])

    def step_entry(self, kind: str, result: plan_deps.StepResult, **extra: object) -> dict:
        found = self.res.lookup(result.bucket, result.stem, result.label)
        title = self.plan_title(result.bucket, result.stem, found[0].frontmatter if found else None)
        return _entry(kind, result.bucket, result.stem, title, _step_value(result.label), result.title, **extra)

    # -- build -------------------------------------------------------------------------------------------------
    def build(self, generated_at: str) -> dict:
        results = sorted(self.res.results, key=lambda r: (r.bucket, r.stem, _label_key(r.label)))
        lane = {(r.bucket, r.stem, r.label): self.lane_of(r) for r in results}
        ready = {key for key, name in lane.items() if name == "ready"}
        counts = self.unblocks()
        lanes: dict[str, list[dict]] = {name: [] for name in LANES}
        step_entries: dict[str, list[dict]] = {name: [] for name in LANES}
        for r in results:
            key = (r.bucket, r.stem, r.label)
            name = lane[key]
            if name == "broken":
                entry = self.step_entry("broken", r, path=self.rel(r.path), reason="; ".join(r.reasons))
            elif name in ("ready", "in_flight"):
                command, detail = self.command(r)
                if name == "ready":
                    detail = [f"unblocks {counts.get(key, 0)}", *detail]
                entry = self.step_entry(name, r, detail=detail, command=command, unblocks=counts.get(key, 0) if name == "ready" else None)
            else:
                detail = [self.unmet_line(r, u, ready) for u in r.unmet]
                if name == "waiting_on_you":
                    events = any(u.dep.kind == "event" for u in r.unmet)
                    levels = [u.needed_level for u in r.unmet if u.needed_level in RECORD_LEVELS]
                    top = max(levels, key=plan_deps.LEVEL_ORDER.index) if levels else None
                    entry = self.step_entry(
                        "event" if events else "level", r, detail=detail, level=None if events else top, path=self.rel(r.path) if events else None
                    )
                else:
                    kind = "date" if name == "waiting_on_date" else "step"
                    entry = self.step_entry(kind, r, detail=detail)
            step_entries[name].append(entry)
        lanes["ready"] = sorted(step_entries["ready"], key=lambda e: (-e["unblocks"], e["bucket"], e["stem"], _label_key(str(e["step"]))))
        for name in ("in_flight", "waiting_on_date", "waiting_on_step", "broken"):
            lanes[name] = step_entries[name]
        lanes["waiting_on_you"] = self.records(results, lane) + step_entries["waiting_on_you"]
        manual, standalone = self.open_plans()
        lanes["waiting_on_you"] += manual
        lanes["standalone"] = standalone
        record_targets = {(e["bucket"], e["stem"], str(e["step"])) for e in lanes["waiting_on_you"] if e["kind"] == "record"}
        lanes = {name: [e for e in entries if self.listed(e["bucket"])] for name, entries in lanes.items()}
        graphs = self.graphs(results, lane, ready, record_targets, lanes)
        waiting = sum(1 for e in lanes["waiting_on_you"] if e["kind"] in ("event", "level")) + len(lanes["waiting_on_date"]) + len(lanes["waiting_on_step"])
        summary = {"ready": len(lanes["ready"]), "in_flight": len(lanes["in_flight"]), "waiting": waiting, "broken": len(lanes["broken"])}
        return {"generated_at": generated_at, "summary": summary, "lanes": lanes, "graphs": graphs}

    # -- graphs ------------------------------------------------------------------------------------------------
    def graphs(
        self,
        results: list[plan_deps.StepResult],
        lane: dict[plan_deps.StepKey, str],
        ready: set[plan_deps.StepKey],
        record_targets: set[plan_deps.StepKey],
        lanes: dict[str, list[dict]],
    ) -> list[dict]:
        """One dependency graph per open master with pending steps, for the masters of the listed bucket."""
        entry_of: dict[plan_deps.StepKey, str] = {}
        for name in LANES:
            for e in lanes[name]:
                if e["step"] is not None:
                    entry_of.setdefault((e["bucket"], e["stem"], str(e["step"])), entry_id(e))
        by_key = {(r.bucket, r.stem, r.label): r for r in results}
        masters: dict[plan_deps.PlanKey, list[plan_deps.StepResult]] = {}
        for r in results:
            masters.setdefault((r.bucket, r.stem), []).append(r)
        out: list[dict] = []
        for (bucket, stem), steps in sorted(masters.items()):
            if not self.listed(bucket):
                continue
            wanted: dict[tuple[plan_deps.StepKey, plan_deps.StepKey], int] = {}
            for r in steps:
                for dep in r.deps:
                    target = self.dep_target(bucket, stem, dep)
                    here = (r.bucket, r.stem, r.label)
                    if target is None or target == here or self.res.lookup(*target) is None:
                        continue
                    rank = plan_deps.LEVEL_MIN[dep.level or plan_deps.DEFAULT_LEVEL]
                    wanted[(target, here)] = max(rank, wanted.get((target, here), 0))
            keys = {(r.bucket, r.stem, r.label) for r in steps} | {k for pair in wanted for k in pair}
            doc = self.res.lookup(bucket, stem, steps[0].label)
            title = self.plan_title(bucket, stem, doc[0].frontmatter if doc else None)
            nodes = [self.graph_node(k, (bucket, stem), by_key, lane, ready, record_targets, entry_of) for k in sorted(keys, key=_node_order(bucket, stem))]
            hidden = _reduced(wanted)
            edges = [
                {
                    "from": _node_id(src, (bucket, stem)),
                    "to": _node_id(dst, (bucket, stem)),
                    "level": _LEVEL_BY_RANK[rank] if _LEVEL_BY_RANK[rank] in RECORD_LEVELS else None,
                    "drawn": (src, dst) not in hidden,
                }
                for (src, dst), rank in sorted(wanted.items())
            ]
            out.append({"bucket": bucket, "stem": stem, "title": title, "nodes": nodes, "edges": edges})
        return out

    @staticmethod
    def dep_target(bucket: str, stem: str, dep: plan_deps.Dep) -> plan_deps.StepKey | None:
        if dep.kind != "step" or dep.label is None:
            return None
        if dep.bucket and dep.stem:
            return (dep.bucket, dep.stem, dep.label)
        return (bucket, stem, dep.label)

    def graph_node(
        self,
        key: plan_deps.StepKey,
        master: plan_deps.PlanKey,
        by_key: dict[plan_deps.StepKey, plan_deps.StepResult],
        lane: dict[plan_deps.StepKey, str],
        ready: set[plan_deps.StepKey],
        record_targets: set[plan_deps.StepKey],
        entry_of: dict[plan_deps.StepKey, str],
    ) -> dict:
        bucket, stem, label = key
        found = self.res.lookup(*key)
        result = by_key.get(key)
        doc = found[0] if found else None
        step_title = result.title if result else (found[1].title if found else "")
        status = plan_deps.status_word(result.status if result else (found[1].status if found else None))
        rank = result.rank if result else (found[2] if found else 0)
        name = lane.get(key)
        if name in ("broken", "in_flight", "ready"):
            state = name
        elif name == "waiting_on_you" or key in record_targets:
            state = "you"
        elif rank >= plan_deps.RANKS["merged"]:
            state = "done"
        else:
            state = "waiting"
        unmet: list[str] = []
        if result is not None:
            unmet = list(result.reasons) if name == "broken" else [self.unmet_line(result, u, ready) for u in result.unmet]
        external = (bucket, stem) != master
        text = f"{label} {step_title}".strip()
        plan_title = self.plan_title(bucket, stem, doc.frontmatter if doc else None)
        return {
            "id": _node_id(key, master),
            "label": f"{plan_title} · {text}" if external else text,
            "step": _step_value(label),
            "title": step_title,
            "state": state,
            "status": status,
            "external": external,
            "bucket": bucket,
            "stem": stem,
            "unmet": unmet,
            "entry": entry_of.get(key),
        }

    def records(self, results: list[plan_deps.StepResult], lane: dict[plan_deps.StepKey, str]) -> list[dict]:
        """Lane 3(a): one entry per merged target a pending dependent needs at deployed/live-checked, at the highest level needed."""
        needed: dict[plan_deps.StepKey, dict[plan_deps.StepKey, str]] = {}
        for r in results:
            if lane[(r.bucket, r.stem, r.label)] == "broken":
                continue
            for u in r.unmet:
                if u.dep.kind != "step" or u.needed_level not in RECORD_LEVELS or u.target is None:
                    continue
                found = self.res.lookup(*u.target)
                if found is None or not (plan_deps.RANKS["merged"] <= found[2] < plan_deps.LEVEL_MIN[u.needed_level or ""]):
                    continue
                dependent = (r.bucket, r.stem, r.label)
                best = needed.setdefault(u.target, {}).get(dependent)
                if best is None or plan_deps.LEVEL_ORDER.index(u.needed_level or "") > plan_deps.LEVEL_ORDER.index(best):
                    needed[u.target][dependent] = u.needed_level or ""
        out: list[dict] = []
        for target in sorted(needed, key=lambda k: (k[0], k[1], _label_key(k[2]))):
            found = self.res.lookup(*target)
            if found is None:
                continue
            doc, step, _rank = found
            by = needed[target]
            top = max(by.values(), key=plan_deps.LEVEL_ORDER.index)
            detail = [f"needed {level} by {dep[1]} step {dep[2]}" for dep, level in sorted(by.items(), key=lambda kv: (kv[0][0], kv[0][1], _label_key(kv[0][2])))]
            command = f"make plan-step-status PLAN={target[0]}/{target[1]} STEP={target[2]} TO={top}"
            title = self.plan_title(target[0], target[1], doc.frontmatter)
            out.append(_entry("record", target[0], target[1], title, _step_value(target[2]), step.title, detail=detail, command=command, level=top))
        return out

    def open_plans(self) -> tuple[list[dict], list[dict]]:
        """(manual post-merge entries for lane 3(c), standalone entries): both scan the open plans of the whole store."""
        docs = []
        linked: set[Path] = set()
        for bucket, state, _topic, path in self.index:
            if state != "open":
                continue
            doc = plan_parse.parse_plan(path)
            reason = plan_parse.reconcile_skip_reason(doc, path)
            steps: list[plan_parse.Step] = []
            if reason is None:
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeDecodeError):
                    lines = []
                steps = sorted([*doc.steps, *plan_deps.lettered_steps(lines)], key=lambda s: s.start)
                for step in steps:
                    if step.sub_plan_link and step.sub_plan_link != "none":
                        found = plan_parse.resolve_link(path, step.sub_plan_link)
                        if found.path is not None:
                            linked.add(found.path.resolve())
            docs.append((bucket, path, doc, reason, steps))
        manual: list[dict] = []
        standalone: list[dict] = []
        for bucket, path, doc, reason, steps in docs:
            title = self.plan_title(bucket, path.stem, doc.frontmatter)
            if reason is None:
                for step in steps:
                    rank = plan_deps.status_rank(step.status, plan_deps.step_no_pr(bucket in self.no_pr, path, doc, step))
                    count = sum(1 for b in step.boxes if b.state == "manual-post-merge")
                    if plan_deps.RANKS["merged"] <= rank < plan_deps.MOVED_RANK and count:
                        manual.append(self.manual_entry(bucket, path, title, _step_value(str(step.n)), step.title, count))
            elif reason == "not-master" and not doc.legacy:
                if doc.finished is True:
                    count = sum(1 for s in doc.steps for b in s.boxes if b.state == "manual-post-merge")
                    count += sum(1 for b in doc.stray_boxes if b.state == "manual-post-merge")
                    if count:
                        manual.append(self.manual_entry(bucket, path, title, None, "", count))
                if doc.effective_type == "plan" and path.resolve() not in linked:
                    repo = doc.frontmatter.get("repo") or bucket
                    branch = doc.frontmatter.get("branch")
                    if doc.finished is True:
                        command = f"/git-push {repo}:{branch}" if branch else "/git-push"
                    else:
                        command = f"/run-plan {bucket}/{path.stem}"
                    standalone.append(_entry("standalone", bucket, path.stem, title, None, command=command, path=self.rel(path)))
        return sorted(manual, key=_entry_order), sorted(standalone, key=_entry_order)

    def manual_entry(self, bucket: str, path: Path, title: str, step: int | str | None, step_title: str, count: int) -> dict:
        noun = "box" if count == 1 else "boxes"
        return _entry("manual", bucket, path.stem, title, step, step_title, detail=[f"{count} unticked (manual, post-merge) {noun}"], path=self.rel(path))


def board_data(plans_dir: Path, today: datetime.date, bucket: str | None = None) -> dict:
    """The board as plain data (summary + lanes); pure, no subprocess. `plans_dir` is scanned wherever it is named."""
    store = Store(plans_dir.parent)
    store.plans = plans_dir
    return _board_of(store, today, bucket)


def _board_of(store: Store, today: datetime.date, bucket: str | None) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    return _Board(store, today, bucket).build(now)


def render_board(data: dict) -> list[str]:
    """The text board: the summary line first, then each non-empty lane as `HEADING (count)` and its entries."""
    lanes = data["lanes"]
    if not any(lanes[name] for name in LANES):
        return ["Nothing open."]
    s = data["summary"]
    out = [f"READY {s['ready']} | IN FLIGHT {s['in_flight']} | WAITING {s['waiting']} | BROKEN {s['broken']}"]
    for name in LANES:
        entries = lanes[name]
        if not entries:
            continue
        out += ["", f"{LANE_HEADINGS[name]} ({len(entries)})"]
        for e in entries:
            if e["kind"] == "broken":
                out.append(f"  {e['path']}: step {e['step']}: {e['reason']}")
                continue
            head = f"  {e['bucket']}  {e['stem']}"
            if e["step"] is not None:
                head += f" step {e['step']} {e['step_title']}"
            elif e["kind"] == "standalone" and e["title"] != e["stem"]:
                head += f" {e['title']}"
            out.append(head)
            out += [f"    {line}" for line in e["detail"]]
            if e["path"] and e["kind"] in ("event", "manual", "standalone"):
                out.append(f"    {e['path']}")
            if e["command"]:
                out.append(f"    {e['command']}")
    return out


def cmd_board(store: Store, args: argparse.Namespace) -> int:
    bucket = store.bucket_for(args.repo) if args.repo else None
    today = datetime.datetime.now(datetime.timezone.utc).date()
    print("\n".join(render_board(_board_of(store, today, bucket))))
    return OK


def cmd_next(store: Store, args: argparse.Namespace) -> int:
    bucket = store.bucket_for(args.repo)
    lines = next_actions(store, bucket, args.repo, args.topic)
    print("\n".join(lines) if lines else f"NEXT: no open master plan in {args.repo}")
    return OK


def cmd_reconcile(store: Store, args: argparse.Namespace) -> int:
    bucket = store.bucket_for(args.repo)
    rec = Reconciler(store, bucket, args.merged, args.dry_run)
    for state in (STATES if args.merged else STATES[:1]):
        for topic in store.topics(bucket, state):
            if args.topic and topic.name != args.topic:
                continue
            for plan in store.plan_files(topic):
                rec.reconcile_master(plan)
        # A master in another bucket (e.g. the stronghold's app-hosting-platform) can hold phases whose sub-plans live
        # in this one; reconcile those masters too, or finishing the sub-plan never reaches them.
        for other in store.buckets(None):
            if other == bucket:
                continue
            for topic in store.topics(other, state):
                if args.topic and topic.name != args.topic:
                    continue
                for plan in store.plan_files(topic):
                    if rec.links_into(plan, bucket):
                        rec.reconcile_master(plan)
    rec.flush()
    if args.merged and not args.dry_run and rec.lookups_ok:
        lines = next_actions(store, bucket, args.repo, args.topic)
        if lines:
            print("\n".join(lines))
    if args.topic and rec.matched == 0:
        print(f"note     no master step found for topic `{args.topic}`", file=sys.stderr)
        return LOCKED if rec.lock_failed else DRIFT
    if rec.lock_failed:  # 6 wins over 4 and 1: a skipped file converges on rerun
        return LOCKED
    if rec.lookups_failed and not rec.lookups_ok:
        return UNAVAILABLE
    return OK


def cmd_backfill(store: Store, args: argparse.Namespace) -> int:
    rules = (args.only,) if args.only else plan_backfill.RULES
    return plan_backfill.Backfill(store, rules, args.dry_run, args.force).run()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="plan-lifecycle.sh", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stronghold", default=os.environ.get("STRONGHOLD_DIR") or str(LIB_DIR.parent.parent.parent))
    sub = parser.add_subparsers(dest="command", required=True)
    complete = sub.add_parser("complete")
    complete.add_argument("repo")
    complete.add_argument("topic")
    complete.add_argument("--dry-run", action="store_true")
    complete.add_argument("--close-issues", action="store_true")
    close = sub.add_parser("close-issues")
    close.add_argument("repo")
    close.add_argument("topic", nargs="?")
    close.add_argument("--dry-run", action="store_true")
    close_plan = sub.add_parser("close-plan")
    close_plan.add_argument("repo")
    close_plan.add_argument("plan")
    audit = sub.add_parser("audit")
    audit.add_argument("repo", nargs="?")
    sweep = sub.add_parser("sweep")
    sweep.add_argument("repo", nargs="?")
    sweep.add_argument("--dry-run", action="store_true")
    reconcile = sub.add_parser("reconcile")
    reconcile.add_argument("repo")
    reconcile.add_argument("topic", nargs="?")
    reconcile.add_argument("--merged", action="store_true")
    reconcile.add_argument("--dry-run", action="store_true")
    nxt = sub.add_parser("next")
    nxt.add_argument("repo")
    nxt.add_argument("topic", nargs="?")
    board = sub.add_parser("board")
    board.add_argument("repo", nargs="?")
    backfill = sub.add_parser("backfill")
    backfill.add_argument("--dry-run", action="store_true")
    backfill.add_argument("--only", choices=plan_backfill.RULES)
    backfill.add_argument("--force", action="store_true")
    review = sub.add_parser("review-topic")
    review.add_argument("repo")
    review.add_argument("name")
    return parser


COMMANDS = {
    "complete": cmd_complete,
    "close-issues": cmd_close_issues,
    "close-plan": cmd_close_plan,
    "audit": cmd_audit,
    "sweep": cmd_sweep,
    "reconcile": cmd_reconcile,
    "next": cmd_next,
    "board": cmd_board,
    "backfill": cmd_backfill,
    "review-topic": cmd_review_topic,
}


def main(argv: list[str]) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return USAGE if exc.code not in (0, None) else OK
    store = Store(Path(args.stronghold).resolve())
    try:
        return COMMANDS[args.command](store, args)
    except Unavailable as exc:
        print(f"plan-lifecycle: {exc}", file=sys.stderr)
        return UNAVAILABLE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
