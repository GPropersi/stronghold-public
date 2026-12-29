#!/usr/bin/env python3
"""host_guard.py — the memory-livelock guard set for a Claude host, in one manifest, so it moves with the stronghold.

  install-cron [--dry-run]   add any missing guard cron line to the user crontab (never edits or removes others)
  check [--json]             each guard's state: ok, missing, drift (installed file differs from the repo copy),
                             off (installed but not live) or unknown (unreadable). Root items print a copyable
                             install command; nothing here runs sudo. Exit 1 when any guard is not ok.

`make host-guard` runs both. bootstrap's doctor runs `check`. queue_report.py reads `checks()` for its health block.

Why: the guards (earlyoom, MGLRU, sshd protection, the hostq governor/leak/reaper crons) were installed by hand on
example-host on 2026-12-24/25. A new server got none of them and nothing said so
(plans/stronghold/open/example-host-memory-livelock).
"""
from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

STRONGHOLD = Path(__file__).resolve().parents[3]
SCRIPTS = STRONGHOLD / ".claude" / "scripts"
STATE = Path(os.environ.get("HOSTQ_DIR") or Path.home() / ".local/state/hostq")
CRONTAB = os.environ.get("HOST_GUARD_CRONTAB", "crontab")  # test seam
ROOT = Path(os.environ.get("HOST_GUARD_ROOT", "/"))  # test seam: prefix for every installed path
CRON_PATH = "PATH=/usr/local/bin:/usr/bin:/bin"
SYSTEMCTL = os.environ.get("HOST_GUARD_SYSTEMCTL", "systemctl")  # test seam (a fake root has no live systemd to ask)
LOGINCTL = os.environ.get("HOST_GUARD_LOGINCTL", "loginctl")  # test seam, like SYSTEMCTL
DEADMAN_TIMER = "stage-chain-deadman.timer"


@dataclass(frozen=True)
class CronJob:
    marker: str  # a line containing this is the job
    comment: str
    line: str


CRON_JOBS = (
    CronJob("stack-reap.sh", "# stack-reap: hourly; stops worktree docker stacks idle >= 6h (logged to reap.log)",
            f"7 * * * * {SCRIPTS}/stack-reap.sh >> {STATE}/reap-cron.log 2>&1"),
    CronJob("queue-leak-watch.sh scan", "# queue-leak-watch: every minute; heavy work that skipped hostq -> leaks.jsonl",
            f"* * * * * {SCRIPTS}/queue-leak-watch.sh scan >> {STATE}/leak-watch-cron.log 2>&1"),
    CronJob("hostq.sh govern", "# hostq governor: preempts and requeues the newest hostq job on a sustained stall",
            f"* * * * * {SCRIPTS}/hostq.sh govern --for 55 >> {STATE}/govern-cron.log 2>&1"),
    CronJob("build-cache-prune.sh", "# build-cache-prune: daily; drops Docker build cache unused for 72h and hostq-tmp cache files older than 7 days (logged to cache-prune.log)",
            f"23 4 * * * {SCRIPTS}/build-cache-prune.sh >> {STATE}/cache-prune-cron.log 2>&1"),
    # The stage-chain watcher. The line never changes: observe/live lives in ~/.config/stage-chain/mode. `timeout` is the
    # outer limit (the tick ends itself after 90 s); cron, not a systemd user unit, so sessions it starts get the docker group.
    CronJob("stage-chain.sh tick", "# stage-chain watcher: every minute; starts or reminds the next workflow stage (mode file: observe|live; logs to stage-chain-tick-cron.log)",
            f"* * * * * timeout --kill-after=5 120 {SCRIPTS}/stage-chain.sh tick >> {STATE}/stage-chain-tick-cron.log 2>&1"),
    # The masters pass (whole master plans): its own line, so a slow GitHub call never delays the watcher. 300 s outer
    # limit around a 240 s budget; the pass rotates its own log at 2 MB like the tick.
    CronJob("stage-chain.sh masters", "# stage-chain masters pass: every minute; creates the next master step's chain and ticks the master after a merge (logs to stage-chain-masters-cron.log)",
            f"* * * * * timeout --kill-after=5 300 {SCRIPTS}/stage-chain.sh masters >> {STATE}/stage-chain-masters-cron.log 2>&1"),
)


@dataclass(frozen=True)
class FileGuard:
    name: str
    src: str  # repo-relative
    dst: str  # absolute; ~ is the user's home
    root: bool
    then: str  # applies the file once installed
    needs: str = ""  # a binary that must exist for the guard to apply (else it is skipped)


FILE_GUARDS = (
    FileGuard("oomd never pressure-kills a tmux window", "misc/systemd/user@.service.d/99-oomd-no-pressure-kill.conf",
              "/etc/systemd/system/user@.service.d/99-oomd-no-pressure-kill.conf", True, "sudo systemctl daemon-reload"),
    FileGuard("app.slice memory cap", "misc/systemd/user/app.slice.d/50-memory-cap.conf",
              "~/.config/systemd/user/app.slice.d/50-memory-cap.conf", False, "systemctl --user daemon-reload"),
    FileGuard("claude.slice (session MemoryLow)", "misc/systemd/user/claude.slice",
              "~/.config/systemd/user/claude.slice", False, "systemctl --user daemon-reload"),
    FileGuard("vm.slice (VM memory cap)", "misc/systemd/user/vm.slice",
              "~/.config/systemd/user/vm.slice", False, "systemctl --user daemon-reload"),
    FileGuard("llama.slice (local LLM memory cap)", "misc/systemd/user/llama.slice",
              "~/.config/systemd/user/llama.slice", False, "systemctl --user daemon-reload"),
    FileGuard("claude launcher into claude.slice", "misc/shell/claude-tmux.zsh",
              "~/.oh-my-zsh/custom/claude-tmux.zsh", False, "echo 'relaunch claude panes to move them'", "zsh"),
    # The watcher's own watchdog: a user timer (no docker needed), independent of cron. Both files, then enable the timer.
    FileGuard("stage-chain deadman service", "misc/systemd/user/stage-chain-deadman.service",
              "~/.config/systemd/user/stage-chain-deadman.service", False, "systemctl --user daemon-reload"),
    FileGuard("stage-chain deadman timer", "misc/systemd/user/stage-chain-deadman.timer",
              "~/.config/systemd/user/stage-chain-deadman.timer", False,
              "systemctl --user daemon-reload && systemctl --user enable --now stage-chain-deadman.timer"),
    FileGuard("earlyoom config", "misc/earlyoom/earlyoom.default", "/etc/default/earlyoom", True,
              "sudo systemctl restart earlyoom", "earlyoom"),
    FileGuard("MGLRU working-set protection", "misc/tmpfiles.d/mglru.conf", "/etc/tmpfiles.d/mglru.conf", True,
              "sudo systemd-tmpfiles --create /etc/tmpfiles.d/mglru.conf"),
    FileGuard("sshd MemoryMin", "misc/systemd/ssh.service.d/50-protect.conf",
              "/etc/systemd/system/ssh.service.d/50-protect.conf", True,
              "sudo systemctl daemon-reload && sudo systemctl restart ssh", "sshd"),
    FileGuard("tailscaled MemoryMin", "misc/systemd/tailscaled.service.d/50-protect.conf",
              "/etc/systemd/system/tailscaled.service.d/50-protect.conf", True,
              "sudo systemctl daemon-reload && sudo systemctl restart tailscaled", "tailscaled"),
    FileGuard("sshd never penalises LAN/tailnet logins", "misc/ssh/sshd_config.d/50-lan-exempt.conf",
              "/etc/ssh/sshd_config.d/50-lan-exempt.conf", True, "sudo sshd -t && sudo systemctl reload ssh", "sshd"),
)


def installed_path(dst: str) -> Path:
    path = Path(dst.replace("~", str(Path.home()), 1))
    return ROOT / path.relative_to("/") if str(ROOT) != "/" else path


def read_crontab() -> str | None:
    """The user's crontab text; "" only when the user has none; None when it could not be read (never write then)."""
    try:
        out = subprocess.run([CRONTAB, "-l"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode == 0:
        return out.stdout
    if out.returncode == 1 and "no crontab" in out.stderr.lower():
        return ""
    return None


def missing_cron(text: str) -> list[CronJob]:
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    return [job for job in CRON_JOBS if not any(job.marker in ln for ln in lines)]


def install_cron(dry_run: bool) -> int:
    text = read_crontab()
    if text is None:
        print("host-guard: could not read the current crontab; leaving it untouched (run `crontab -l` to see why)",
              file=sys.stderr)
        return 1
    todo = missing_cron(text)
    if not todo:
        print("host-guard: crontab has every guard job")
        return 0
    add = [] if CRON_PATH in text else [CRON_PATH]
    for job in todo:
        add += [job.comment, job.line]
    new = text.rstrip("\n") + ("\n" if text.strip() else "") + "\n".join(add) + "\n"
    for job in todo:
        print(f"host-guard: {'would add' if dry_run else 'adding'} cron: {job.line}")
    if dry_run:
        return 0
    STATE.mkdir(parents=True, exist_ok=True)
    out = subprocess.run([CRONTAB, "-"], input=new, capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        print(f"host-guard: crontab install failed rc={out.returncode}: {out.stderr.strip()}", file=sys.stderr)
    return out.returncode


def systemctl(*args: str) -> str:
    try:
        return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def checks() -> list[dict]:
    """One dict per guard: name, state (ok|missing|drift|off|unknown|skipped), fix (a copyable command or '')."""
    rows: list[dict] = []
    current = read_crontab()
    absent = missing_cron(current or "")
    for job in CRON_JOBS:
        if current is None:
            rows.append({"name": f"cron: {job.marker}", "state": "unknown", "fix": "crontab -l"})
            continue
        rows.append({"name": f"cron: {job.marker}", "state": "missing" if job in absent else "ok",
                     "fix": "make -C ~/code host-guard" if job in absent else ""})
    for g in FILE_GUARDS:
        src, dst = STRONGHOLD / g.src, installed_path(g.dst)
        install = (f"{'sudo ' if g.root else ''}install -D -m 644 {src} {g.dst.replace('~', '$HOME', 1)}"
                   f" && {g.then}")
        if g.needs and not shutil.which(g.needs) and not dst.exists():
            state = "skipped"  # e.g. no tailscale on this host
        elif not dst.exists():
            state = "missing"
        else:
            try:
                state = "ok" if dst.read_bytes() == src.read_bytes() else "drift"
            except OSError:
                state = "unknown"
        rows.append({"name": g.name, "state": state, "fix": install if state in ("missing", "drift") else ""})
    if shutil.which("earlyoom") or str(ROOT) != "/":
        active = systemctl("is-active", "earlyoom") if str(ROOT) == "/" else "active"
        rows.append({"name": "earlyoom running", "state": "ok" if active == "active" else "off",
                     "fix": "" if active == "active" else "sudo systemctl enable --now earlyoom"})
    else:
        rows.append({"name": "earlyoom running", "state": "missing",
                     "fix": "sudo apt install earlyoom=1.9.0-1 && sudo systemctl enable --now earlyoom"})
    ttl = installed_path("/sys/kernel/mm/lru_gen/min_ttl_ms")
    try:
        live = ttl.read_text().strip()
    except OSError:
        live = ""
    rows.append({"name": "MGLRU min_ttl_ms live", "state": "ok" if live == "1000" else ("off" if live else "unknown"),
                 "fix": "" if live == "1000" else "sudo systemd-tmpfiles --create /etc/tmpfiles.d/mglru.conf"})
    rows.append(docker_work_slice())
    rows.append(deadman_timer_active())
    rows.append(deadman_linger())
    return rows


def deadman_timer_active() -> dict:
    """The watcher's watchdog must be running, not only installed: the unit files are rows above; this is the enable."""
    row = {"name": "stage-chain deadman timer active", "state": "ok", "fix": ""}
    if (str(ROOT) != "/" and "HOST_GUARD_SYSTEMCTL" not in os.environ) or not shutil.which(SYSTEMCTL):
        return {**row, "state": "skipped"}
    try:
        active = subprocess.run([SYSTEMCTL, "--user", "is-active", DEADMAN_TIMER], capture_output=True, text=True,
                                timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return {**row, "state": "unknown"}
    if active == "active":
        return row
    return {**row, "state": "off", "fix": f"systemctl --user daemon-reload && systemctl --user enable --now {DEADMAN_TIMER}"}


def deadman_linger() -> dict:
    """A user timer only fires while the user manager runs: without linger the watchdog is gone after the last logout."""
    row = {"name": "stage-chain deadman survives logout (linger)", "state": "ok", "fix": ""}
    if (str(ROOT) != "/" and "HOST_GUARD_LOGINCTL" not in os.environ) or not shutil.which(LOGINCTL):
        return {**row, "state": "skipped"}
    try:
        shown = subprocess.run([LOGINCTL, "show-user", getpass.getuser(), "-p", "Linger", "--value"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return {**row, "state": "unknown"}
    if shown == "yes":
        return row
    return {**row, "state": "off", "fix": f"sudo loginctl enable-linger {getpass.getuser()}"}


def docker_work_slice() -> dict:
    """Every container shares one budget: the slice unit exists and the daemon parents containers in it."""
    row = {"name": "docker-work.slice (container memory budget)", "state": "ok", "fix": ""}
    if str(ROOT) == "/" and not shutil.which("docker"):
        return {**row, "state": "skipped"}
    try:
        parent = json.loads(installed_path("/etc/docker/daemon.json").read_text()).get("cgroup-parent", "")
    except FileNotFoundError:
        parent = ""
    except (OSError, ValueError, AttributeError):
        return {**row, "state": "unknown", "fix": "check /etc/docker/daemon.json is a readable JSON object"}
    if not installed_path("/etc/systemd/system/docker-work.slice").exists() or parent != "docker-work.slice":
        return {**row, "state": "missing", "fix": "sudo bash ~/code/misc/docker-work-slice.sh --apply"}
    return row


def check(as_json: bool) -> int:
    rows = checks()
    if as_json:
        print(json.dumps(rows))
    else:
        for r in rows:
            print(f"{r['state']:<8} {r['name']}")
            if r["fix"]:
                print(f"         fix: {r['fix']}")
    return 0 if all(r["state"] in ("ok", "skipped") for r in rows) else 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["install-cron"]:
        return install_cron("--dry-run" in argv)
    if argv[:1] == ["check"]:
        return check("--json" in argv)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
