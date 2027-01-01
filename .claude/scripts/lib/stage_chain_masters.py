#!/usr/bin/env python3
"""The masters pass: the cron job that walks every unfinished master run (stdlib only).

`stage-chain.sh masters` runs once a minute under its own lock (a second pass exits 0 at once). It never launches a
session and never merges, approves or answers anything: it creates the chain of a step (or of the master's review),
asks `plan-lifecycle.sh reconcile` to record a merge that happened, and syncs the plans store. The rules are in
`stage_chain_master.step`; this module supplies what those rules read (the view) and carries out what they ask for.

The outside world comes in through four interfaces, each with a real class and a fake: `MasterReader` (the parsed
master and its resolver answers), `Reconciler`, `Syncer` and `ChainStarter` (the preconditions a typed start checks),
plus a `Clock`. A pass never holds the state lock while it waits on a call: it reads under the lock, calls outside it,
then re-reads under the lock and drops its decision when the run, its chains, the kill switch or the mode changed.

Time: the whole pass has 240 s inside the 300 s outer timeout. Every external call gets min(its own limit, remaining
minus 15 s) and is not started when that is under 30 s; a chain is not created when remaining minus 15 s is under 30 s.
A skipped call is a delay, never a counted attempt.

Crash points (`STAGE_CHAIN_CRASH_AFTER`): `master-chain-saved` (chain saved, run not yet: the next pass adopts the
chain by its `parent`) and `master-reconciled` (reconcile returned, result not yet saved: if the step then reads
merged the run advances without having set `sync_pending`, and the plans sweeper commits what reconcile wrote; if it
still reads unmerged the next pass reconciles again, which costs no second chain).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import plan_deps  # noqa: E402
import plan_lifecycle  # noqa: E402
import plan_parse  # noqa: E402
import stage_chain  # noqa: E402
import stage_chain_alerts as alerts  # noqa: E402
import stage_chain_cli as cli  # noqa: E402
import stage_chain_deploy as deploy  # noqa: E402
import stage_chain_landing as landing  # noqa: E402
import stage_chain_master as master  # noqa: E402
import stage_chain_steps  # noqa: E402
import stage_chain_store as store  # noqa: E402
import stage_result  # noqa: E402
import wf_lint_base as base  # noqa: E402

PASS_BUDGET = 240.0  # seconds of work in a pass (the outer timeout is 300)
MARGIN = 15.0  # kept free after the last call
MIN_CALL = 30.0  # a call with less time than this is not started
LOCK_WAIT = 5.0  # the state lock, per read or save
ROUNDS = 3  # reconcile, then sync, then the decision that follows both
MASTER_CRASH_STEPS = ("master-chain-saved", "master-reconciled")  # a separate set: cli.CRASH_STEPS is a launch pin
SCRIPTS = Path(__file__).resolve().parent.parent
REVIEW_STAGE = cli.DEFAULT_FROM  # where the master's own review chain starts


def log(text: str) -> None:
    stamp = datetime.fromtimestamp(stage_result.now(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} stage-chain masters: {stage_result.mask(text)}", file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------- clock and budget

class Clock:
    def wall(self) -> int:
        raise NotImplementedError

    def mono(self) -> float:
        raise NotImplementedError


class RealClock(Clock):
    def wall(self) -> int:
        return stage_result.now()

    def mono(self) -> float:
        return time.monotonic()


class FakeClock(Clock):
    """Time that moves only when a test (or a fake call that "takes" seconds) says so."""

    def __init__(self, wall: int, mono: float = 0.0) -> None:
        self.at, self.m = wall, mono

    def wall(self) -> int:
        return self.at

    def mono(self) -> float:
        return self.m

    def advance(self, seconds: float) -> None:
        self.m += seconds
        self.at += int(seconds)


class Budget:
    def __init__(self, clock: Clock, total: float = PASS_BUDGET) -> None:
        self.clock, self.total, self.start = clock, total, clock.mono()

    def remaining(self) -> float:
        return self.total - (self.clock.mono() - self.start)

    def call_timeout(self, limit: float) -> float | None:
        """The timeout a call may have, or None when there is not enough time left to start it."""
        value = min(limit, self.remaining() - MARGIN)
        return value if value >= MIN_CALL else None

    def can_create(self) -> bool:
        return self.remaining() - MARGIN >= MIN_CALL


# ----------------------------------------------------------------------------- the master, as the rules read it

@dataclass
class MasterRead:
    steps: list[dict]
    plan_exists: list[str] = field(default_factory=list)
    repo_buckets: dict[str, str] = field(default_factory=dict)
    master_dir: str = "stronghold"


class MasterReader:
    def read(self, run: dict) -> MasterRead:
        """The master's steps as the view wants them. Raises MasterUnreadable when the master cannot be read."""
        raise NotImplementedError


class MasterUnreadable(Exception):
    pass


class FakeMasterReader(MasterReader):
    """A master a test edits: `steps` is the list of view steps; `set(label, **fields)` changes one."""

    def __init__(self, steps: list[dict], master_dir: str = "stronghold", repo_buckets: dict[str, str] | None = None,
                 plan_exists: list[str] | None = None) -> None:
        self.steps, self.master_dir = steps, master_dir
        self.repo_buckets, self.plan_exists = repo_buckets or {}, plan_exists or []
        self.reads = 0
        self.error: str | None = None

    def set(self, label: str, **fields: object) -> None:
        for item in self.steps:
            if item["label"] == label:
                item.update(fields)

    def read(self, run: dict) -> MasterRead:
        self.reads += 1
        if self.error:
            raise MasterUnreadable(self.error)
        return MasterRead([dict(item) for item in self.steps], list(self.plan_exists), dict(self.repo_buckets), self.master_dir)


def step_label_numbers(path: Path, doc: plan_parse.PlanDoc) -> list[str]:
    try:
        lettered = plan_deps.lettered_steps(path.read_text().splitlines())
    except OSError:
        lettered = []
    return [str(item.n) for item in doc.steps] + [str(item.n) for item in lettered]


class RealMasterReader(MasterReader):
    """Reads the master through the same resolver the plan board uses, so the pass and `make plan-next` agree."""

    def read(self, run: dict) -> MasterRead:
        try:
            path = stage_result.find_plan(run["repo"], run["plan"])
        except stage_result.Ambiguous as exc:
            raise MasterUnreadable(str(exc)) from exc
        if path is None:
            raise MasterUnreadable(f"{run['repo']}/{run['plan']} not found")
        try:
            doc = plan_parse.parse_plan(path)
            resolver = stage_chain_steps.RealStepGate.resolver()
            index = plan_lifecycle.plan_index(self.store())
        except Exception as exc:  # noqa: BLE001 - the pass logs it per run and carries on with the next
            raise MasterUnreadable(f"{run['repo']}/{run['plan']} cannot be read ({type(exc).__name__}: "
                                   f"{stage_result.mask(str(exc))[:200]})") from exc
        results = {item.label: item for item in resolver.results if (item.bucket, item.stem) == (run["repo"], run["plan"])}
        steps = []
        for label in step_label_numbers(path, doc):
            found = resolver.lookup(run["repo"], run["plan"], label)
            if found is not None:
                steps.append(self.view_step(path, run, label, found, results.get(label), resolver))
        buckets, master_dir = self.repo_buckets(run["repo"])
        return MasterRead(steps, sorted(f"{bucket}/{Path(item).stem}" for bucket, _state, _topic, item in index), buckets, master_dir)

    @staticmethod
    def store() -> plan_lifecycle.Store:
        plans = plan_lifecycle.Store(stage_result.stronghold_root())
        plans.plans = stage_result.plans_dir()
        return plans

    @staticmethod
    def repo_buckets(master_bucket: str) -> tuple[dict[str, str], str]:
        """(repo directory -> Plans bucket, the master's own directory); `stronghold` is both name and bucket for ~/code."""
        root, buckets = stage_result.stronghold_root(), {}
        try:
            children = sorted(child for child in root.iterdir() if (child / "CLAUDE.md").is_file())
        except OSError:
            return {}, "stronghold"
        for child in children:
            token = base.Seam(child / "CLAUDE.md").token("Plans bucket")
            if token:
                buckets[child.name] = token
        master_dir = "stronghold" if master_bucket == "stronghold" else next(
            (name for name, token in buckets.items() if token == master_bucket), master_bucket)
        return buckets, master_dir

    def view_step(self, path: Path, run: dict, label: str, found: tuple, result: plan_deps.StepResult | None,
                  resolver: plan_deps.Resolver) -> dict:
        _doc, parsed, rank = found
        sub_plan, started, reviewed = cli.sub_plan_state(path, parsed)
        return {"label": label, "title": parsed.title, "branch": parsed.branch, "sub_plan": sub_plan, "sub_started": started,
                "sub_reviewed": reviewed, "rank": rank, "state": result.state if result else None,
                "status": (parsed.status or "todo")[:60], "reasons": list(result.reasons) if result else [],
                "waits": [self.wait_of(item, resolver) for item in result.unmet] if result else []}

    @staticmethod
    def wait_of(unmet: plan_deps.Unmet, resolver: plan_deps.Resolver | None = None) -> dict:
        dep = unmet.dep
        if dep.kind in ("after", "event"):
            return {"kind": dep.kind, "text": dep.text or dep.date or dep.kind, "command": ""}
        # `unmet.target` is the resolved (bucket, plan, step): a dependency written without a plan (`Depends on: step 3`)
        # has no `dep.bucket` or `dep.stem`
        bucket, stem, label = unmet.target if isinstance(unmet.target, tuple) and len(unmet.target) == 3 else (
            dep.bucket, dep.stem, dep.label)
        if unmet.needed_level in ("deployed", "live-checked") and unmet.current_status == "merged":
            command = f"make plan-step-status PLAN={bucket}/{stem} STEP={label} TO={unmet.needed_level}"
            wait = {"kind": "record", "text": f"step {label} of {stem} to be {unmet.needed_level}", "command": command,
                    "target": f"{bucket}/{stem}", "step": str(label), "level": unmet.needed_level}
            found = resolver.lookup(bucket, stem, label) if resolver is not None and bucket and stem and label else None
            if found is not None:
                wait["title"] = str(found[1].title or "")[:200]
            return wait
        return {"kind": "step", "text": f"step {label or ''} of {stem or bucket or ''}".strip(), "command": ""}


# ----------------------------------------------------------------------------- calls out

def run_logged(what: str, command: list[str], timeout: float, cwd: Path | None = None,
               env: dict[str, str] | None = None) -> dict:
    """One external call with its own timeout, logged with its result code and duration. Never raises."""
    started = time.monotonic()
    log(f"{what}: start (timeout {timeout:g}s)")
    try:
        proc = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                start_new_session=True, env=env)
    except OSError as exc:
        log(f"{what}: could not run ({type(exc).__name__})")
        return {"code": 127, "timeout": False, "error": f"could not run: {type(exc).__name__}"}
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        log(f"{what}: timed out after {timeout:g}s")
        return {"code": None, "timeout": True, "error": f"timed out after {timeout:g}s"}
    error = stage_result.mask((output or "").strip()[-300:])
    log(f"{what}: rc={proc.returncode} in {time.monotonic() - started:.1f}s" + (f": {error}" if proc.returncode else ""))
    return {"code": proc.returncode, "timeout": False, "error": error if proc.returncode else ""}


class Reconciler:
    def reconcile(self, repo: str, topic: str, timeout: float) -> dict:
        """{code, timeout, error}: `plan-lifecycle.sh reconcile <repo> <topic> --merged`."""
        raise NotImplementedError


class RealReconciler(Reconciler):
    def reconcile(self, repo: str, topic: str, timeout: float) -> dict:
        return run_logged("reconcile", [str(SCRIPTS / "plan-lifecycle.sh"), "reconcile", repo, topic, "--merged"], timeout,
                          stage_result.stronghold_root())


class Syncer:
    def sync(self, message: str, timeout: float) -> dict:
        raise NotImplementedError


class RealSyncer(Syncer):
    def sync(self, message: str, timeout: float) -> dict:
        return run_logged("sync", [str(SCRIPTS / "stronghold-sync.sh"), message], timeout, stage_result.stronghold_root(),
                          env=stage_result.sync_env(timeout))


class FakeCalls:
    """Shared by the fake Reconciler and Syncer: scripted answers (one dict, or a list consumed in order, the last one
    repeating), an optional cost in fake seconds, and a log of every call."""

    def __init__(self, answers: dict | list[dict] | None = None, clock: FakeClock | None = None, cost: float = 0.0) -> None:
        self.answers = answers if answers is not None else {"code": 0, "timeout": False, "error": ""}
        self.clock, self.cost = clock, cost
        self.calls: list[tuple] = []

    def answer(self, call: tuple) -> dict:
        self.calls.append(call)
        if self.clock is not None and self.cost:
            self.clock.advance(self.cost)
        if isinstance(self.answers, list):
            return dict(self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])
        return dict(self.answers)


class FakeReconciler(Reconciler, FakeCalls):
    """`merges` is (a FakeMasterReader, a step label): a reconcile that exits 0 then shows that step as merged."""

    def __init__(self, answers: dict | list[dict] | None = None, clock: FakeClock | None = None, cost: float = 0.0,
                 merges: tuple[FakeMasterReader, str] | None = None) -> None:
        FakeCalls.__init__(self, answers, clock, cost)
        self.merges = merges

    def reconcile(self, repo: str, topic: str, timeout: float) -> dict:
        result = self.answer((repo, topic, timeout))
        if self.merges is not None and result.get("code") == 0 and not result.get("timeout"):
            self.merges[0].set(self.merges[1], rank=master.MERGED, status="merged")
        return result


class FakeSyncer(Syncer, FakeCalls):
    def __init__(self, answers: dict | list[dict] | None = None, clock: FakeClock | None = None, cost: float = 0.0) -> None:
        FakeCalls.__init__(self, answers, clock, cost)

    def sync(self, message: str, timeout: float) -> dict:
        return self.answer((message, timeout))


class ChainStarter:
    def check(self, bucket: str, plan: str, from_stage: str, parent: dict | None, chains: list[dict]) -> dict | None:
        """None when a chain may start, else {code: name, text, chain_id?} (the refusal a typed start would give)."""
        raise NotImplementedError


class RealChainStarter(ChainStarter):
    def __init__(self, gate: stage_chain_steps.StepGate | None = None) -> None:
        self.gate = gate if gate is not None else stage_chain_steps.RealStepGate()

    def check(self, bucket: str, plan: str, from_stage: str, parent: dict | None, chains: list[dict]) -> dict | None:
        try:
            cli.start_checks(f"{bucket}/{plan}", from_stage, chains, masters_pass=True, parent=parent, step_gate=self.gate)
        except cli.Refusal as exc:
            return self.named(exc.code, str(exc), bucket, plan, chains)
        except Exception as exc:  # noqa: BLE001 - an unexpected failure is a refusal, never a start
            return {"code": "UNCHECKED", "text": f"the start check failed ({type(exc).__name__}: {stage_result.mask(str(exc))[:200]})"}
        return None

    @staticmethod
    def named(code: int, text: str, bucket: str, plan: str, chains: list[dict]) -> dict:
        names = {cli.NO_PLAN: "NO_PLAN", cli.ACTIVE_CHAIN: "ACTIVE_CHAIN", cli.OFF_PRESENT: "OFF_PRESENT",
                 cli.NO_ALERTS: "NO_ALERTS", cli.STARTED: "STARTED", cli.NO_RECORD: "NO_RECORD"}
        out = {"code": names.get(code, f"EXIT_{code}"), "text": text}
        if code == cli.ACTIVE_CHAIN:
            active = master.active_chain_by_name(chains, bucket, plan)
            if active is not None:
                out["chain_id"] = active["chain_id"]
        return out


class FakeChainStarter(ChainStarter):
    """Refuses what `refusals` maps from `<bucket>/<plan>` to a refusal dict; records every check."""

    def __init__(self, refusals: dict[str, dict] | None = None) -> None:
        self.refusals = refusals or {}
        self.calls: list[tuple] = []

    def check(self, bucket: str, plan: str, from_stage: str, parent: dict | None, chains: list[dict]) -> dict | None:
        self.calls.append((bucket, plan, from_stage, parent))
        return self.refusals.get(f"{bucket}/{plan}")


# ----------------------------------------------------------------------------- the pass

@dataclass
class Snapshot:
    """What a decision was based on, re-read under the lock before anything is saved."""

    run: dict
    chains: list[dict]
    bad: int
    off: object
    mode: str
    proven: bool


@dataclass
class Outcome:
    run: dict
    actions: list[dict]
    reconciled: dict | None = None


def chain_signature(chains: list[dict], master_id: str) -> list[tuple]:
    out = []
    for chain in chains:
        parent = chain.get("parent") if isinstance(chain.get("parent"), dict) else {}
        if parent.get("master_id") == master_id:
            out.append((chain["chain_id"], chain["state"], chain["state_since"], chain["updated_at"]))
    return sorted(out)


def active_names(chains: list[dict]) -> list[tuple]:
    return sorted((chain["repo"], chain["plan"], chain["chain_id"]) for chain in chains if chain["state"] in stage_chain.ACTIVE)


class MastersPass:
    def __init__(self, reader: MasterReader, reconciler: Reconciler, syncer: Syncer, starter: ChainStarter,
                 clock: Clock | None = None, deploy_watch: deploy.DeployWatch | None = None) -> None:
        self.reader, self.reconciler, self.syncer, self.starter = reader, reconciler, syncer, starter
        self.deploy = deploy_watch  # None: no deploy proof (every `deployed` wait asks the user, as it always did)
        self.clock = clock or RealClock()
        self.budget = Budget(self.clock)

    # ---- the pass
    def run_pass(self) -> int:
        paused = landing.pause_reason()  # `stronghold-land.sh` is updating the live tree (or left it unfinished)
        if paused:
            log(f"masters pass skipped: {paused}")
            return 0
        try:
            with store.locked(0, "masters-lock"):
                self.walk()
        except store.LockBusy:
            log("another masters pass is running; this one ends")
        return 0

    def walk(self) -> None:
        stamp = self.clock.wall()
        try:
            runs, bad = master.load_runs()
        except store.StoreError as exc:
            log(f"cannot list master runs: {exc}")
            return
        if bad:
            log("unreadable master run files: " + ", ".join(f"{name} ({why})" for name, why in bad))
        for run in self.rotate([item for item in runs if master.needs_visit(item)]):
            try:
                self.process(run["master_id"])
            except Exception as exc:  # noqa: BLE001 - one run's failure never stops the others
                text = f"{type(exc).__name__}: {str(exc)[:200]}"
                log(f"run {run['master_id']} failed: {text}")
                store.append_events_quietly([{"ts": self.clock.wall(), "event": "master-pass-failed",
                                              "master": run["master_id"], "error": stage_result.mask(text)}])
        cli.rotate_cron_log(cli.masters_cron_log_path())
        log(f"pass done: {len(runs)} run(s), {self.clock.wall() - stamp:.1f}s")
        store.write_heartbeat(max(stamp, self.clock.wall()), master.HEARTBEAT_FILE)

    def rotate(self, runs: list[dict]) -> list[dict]:
        """Every unfinished run once, starting after the one the last pass ended on, so a slow run cannot starve the rest."""
        ordered = sorted(runs, key=lambda item: item["master_id"])
        path = store.state_dir() / "masters-cursor"
        try:
            last = path.read_text().strip()
        except OSError:
            last = ""
        after = [item for item in ordered if item["master_id"] > last]
        return after + [item for item in ordered if item["master_id"] <= last]

    # ---- one run
    def snapshot(self, master_id: str) -> Snapshot | None:
        try:
            with store.locked(LOCK_WAIT):
                run = master.load_run(master_id)
                chains, bad = store.load_chains()
                stamp = self.clock.wall()
                return Snapshot(run, chains, len(bad), store.read_off(), store.read_mode(), store.alerts_proven(stamp))
        except store.LockBusy as exc:
            log(f"run {master_id} skipped: {exc} (no state change)")
            return None

    def process(self, master_id: str) -> None:
        snap = self.snapshot(master_id)
        if snap is None or not master.needs_visit(snap.run):
            return
        self.remember(master_id)
        if snap.off is not False:
            return
        try:
            read = self.reader.read(snap.run)
        except MasterUnreadable as exc:
            raise RuntimeError(f"the master cannot be read: {exc}") from exc
        effects = self.watch_deploys(snap, read)
        if effects is not None and effects.marked:
            read = self.reread(snap, read)  # the recorded step no longer waits; the others answer from their saved reading
            effects = self.watch_deploys(snap, read, effects)
        outcome = self.decide(snap, read)
        if effects is not None:
            self.add_deploy_effects(snap, outcome, effects)
        self.commit(snap, outcome)

    def watch_deploys(self, snap: Snapshot, read: MasterRead, before: deploy.Effects | None = None) -> deploy.Effects | None:
        """The deploy proof of the steps this run waits on (outside the state lock, each GitHub read with its own timeout).
        Only a live run marks or reads; a practice or observing run is left as it is."""
        if self.deploy is None or snap.mode != "live" or snap.run["practice"]:
            return None
        run = snap.run if before is None else {**snap.run, "deploy": before.deploy}
        try:
            found = self.deploy.inspect(run, read, snap.chains, self.clock.wall(), self.budget)
        except Exception as exc:  # noqa: BLE001 - a broken proof never stops the master: it asks as today
            log(f"run {snap.run['master_id']}: deploy proof failed ({type(exc).__name__}: {stage_result.mask(str(exc))[:200]})")
            return before
        if before is not None:
            found.actions = before.actions + found.actions
            found.marked = False
        return found

    @staticmethod
    def add_deploy_effects(snap: Snapshot, outcome: Outcome, effects: deploy.Effects) -> None:
        outcome.actions += effects.actions
        if outcome.run is snap.run:
            return  # an unusable run file changes nothing
        if effects.deploy != (outcome.run.get("deploy") or {}):
            if effects.deploy:
                outcome.run["deploy"] = effects.deploy
            else:
                outcome.run.pop("deploy", None)

    def remember(self, master_id: str) -> None:
        try:
            store.write_atomic(store.state_dir() / "masters-cursor", master_id + "\n")
        except OSError as exc:
            log(f"could not save the pass cursor ({type(exc).__name__})")

    # ---- the decision
    def decide(self, snap: Snapshot, read: MasterRead) -> Outcome:
        rec_result: dict | None = None
        syn_result: dict | None = None
        reconciled: dict | None = None
        out = Outcome(snap.run, [])
        for _ in range(ROUNDS):
            now = self.clock.wall()
            view = self.build_view(snap, read, rec_result, syn_result)
            new_run, actions = master.step(snap.run, view, now)
            calls = [a for a in actions if a["type"] in ("reconcile", "sync")]
            fresh = [a for a in calls if (a["type"] == "reconcile" and rec_result is None) or (a["type"] == "sync" and syn_result is None)]
            out = Outcome(new_run, [a for a in actions if a["type"] not in ("reconcile", "sync")], reconciled)
            if not fresh:
                break
            for action in fresh:
                if action["type"] == "reconcile":
                    rec_result, read = self.do_reconcile(snap, action, read)
                    reconciled = rec_result
                else:
                    syn_result = self.do_sync(new_run, action)
        out.reconciled = reconciled
        return out

    def do_reconcile(self, snap: Snapshot, action: dict, read: MasterRead) -> tuple[dict, MasterRead]:
        timeout = self.budget.call_timeout(action["timeout"])
        if timeout is None:
            log(f"run {snap.run['master_id']}: reconcile skipped, {self.budget.remaining():.0f}s left in the pass")
            return {"at": self.clock.wall(), "skipped": True}, read
        raw = self.reconciler.reconcile(action["repo"], action["topic"], timeout)
        cli.crash_point("master-reconciled")  # the result below is not saved yet: the next pass reconciles again
        result = {"at": self.clock.wall(), "code": raw.get("code"), "timeout": bool(raw.get("timeout")), "error": str(raw.get("error") or "")}
        if result["code"] == 0 and not result["timeout"]:
            read = self.reread(snap, read)
            info = next((item for item in read.steps if item["label"] == action["step"]), None)
            result["merged"] = bool(info and info["rank"] >= master.MERGED)
            result["status"] = str(info["status"]) if info else ""
        return result, read

    def reread(self, snap: Snapshot, fallback: MasterRead) -> MasterRead:
        try:
            return self.reader.read(snap.run)
        except MasterUnreadable as exc:
            log(f"run {snap.run['master_id']}: the master could not be re-read after the reconcile: {exc}")
            return fallback

    def do_sync(self, run: dict, action: dict) -> dict:
        timeout = self.budget.call_timeout(action["timeout"])
        if timeout is None:
            log(f"run {run['master_id']}: sync skipped, {self.budget.remaining():.0f}s left in the pass")
            return {"at": self.clock.wall(), "skipped": True}
        raw = self.syncer.sync(self.sync_message(run), timeout)
        return {"at": self.clock.wall(), "code": raw.get("code"), "timeout": bool(raw.get("timeout")), "error": str(raw.get("error") or "")}

    @staticmethod
    def sync_message(run: dict) -> str:
        label = (run.get("sync") or {}).get("step") or run.get("step")
        if stage_chain.SAFE_ARG.match(run["repo"]) and label and stage_chain.SAFE_ARG.match(str(label)):
            return f"plans({run['repo']}): master step {label} merged"
        return "plans(stronghold): master sync"

    # ---- the view
    def build_view(self, snap: Snapshot, read: MasterRead, rec: dict | None, syn: dict | None) -> dict:
        view = {"off": snap.off, "mode": snap.mode, "steps": read.steps, "chains": snap.chains, "bad_chains": snap.bad,
                "plan_exists": read.plan_exists, "repo_buckets": read.repo_buckets, "master_dir": read.master_dir,
                "alerts_proven": snap.proven, "refusals": {}, "new_chain_id": None, "reconcile_result": rec, "sync_result": syn}
        if snap.mode == "live" and snap.off is False and snap.proven and not snap.bad and not snap.run["practice"] \
                and self.budget.can_create():
            view["refusals"], view["new_chain_id"] = self.refusals_for(snap, view), store.new_chain_id(self.clock.wall())
        return view

    def refusals_for(self, snap: Snapshot, view: dict) -> dict:
        """Run the start checks for the one start the rules would make next (the review, else the first ready step)."""
        run = snap.run
        parsed = master.read_view(view)
        if parsed is None:
            return {}
        if not run.get("reviewed"):
            key, bucket, plan, stage, parent = "review", run["repo"], run["plan"], REVIEW_STAGE, None
        else:
            ready = [item for item in parsed.steps if item.rank < master.MERGED and item.state == "ready" and item.rank == 0]
            if not ready:
                return {}
            target, _why = master.step_target(run, ready[0], parsed)
            if target is None:
                return {}
            stage = "plan-creator" if not ready[0].sub_plan else ("run-plan" if ready[0].sub_reviewed else "plan-reviewer")
            key, bucket, plan = ready[0].label, target.bucket, target.plan
            parent = {"master_id": run["master_id"], "master_repo": run["repo"], "master": run["plan"], "step": key}
        refusal = self.starter.check(bucket, plan, stage, parent, snap.chains)
        return {key: refusal} if refusal else {}

    # ---- saving
    def commit(self, snap: Snapshot, outcome: Outcome) -> None:
        run, new_run = snap.run, outcome.run
        events = self.events_of(run, outcome)
        creates = [a for a in outcome.actions if a["type"] == "create-chain"]
        notices = [a for a in outcome.actions if a["type"] == "notice"]
        changed = master.dumps(new_run) != master.dumps(run)
        if not (changed or notices or events):
            return
        try:
            with store.locked(LOCK_WAIT):
                if self.changed_since(snap, creates):
                    store.append_events_quietly([{"ts": self.clock.wall(), "event": "master-decision-dropped", "master": run["master_id"]}])
                    return
                for action in creates:
                    self.save_new_chain(action)
                    cli.crash_point("master-chain-saved")  # chain on disk, run not yet: the next pass adopts it by parent
                if changed:
                    master.save_run(new_run)
                store.append_events_quietly(events)
                self.enqueue_notices(new_run, notices)
        except store.LockBusy as exc:
            log(f"run {run['master_id']}: not saved: {exc} (nothing changed; decided again next pass)")

    def changed_since(self, snap: Snapshot, creates: list[dict]) -> bool:
        """True when the run, its chains, the kill switch or the mode changed while the pass worked outside the lock."""
        master_id = snap.run["master_id"]
        try:
            now_run = master.load_run(master_id)
            chains, _bad = store.load_chains()
        except store.StoreError:
            return True
        if master.dumps(now_run) != master.dumps(snap.run) or store.read_off() is not False:
            return True
        if chain_signature(chains, master_id) != chain_signature(snap.chains, master_id):
            return True
        return bool(creates) and (store.read_mode() != "live" or active_names(chains) != active_names(snap.chains))

    def save_new_chain(self, action: dict) -> None:
        stamp = self.clock.wall()
        chain = stage_chain.new_chain(action["chain_id"], action["repo"], action["plan"], action["from_stage"], False, stamp,
                                      parent=action["parent"], review_only=bool(action["review_only"]))
        store.save_chain(chain)

    def enqueue_notices(self, run: dict, notices: list[dict]) -> None:
        stamp = self.clock.wall()
        for action in notices:
            try:
                alerts.enqueue_master(action, run, stamp)
            except (OSError, store.LockBusy, store.StoreError) as exc:
                log(f"run {run['master_id']}: notice {action.get('key')} not queued ({type(exc).__name__}); the outbox rebuilds it")
                continue
            if action.get("kind") == "info" and run.get("info_owed") and not str(action.get("key") or "").startswith("deploy-failed"):
                run["info_owed"] = False
                master.save_run(run)

    def events_of(self, old: dict, outcome: Outcome) -> list[dict]:
        run, stamp, master_id = outcome.run, self.clock.wall(), old["master_id"]
        events: list[dict] = []
        for action in outcome.actions:
            if action["type"] == "event":
                fields = {k: v for k, v in action.items() if k not in ("type", "name")}
                events.append({"ts": stamp, "event": action["name"], **fields})
            elif action["type"] == "create-chain":
                name = "master-step-started" if action["kind"] == "step" else "master-start"
                events.append({"ts": stamp, "event": name, "master": master_id, "step": action["step"], "chain": action["chain_id"]})
        if outcome.reconciled and outcome.reconciled.get("merged"):
            events.append({"ts": stamp, "event": "master-step-merged", "master": master_id, "step": run.get("step") or old.get("step")})
        if run["state"] == "needs-user" and old["state"] != "needs-user":
            events.append({"ts": stamp, "event": "master-needs-user", "master": master_id, "reason": run["reason"]})
        if run["state"] == "finished" and old["state"] != "finished":
            events.append({"ts": stamp, "event": "master-finished", "master": master_id})
        return events


def main() -> int:
    watch = deploy.DeployWatch(deploy.RealRunReader(), deploy.RealMarker())
    return MastersPass(RealMasterReader(), RealReconciler(), RealSyncer(), RealChainStarter(), deploy_watch=watch).run_pass()


if __name__ == "__main__":
    sys.exit(main())
