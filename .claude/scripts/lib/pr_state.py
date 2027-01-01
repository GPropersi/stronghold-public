#!/usr/bin/env python3
"""Core of pr-state.sh: one answer for "did this PR merge, and what is CI doing?" (stdlib only).

    pr_state.py [--stronghold <root>] <repo-dir> <pr-number> [--wait] [--timeout S] [--interval S]

Reads the PR once (state, merge commit, auto-merge, mergeStateStatus, status-check rollup), keeps the LATEST
attempt of each check (reruns and duplicate runs collapse by workflow+name), and prints a compact summary plus one
final `VERDICT:` line. With --wait it re-reads until the PR is MERGED/CLOSED, CI has failed, or the timeout hits,
printing only when the verdict line changes. Never trust a background `gh pr checks --watch` for the merged state:
this reads the PR itself.

Verdicts: MERGED | CLOSED | OPEN-CI-FAILED | OPEN-CI-RUNNING | OPEN-BLOCKED | OPEN-READY
A merged PR with a failing check still prints MERGED, then a `LATE-FAILURE:` line per failing check (a run that
finished after the merge, or a rerun): investigate those, they are not a merge blocker.

A MERGED or CLOSED verdict also records the PR in every plan that links it (`pr_done:` frontmatter, via
plan_pr_sync.py --mark), so the plans dashboard stops showing it as in review; this never changes the verdict or exit
code, and a failure is logged to stderr. Publish the plan edit with stronghold-sync.sh.

Env: PR_STATE_GH gh wrapper to run (default gh-bot.sh beside this script's parent); it runs with the repo
                  directory as cwd because the bot installation is picked from the cwd's origin.
Exit: 0 merged | 1 closed unmerged | 3 open, CI failed | 5 still open at --wait timeout (or open without --wait,
      CI not failed) | 2 usage | 4 unavailable (no slug, gh failed)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB_DIR))

import wf_lint_base as base  # noqa: E402

GH_TIMEOUT = 90
SYNC_TIMEOUT = 60
FIELDS = "state,mergedAt,mergeCommit,mergeStateStatus,autoMergeRequest,headRefOid,statusCheckRollup,url,isDraft,baseRefName"
API_TIMEOUT = 15
STEPS_BUDGET = 20  # seconds after which --ci-step starts no further read (what is left reads as unknown)
RUN_URL_RE = re.compile(r"/actions/runs/(\d+)(?:/|$)")
NO_RULES_PLAN = "Upgrade to GitHub Pro or make this repository public"  # GitHub's 403 for rules on a free private repo  # one rules or compare read (--json only); two of them stay far inside the watcher's 60 s read limit
MERGED_EXIT, CLOSED_EXIT, FAILED_EXIT, USAGE_EXIT, UNAVAILABLE_EXIT, PENDING_EXIT = 0, 1, 3, 2, 4, 5
READY_MERGE_STATES = {"CLEAN", "HAS_HOOKS", "BLOCKED"}
BAD_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR"}
GOOD_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}


class Unavailable(Exception):
    pass


def check_key(item: dict) -> str:
    name = item.get("name") or item.get("context") or "?"
    return f'{item.get("workflowName") or ""}|{name}'


def check_name(item: dict) -> str:
    name = item.get("name") or item.get("context") or "?"
    workflow = item.get("workflowName")
    return f"{workflow} / {name}" if workflow and not name.startswith(workflow) else name


def check_bucket(item: dict) -> str:
    """pass | fail | running for one rollup entry (CheckRun or StatusContext)."""
    if "state" in item and "status" not in item:  # StatusContext
        state = str(item["state"] or "").upper()
        return "pass" if state == "SUCCESS" else "fail" if state in BAD_CONCLUSIONS else "running"
    if item.get("status") != "COMPLETED":
        return "running"
    conclusion = (item.get("conclusion") or "").upper()
    if conclusion in GOOD_CONCLUSIONS:
        return "pass"
    return "fail" if conclusion in BAD_CONCLUSIONS else "running"


def stamp_of(item: dict) -> str:
    return item.get("startedAt") or item.get("completedAt") or ""


def latest_checks(rollup: list[dict]) -> list[dict]:
    """Keep the most recently started attempt of each check, so a rerun supersedes the run it replaces."""
    latest: dict[str, dict] = {}
    for item in rollup:
        stamp = item.get("startedAt") or item.get("completedAt") or ""
        key = check_key(item)
        if key not in latest or stamp >= (latest[key].get("startedAt") or latest[key].get("completedAt") or ""):
            latest[key] = item
    return list(latest.values())


def summarize(pr: dict) -> tuple[str, list[str], int]:
    """(verdict, output lines, exit code) for one PR read."""
    checks = latest_checks(pr.get("statusCheckRollup") or [])
    buckets = {"pass": [], "fail": [], "running": []}
    for item in checks:
        buckets[check_bucket(item)].append(item)
    counts = f'{len(buckets["pass"])} pass, {len(buckets["fail"])} fail, {len(buckets["running"])} running'
    auto = "on" if pr.get("autoMergeRequest") else "off"
    state = pr.get("state", "?")
    merge_commit = (pr.get("mergeCommit") or {}).get("oid", "")
    lines = [f'PR {pr.get("url", "")}', f'state: {state}  mergeState: {pr.get("mergeStateStatus")}  auto-merge: {auto}']
    if state == "MERGED":
        verdict, code = "MERGED", MERGED_EXIT
        lines.append(f'merged: {pr.get("mergedAt")}  commit: {merge_commit[:8]}')
    elif state == "CLOSED":
        verdict, code = "CLOSED", CLOSED_EXIT
    elif buckets["fail"]:
        verdict, code = "OPEN-CI-FAILED", FAILED_EXIT
    elif buckets["running"]:
        verdict, code = "OPEN-CI-RUNNING", PENDING_EXIT
    elif pr.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        verdict, code = "OPEN-READY", PENDING_EXIT
    else:
        verdict, code = "OPEN-BLOCKED", PENDING_EXIT
    lines.append(f"checks (latest attempt each): {counts}")
    for item in buckets["running"]:
        lines.append(f"  RUNNING: {check_name(item)}")
    for item in buckets["fail"]:
        prefix = "LATE-FAILURE" if state == "MERGED" else "FAILED"
        lines.append(f'  {prefix}: {check_name(item)}  {item.get("detailsUrl") or ""}'.rstrip())
    lines.append(f"VERDICT: {verdict}")
    return verdict, lines, code


def merge_commit_of(pr: dict) -> str | None:
    """The full oid of the merge commit, else None (`head` is the PR branch's sha and finds no run on main)."""
    merge = pr.get("mergeCommit")
    oid = merge.get("oid") if isinstance(merge, dict) else None
    return oid if isinstance(oid, str) and oid else None


def readiness(pr: dict) -> dict:
    """The machine-readable answer (--json), built from the same checks as `summarize` (verdict is shared).

    `ready` is true only when ALL hold: state is exactly OPEN, nothing merged, at least one check exists, the latest
    attempt of every check passed, no older attempt of a check is still in flight, `ci_finished`, a non-empty head
    sha, isDraft is exactly false (a draft can report BLOCKED), and mergeStateStatus is exactly CLEAN, HAS_HOOKS or
    BLOCKED (approval pending counts as ready; never use `verdict` to decide readiness). Everything
    else, including a missing, empty, unknown or new value, is not ready: unknown never reads as ready.
    `ci_finished` is true only when at least one check exists, none of the latest attempts runs, and no superseded
    attempt is still in flight (an empty list may just be CI not registered yet, so it is not finished).
    """
    rollup = pr.get("statusCheckRollup") or []
    checks = latest_checks(rollup)
    buckets: dict[str, list[dict]] = {"pass": [], "fail": [], "running": []}
    for item in checks:
        buckets[check_bucket(item)].append(item)
    latest_ids = {id(item) for item in checks}
    superseded_running = sum(  # only a truly in-flight older attempt; a finished one with an odd conclusion is history
        1 for item in rollup
        if id(item) not in latest_ids and check_bucket(item) == "running" and item.get("status") != "COMPLETED"
    )
    latest_by_key = {check_key(item): item for item in checks}
    ambiguous = sum(  # which attempt is newer cannot be told: a non-passing one with an empty or tied stamp
        1 for item in rollup
        if id(item) not in latest_ids and check_bucket(item) != "pass"
        and (stamp_of(item) == "" or stamp_of(item) == stamp_of(latest_by_key[check_key(item)]))
    )
    state = pr.get("state")
    merge_state = pr.get("mergeStateStatus")
    head = pr.get("headRefOid") or ""
    ci_finished = bool(checks) and not buckets["running"] and not superseded_running and not ambiguous
    ready = (
        state == "OPEN"
        and not pr.get("mergedAt")
        and ci_finished
        and not buckets["fail"]
        and bool(head)
        and pr.get("isDraft") is False  # a draft can read BLOCKED; missing or unknown is not ready
        and isinstance(merge_state, str)
        and merge_state in READY_MERGE_STATES
    )
    verdict, _, _ = summarize(pr)
    return {
        "schema": 1,
        "verdict": verdict,
        "state": state,
        "url": pr.get("url") or "",
        "checks": {key: len(items) for key, items in buckets.items()},
        "failed": [check_name(item) for item in buckets["fail"]],
        "merge_state": merge_state,
        "head": head,
        "draft": pr.get("isDraft"),
        "merged_at": pr.get("mergedAt"),
        "merge_commit": merge_commit_of(pr),
        "ci_finished": ci_finished,
        "ready": ready,
        "behind": merge_state == "BEHIND",
        "behind_check": "skipped",
    }


def apply_behind_check(doc: dict, reader: object, pr: dict) -> dict:
    """--json only: a PR that would otherwise be ready must also be current where the base branch requires it.
    GitHub reports BLOCKED (not BEHIND) while an approval is pending, so BEHIND alone can hide a stale branch; the base
    branch's rules (`strict_required_status_checks_policy`) are the declared source, and the compare API says how far
    behind. Only asked when `ready` (a PR already not ready for another reason spends no extra call).
    `behind_check`: skipped | current | behind | unknown. `unknown` (any read that failed, timed out or had an
    unexpected shape) makes the PR not ready and sets `behind_check_error`; `behind` stays false then, so a watcher
    never starts a fixer on a guess."""
    if not doc["ready"]:
        return doc
    verdict, why = reader.behind_check(pr)  # type: ignore[attr-defined]
    doc["behind_check"] = verdict
    if verdict == "behind":
        doc["behind"], doc["ready"] = True, False
    elif verdict != "current":
        doc["behind_check"], doc["ready"], doc["behind_check_error"] = "unknown", False, str(why)[:200]
    return doc


def apply_ci_steps(doc: dict, reader: object, pr: dict, names: list[str]) -> dict:
    """--json with --ci-step only: did each named step run and pass on this PR? Asked only when `ready`, and never changes
    `ready`. Adds `ci_steps`: {name: passed | not-run | unknown}."""
    if names and doc["ready"]:
        doc["ci_steps"] = reader.ci_steps(pr, names)  # type: ignore[attr-defined]
    return doc


def record_done(root: Path, url: str, state: str, stream=None) -> None:
    """Mark the PR done in the stronghold plans; fail open (a bookkeeping error must not hide the verdict)."""
    start = time.monotonic()
    env = {**os.environ, "STRONGHOLD_DIR": str(root)}
    try:
        out = subprocess.run(
            [sys.executable, str(LIB_DIR / "plan_pr_sync.py"), "--mark", url, state, str(root / "plans")],
            env=env, text=True, capture_output=True, check=False, timeout=SYNC_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"pr-state: plan sync for {url} failed: {exc}", file=sys.stderr)
        return
    took = time.monotonic() - start
    if out.returncode != 0:
        print(f"pr-state: plan sync for {url} rc={out.returncode} in {took:.1f}s: {out.stderr.strip()}", file=sys.stderr)
    else:
        print(f"plans: {out.stdout.strip().splitlines()[-1]} ({url} {state}, {took:.1f}s)", file=stream or sys.stdout, flush=True)


class Reader:
    def __init__(self, root: Path, repo: str) -> None:
        self.dir = root / repo
        ctx = base.Context(root, Path(os.environ.get("HOME", str(Path.home()))), base.load_config(root))
        self.slug = ctx.seam(repo).token("Repo slug")
        if not self.slug:
            raise Unavailable(f'missing seam key "Repo slug" in {self.dir / "CLAUDE.md"}')
        self.gh = os.environ.get("PR_STATE_GH") or str(LIB_DIR.parent / "gh-bot.sh")

    def api(self, path: str) -> object:
        """One `gh api` read with a timeout and a log line; Unavailable on any failure or non-JSON answer."""
        start = time.monotonic()
        try:
            result = subprocess.run([self.gh, "api", path], cwd=self.dir, text=True, capture_output=True, check=False,
                                    timeout=API_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"pr-state: api {path} failed after {time.monotonic() - start:.1f}s: {exc}", file=sys.stderr)
            raise Unavailable(f"gh api could not run: {exc}") from exc
        print(f"pr-state: api {path} rc={result.returncode} in {time.monotonic() - start:.1f}s", file=sys.stderr)
        if result.returncode != 0:
            raise Unavailable(f"gh api failed: {(result.stderr or result.stdout).strip()[:150]}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise Unavailable(f"gh api returned non-JSON: {exc}") from exc

    def behind_check(self, pr: dict) -> tuple[str, str]:
        """(current | behind | unknown, why). Strict rules on the PR's actual base branch, then compare behind_by."""
        base, head = pr.get("baseRefName"), pr.get("headRefOid")
        if not (isinstance(base, str) and base and isinstance(head, str) and head):
            return "unknown", "the PR base branch or head is unknown"
        quoted = urllib.parse.quote(base, safe="")
        try:
            try:
                rules = self.api(f"repos/{self.slug}/rules/branches/{quoted}")
            except Unavailable as exc:
                if NO_RULES_PLAN in str(exc):  # a private repo on a free plan cannot have rules: nothing can be strict
                    return "current", ""
                raise
            if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
                return "unknown", "the branch rules answer had an unexpected shape"
            strict = False
            for rule in rules:  # any strict rule among several counts; a rule that cannot be read is unknown, never "no"
                if rule.get("type") != "required_status_checks":
                    continue
                params = rule.get("parameters")
                flag = params.get("strict_required_status_checks_policy") if isinstance(params, dict) else None
                if not isinstance(flag, bool):
                    return "unknown", "a required-checks rule had an unexpected shape"
                strict = strict or flag
            if not strict:
                return "current", ""
            diff = self.api(f"repos/{self.slug}/compare/{quoted}...{head}")
        except Unavailable as exc:
            return "unknown", str(exc)
        behind_by = diff.get("behind_by") if isinstance(diff, dict) else None
        if not isinstance(behind_by, int) or isinstance(behind_by, bool) or behind_by < 0:
            return "unknown", "the compare answer had an unexpected shape"
        return ("behind", "") if behind_by > 0 else ("current", "")

    def ci_steps(self, pr: dict, names: list[str]) -> dict[str, str]:
        """passed: a step of that name succeeded in a job of the PR's current runs. not-run: every job was read and none
        did (missing, skipped or failed). unknown: something could not be read, so neither can be said."""
        start = time.monotonic()
        urls = [str(item.get("detailsUrl") or "") for item in latest_checks(pr.get("statusCheckRollup") or [])]
        runs = list(dict.fromkeys(match.group(1) for match in map(RUN_URL_RE.search, urls) if match))
        passed: set[str] = set()
        complete = bool(runs)
        for run_id in runs:
            if time.monotonic() - start > STEPS_BUDGET:
                complete = False
                break
            try:
                data = self.api(f"repos/{self.slug}/actions/runs/{run_id}/jobs?per_page=100")
            except Unavailable:
                complete = False
                continue
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(jobs, list) or data.get("total_count") != len(jobs):  # type: ignore[union-attr]
                complete = False
            for job in jobs if isinstance(jobs, list) else []:
                for step in (job.get("steps") if isinstance(job, dict) else None) or []:
                    if isinstance(step, dict) and step.get("conclusion") == "success":
                        passed.add(str(step.get("name") or "").strip().casefold())
        missing = "not-run" if complete else "unknown"
        return {name: "passed" if name.strip().casefold() in passed else missing for name in names}

    def read(self, number: int) -> dict:
        args = ["pr", "view", str(number), "--repo", self.slug, "--json", FIELDS]
        try:
            result = subprocess.run(
                [self.gh, *args], cwd=self.dir, text=True, capture_output=True, check=False, timeout=GH_TIMEOUT
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable(f"gh could not run: {exc}") from exc
        if result.returncode != 0:
            raise Unavailable(f"gh pr view failed: {(result.stderr or result.stdout).strip()}")
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise Unavailable(f"gh pr view returned non-JSON: {exc}") from exc
        rollup = data.get("statusCheckRollup") if isinstance(data, dict) else None
        rollup_ok = rollup is None or (isinstance(rollup, list) and all(isinstance(i, dict) for i in rollup))
        text_ok = isinstance(data, dict) and all(
            data.get(key) is None or isinstance(data[key], str)
            for key in ("state", "mergeStateStatus", "headRefOid", "mergedAt", "url", "baseRefName")
        )
        if not isinstance(data, dict) or not rollup_ok or not text_ok or not isinstance(data.get("mergeCommit") or {}, dict):
            raise Unavailable("gh pr view returned an unexpected JSON shape")
        if rollup and any(not all(isinstance(i.get(k) or "", str) for k in ("startedAt", "completedAt", "state", "name", "context", "workflowName")) for i in rollup):
            raise Unavailable("gh pr view returned an unexpected check shape")
        return data


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="pr-state.sh", description=__doc__.split("\n\n")[0])
    parser.add_argument("--stronghold", default=os.environ.get("STRONGHOLD_DIR") or str(LIB_DIR.parents[2]))
    parser.add_argument("repo_dir")
    parser.add_argument("pr_number", type=int)
    parser.add_argument("--wait", action="store_true", help="re-read until merged/closed/CI failed or --timeout")
    parser.add_argument("--timeout", type=int, default=1700, help="seconds to wait with --wait (default 1700)")
    parser.add_argument("--interval", type=int, default=30, help="seconds between reads with --wait (default 30)")
    parser.add_argument("--json", action="store_true", help="print one JSON readiness document instead of text")
    parser.add_argument("--ci-step", action="append", default=[], metavar="NAME",
                        help="with --json: also say whether the CI step NAME ran and passed on a ready PR (repeatable)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return USAGE_EXIT if exc.code else 0
    if args.json and args.wait:
        print("pr-state: --json cannot be combined with --wait", file=sys.stderr)
        return USAGE_EXIT
    try:
        reader = Reader(Path(args.stronghold), args.repo_dir)
        deadline = time.monotonic() + args.timeout
        last_verdict = ""
        while True:
            pr = reader.read(args.pr_number)
            verdict, lines, code = summarize(pr)
            if args.json:
                doc = apply_behind_check(readiness(pr), reader, pr)
                print(json.dumps(apply_ci_steps(doc, reader, pr, args.ci_step), sort_keys=True), flush=True)
            elif verdict != last_verdict or not args.wait:
                print("\n".join(lines), flush=True)
            if verdict in ("MERGED", "CLOSED") and pr.get("url"):
                record_done(Path(args.stronghold), pr["url"], verdict, sys.stderr if args.json else None)
            last_verdict = verdict
            terminal = verdict in ("MERGED", "CLOSED", "OPEN-CI-FAILED")
            if not args.wait or terminal:
                return code
            if time.monotonic() + args.interval > deadline:
                print(f"TIMEOUT: still {verdict} after {args.timeout}s", flush=True)
                return PENDING_EXIT
            time.sleep(args.interval)
    except Unavailable as exc:
        print(f"pr-state: {exc}", file=sys.stderr)
        return UNAVAILABLE_EXIT
    except (TypeError, AttributeError, ValueError, KeyError) as exc:  # unexpected payload: never exit 1 (= CLOSED)
        print(f"pr-state: unreadable PR data: {exc!r}", file=sys.stderr)
        return UNAVAILABLE_EXIT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
