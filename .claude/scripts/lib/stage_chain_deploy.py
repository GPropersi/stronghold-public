#!/usr/bin/env python3
"""Deploy proof for a master step that waits on another step being `deployed` (stdlib only).

A merged step that a later step needs `deployed` used to be a question to the user. A repo may now declare the CI job that
proves it (`Deploy proof` seam key, a job-name template with `{app}`): the masters pass then reads the push runs of the
step's merge commit from GitHub and acts on what they show.

    job `success` in a push run        -> the step is recorded `deployed` (plan-mark.sh) and the master goes on
    a run still queued or running      -> wait quietly
    the job `failure`/`timed_out`      -> one alert carrying the run's link, then wait quietly (later proof still clears it)
    skipped or missing job, no run after 1 h, 3 failed reads in a row, no merge commit, no app -> ask as today, with the reason
    no `Deploy proof` key              -> nothing here: ask as today

The reads are done by the masters pass outside the state lock, each with a timeout. A failed or unparseable read, on any
page, raises `RunReadError`: it is never a shorter list. The outside world comes in through two interfaces, `RunReader` and
`Marker`, each with a real class and a fake.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import stage_chain_alerts as alerts  # noqa: E402
import stage_result  # noqa: E402
import wf_lint_base as base  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent.parent
READ_TIMEOUT = 60.0  # one GitHub call
CHECK_EVERY = 120  # seconds between reads of the same step (the pass runs every minute)
NO_RUN_AFTER = 3600  # no push run for the merge commit this long after the wait began: ask
READS_FAILING = 3  # failed reads in a row before the user is asked
PAGE = 100
MAX_PAGES = 10
FAILED_JOBS = ("failure", "timed_out")
OPEN_RUNS = ("queued", "in_progress", "waiting", "pending", "requested")
SHA_RE = stage_result.SHA_RE  # the one shared 40-hex pattern
APP_RE = re.compile(r"\bapp[:=]\s*([a-z0-9][a-z0-9._-]*)", re.IGNORECASE)
KEY = "Deploy proof"


class RunReadError(Exception):
    pass


# ----------------------------------------------------------------------------- reading the push runs

class RunReader:
    def push_runs(self, repo_dir: str, sha: str, timeout: float) -> list[dict]:
        """Every push run for the commit: `[{id, branch, attempt, status, conclusion, url, jobs: [{name, conclusion}]}]`
        (`branch` is the run's head branch). Raises
        RunReadError when any read fails; an empty list only means GitHub shows no run."""
        raise NotImplementedError


class RealRunReader(RunReader):
    """`gh-bot.sh api` with the cwd inside the sub-repo (the installation comes from the cwd's origin)."""

    def __init__(self, script: Path | None = None) -> None:
        self.script = script or SCRIPTS / "gh-bot.sh"

    def api(self, cwd: Path, path: str, timeout: float) -> dict:
        code, out, err = stage_result.run_full([str(self.script), "api", path], cwd, timeout)
        if code == 124:
            raise RunReadError(f"GitHub did not answer in {timeout:g}s")
        if code != 0:
            raise RunReadError(f"gh-bot.sh api exit {code}: {stage_result.mask(err.strip())[-120:] or 'no output'}")
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise RunReadError("GitHub's answer is not JSON") from exc
        if not isinstance(data, dict):
            raise RunReadError("GitHub's answer is not an object")
        return data

    def pages(self, cwd: Path, path: str, field: str, timeout: float) -> list[dict]:
        """Every item of a paged list (`total_count` says when to stop); a missing field or a short read is an error."""
        items: list[dict] = []
        for number in range(1, MAX_PAGES + 1):
            data = self.api(cwd, f"{path}{'&' if '?' in path else '?'}per_page={PAGE}&page={number}", timeout)
            page, total = data.get(field), data.get("total_count")
            if not isinstance(page, list) or not all(isinstance(item, dict) for item in page) or not isinstance(total, int):
                raise RunReadError(f"GitHub's {field} answer has an unexpected shape")
            items += page
            if len(items) >= total:
                return items
            if not page:
                raise RunReadError(f"GitHub listed {total} {field} but gave {len(items)}")
        raise RunReadError(f"more than {MAX_PAGES} pages of {field}")

    def push_runs(self, repo_dir: str, sha: str, timeout: float) -> list[dict]:
        cwd = stage_result.resolve_repo_dir(repo_dir)
        if cwd is None or not cwd.is_dir() or not SHA_RE.match(sha):
            raise RunReadError("the repository folder or the commit is not usable")
        out = []
        for item in self.pages(cwd, f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}&event=push", "workflow_runs", timeout):
            ident = item.get("id")
            if not isinstance(ident, int) or isinstance(ident, bool) or not isinstance(item.get("status"), str):
                raise RunReadError("a run has no id or status")
            jobs = []
            for job in self.pages(cwd, f"repos/{{owner}}/{{repo}}/actions/runs/{ident}/jobs?filter=latest", "jobs", timeout):
                if not isinstance(job.get("name"), str) or not isinstance(job.get("conclusion"), (str, type(None))):
                    raise RunReadError("a job has no name")
                jobs.append({"name": job["name"], "conclusion": job["conclusion"]})
            url = item.get("html_url")
            branch = item.get("head_branch")
            out.append({"id": ident, "branch": branch if isinstance(branch, str) else "", "attempt": item.get("run_attempt") if isinstance(item.get("run_attempt"), int) else 1,
                        "status": item["status"], "conclusion": item.get("conclusion"),
                        "url": url if isinstance(url, str) else "", "jobs": jobs})
        return out


class FakeRunReader(RunReader):
    """`answers` is the outcomes of the reads, consumed in order (the last repeats): each a list of runs, or an Exception to
    raise. `on_read` runs at the start of every read (a test uses it to prove no lock is held)."""

    def __init__(self, answers: list | None = None, on_read: object = None) -> None:
        self.answers = list(answers) if answers else [[]]
        self.on_read = on_read
        self.calls: list[tuple[str, str, float]] = []

    def push_runs(self, repo_dir: str, sha: str, timeout: float) -> list[dict]:
        self.calls.append((repo_dir, sha, timeout))
        if self.on_read is not None:
            self.on_read()
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return [dict(item) for item in answer]


# ----------------------------------------------------------------------------- rerunning failed jobs (main-branch watch)

class Rerunner:
    def rerun(self, repo_dir: str, run_id: int, timeout: float) -> str | None:
        """Rerun the failed jobs of one run; None when GitHub took the command, else the error text."""
        raise NotImplementedError


class RealRerunner(Rerunner):
    """`gh-bot.sh run rerun <id> --failed` with the cwd inside the sub-repo (the installation comes from the cwd's origin)."""

    def __init__(self, script: Path | None = None) -> None:
        self.script = script or SCRIPTS / "gh-bot.sh"

    def rerun(self, repo_dir: str, run_id: int, timeout: float) -> str | None:
        cwd = stage_result.resolve_repo_dir(repo_dir)
        if cwd is None or not cwd.is_dir() or not isinstance(run_id, int) or run_id <= 0:
            return "the repository folder or the run is not usable"
        code, _out, err = stage_result.run_full([str(self.script), "run", "rerun", str(run_id), "--failed"], cwd, timeout)
        if code == 124:
            return f"GitHub did not answer in {timeout:g}s"
        if code != 0:
            return f"gh-bot.sh run rerun exit {code}: {stage_result.mask(err.strip())[-120:] or 'no output'}"
        return None


class FakeRerunner(Rerunner):
    """`errors` is the outcomes of the calls, consumed in order (the last repeats): None for taken, else the error text.
    `on_call` runs at the start of every call (a test uses it to prove no lock is held)."""

    def __init__(self, errors: list | None = None, on_call: object = None) -> None:
        self.errors = list(errors) if errors else [None]
        self.on_call = on_call
        self.calls: list[tuple[str, int, float]] = []

    def rerun(self, repo_dir: str, run_id: int, timeout: float) -> str | None:
        self.calls.append((repo_dir, run_id, timeout))
        if self.on_call is not None:
            self.on_call()
        return self.errors.pop(0) if len(self.errors) > 1 else self.errors[0]


# ----------------------------------------------------------------------------- recording the proof

class Marker:
    def mark(self, plan: str, label: str, level: str, timeout: float) -> dict:
        """{code, error}: `plan-mark.sh <bucket>/<master> deployed <step>`."""
        raise NotImplementedError


class RealMarker(Marker):
    def mark(self, plan: str, label: str, level: str, timeout: float) -> dict:
        code, _out, err = stage_result.run_full([str(SCRIPTS / "plan-mark.sh"), plan, level, label], stage_result.stronghold_root(), timeout)
        return {"code": code, "error": stage_result.mask(err.strip())[-160:] if code else ""}


class FakeMarker(Marker):
    def __init__(self, code: int = 0, error: str = "") -> None:
        self.code, self.error = code, error
        self.calls: list[tuple[str, str, str]] = []

    def mark(self, plan: str, label: str, level: str, timeout: float) -> dict:
        self.calls.append((plan, label, level))
        return {"code": self.code, "error": self.error}


# ----------------------------------------------------------------------------- judging the runs

@dataclass
class Verdict:
    kind: str  # proven | waiting | failed | ask
    reason: str = ""
    link: str = ""
    run: str = ""  # `<run id>:<attempt>` of the run the verdict rests on


def judge(runs: list[dict], job: str, age: int, default_branch: str) -> Verdict:
    """What the push runs say about the deploy job. Only runs on the default branch count: a same-sha run of another
    branch proves nothing. Success anywhere proves it; a failed job beats a run still going."""
    runs = [run for run in runs if run.get("branch") == default_branch]
    if not runs:
        return Verdict("ask", "GitHub shows no push run for the merge commit after 1 h") if age >= NO_RUN_AFTER \
            else Verdict("waiting")
    failed = None
    for run in runs:
        for item in run["jobs"]:
            if item["name"] == job and item["conclusion"] == "success":
                return Verdict("proven", run=f"{run['id']}:{run['attempt']}")
            if item["name"] == job and item["conclusion"] in FAILED_JOBS and failed is None:
                failed = run
    if failed is not None:
        return Verdict("failed", f"the deploy job {job} failed", failed["url"], f"{failed['id']}:{failed['attempt']}")
    if any(run["status"] in OPEN_RUNS for run in runs):
        return Verdict("waiting")
    seen = any(item["name"] == job for run in runs for item in run["jobs"])
    return Verdict("ask", f"the deploy job {job} was {'skipped or cancelled' if seen else 'not in the push runs'}")


def app_of(title: str) -> str | None:
    found = APP_RE.search(title or "")
    return found.group(1).lower() if found else None


def merge_commit_of(chains: list[dict], bucket: str, master: str, label: str) -> str | None:
    """The newest merge commit a chain of that master step recorded when its PR merged."""
    best: tuple[int, str] | None = None
    for chain in chains:
        parent = chain.get("parent") if isinstance(chain.get("parent"), dict) else {}
        sha = chain.get("merge_commit")
        if parent.get("master_repo") == bucket and parent.get("master") == master and str(parent.get("step")) == label \
                and isinstance(sha, str) and SHA_RE.match(sha):
            stamp = chain.get("updated_at") if isinstance(chain.get("updated_at"), int) else 0
            if best is None or stamp >= best[0]:
                best = (stamp, sha)
    return best[1] if best else None


# ----------------------------------------------------------------------------- the watch

@dataclass
class Effects:
    deploy: dict  # the run's new `deploy` record
    actions: list[dict]  # notices and events for the pass to save
    marked: bool  # a step was recorded deployed: the master must be read again


class DeployWatch:
    def __init__(self, runs: RunReader, marker: Marker) -> None:
        self.runs, self.marker = runs, marker

    def inspect(self, run: dict, read: object, chains: list[dict], now: int, budget: object) -> Effects:
        """Look at every `deployed` record wait in `read.steps` (changed in place: a quiet wait becomes kind `step`, an
        unproven one keeps its reason in its text). Never holds a lock; every GitHub call has a timeout from `budget`."""
        state = {key: dict(value) for key, value in (run.get("deploy") or {}).items() if isinstance(value, dict)}
        effects = Effects(state, [], False)
        seen: set[str] = set()
        for step in read.steps:
            step["waits"] = [dict(wait) for wait in step["waits"]]  # what is changed below belongs to this pass alone
            for wait in step["waits"]:
                if wait.get("kind") == "record" and wait.get("level") == "deployed" and wait.get("target"):
                    key = f"{wait['target']}:{wait['step']}"
                    seen.add(key)
                    self.one(run, read, chains, now, budget, wait, key, effects)
        for key in [key for key in state if key not in seen]:
            del state[key]  # the step is no longer waited on
        return effects

    def one(self, run: dict, read: object, chains: list[dict], now: int, budget: object, wait: dict, key: str, effects: Effects) -> None:
        bucket, _, master = wait["target"].partition("/")
        entry = effects.deploy.setdefault(key, {"since": now, "fails": 0})
        repo_dir = next((name for name, value in read.repo_buckets.items() if value == bucket), None)
        seam = base.Seam(stage_result.stronghold_root() / repo_dir / "CLAUDE.md") if repo_dir else None
        template = seam.token(KEY) if seam else ""
        if not template:
            effects.deploy.pop(key, None)  # no key: the user records it, as today
            return
        sha = entry.get("sha") or merge_commit_of(chains, bucket, master, wait["step"])
        if sha:
            entry["sha"] = sha
        app = app_of(wait.get("title", ""))
        if "{app}" in template and not app:
            return self.ask(wait, entry, "the step's title names no app (write `app: <name>`)")
        if not sha:
            return self.ask(wait, entry, "no merge commit was recorded for the step")
        default_branch = seam.token("Default branch")
        if not default_branch:
            return self.ask(wait, entry, "the repo declares no Default branch, so no run can count as proof")
        job = template.replace("{app}", app or "")
        last = entry.get("last") if isinstance(entry.get("last"), dict) else None
        if last is not None and now < entry.get("next_at", 0):
            return self.apply(run, wait, entry, Verdict(**last), effects, now, bucket, master)  # the last reading still stands
        timeout = budget.call_timeout(READ_TIMEOUT)
        if timeout is None:
            return self.apply(run, wait, entry, Verdict(**last) if last else Verdict("waiting"), effects, now, bucket, master)
        try:
            runs = self.runs.push_runs(repo_dir, sha, timeout)
        except RunReadError as exc:
            entry["fails"] = entry.get("fails", 0) + 1
            entry["next_at"] = now + CHECK_EVERY
            stage_result.log(f"deploy proof: read for {key} failed ({entry['fails']}): {exc}")
            if entry["fails"] >= READS_FAILING:
                return self.ask(wait, entry, f"GitHub could not be read {entry['fails']} times in a row ({stage_result.mask(str(exc))[:80]})")
            return self.apply(run, wait, entry, Verdict("waiting"), effects, now, bucket, master)
        entry["fails"], entry["next_at"] = 0, now + CHECK_EVERY
        verdict = judge(runs, job, now - entry["since"], default_branch)
        entry["last"] = {"kind": verdict.kind, "reason": verdict.reason, "link": verdict.link, "run": verdict.run}
        self.apply(run, wait, entry, verdict, effects, now, bucket, master)

    @staticmethod
    def ask(wait: dict, entry: dict, reason: str) -> None:
        wait["text"] = f"{wait['text']} (it cannot be proven: {reason})"[:300]
        entry["last"] = {"kind": "ask", "reason": reason, "link": "", "run": ""}

    def apply(self, run: dict, wait: dict, entry: dict, verdict: Verdict, effects: Effects, now: int, bucket: str, master: str) -> None:
        label = wait["step"]
        if verdict.kind == "proven":
            result = self.marker.mark(f"{bucket}/{master}", label, "deployed", 60.0)
            if result.get("code") == 0:
                effects.marked = True
                effects.actions.append({"type": "event", "name": "master-deploy-proven", "master_id": run["master_id"],
                                        "step": label, "run": verdict.run})
                return
            return self.ask(wait, entry, f"the deploy is proven but recording it failed ({result.get('error') or result.get('code')})")
        if verdict.kind == "ask":
            wait["text"] = f"{wait['text']} (it cannot be proven: {verdict.reason})"[:300]
            return
        wait["kind"] = "step"  # waiting, or failed and already told: quiet, and the next reading may still clear it
        wait["command"] = ""
        if verdict.kind == "failed" and entry.get("alerted") != verdict.run:
            entry["alerted"] = verdict.run
            link = verdict.link if alerts.RUN_LINK_RE.match(verdict.link or "") else None
            text = f"Step {label} of {master} merged but its deploy job failed ({verdict.reason[:80]})."
            effects.actions.append({"type": "notice", "key": f"deploy-failed:{label}:{verdict.run}", "kind": "info", "text": text,
                                    "step": label, "link": link})
