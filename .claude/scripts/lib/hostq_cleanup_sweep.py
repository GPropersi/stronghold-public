#!/usr/bin/env python3
"""File sweeps for the hostq cleanup steps 10-tmp-caches and 30-tmp-claude-old.

    hostq_cleanup_sweep.py caches ROOT [--dry-run] [--max-age SECONDS]      (default 3600)
    hostq_cleanup_sweep.py claude-old ROOT [--dry-run] [--max-age SECONDS]  (default 86400)

Exit 0 ok, 3 refused (the root guard said no; nothing is deleted), 1 at least one unlink failed (logged, the
sweep continues). The last stdout line is `summary deleted=<n> freed_kib=<n>` (files only; in a dry run the
numbers are what a real run would delete). Log lines go to $HOSTQ_CLEANUP_LOG (stderr when unset).

Safety model:
  * Root guard: ROOT must be set, absolute, free of `..`, not a symlink, and resolve to /tmp or below it (test
    mode, HOSTQ_NO_UNIT=1 only: or below $HOSTQ_CLEANUP_ALLOWED_PREFIX). `claude-old` also refuses /tmp itself.
  * Only regular files are ever unlinked, found with lstat (a candidate is never opened or read, so its atime is
    not bumped). Symlinks are never followed or deleted. `claude-old` never removes directories.
  * Open files: one pass over <proc>/[0-9]*/fd/* and <proc>/[0-9]*/maps collects the files (by path and by
    device+inode) that some process holds open or mapped; those are never deleted. Other users' processes are
    invisible (accepted: everything under the roots belongs to this user). The scan is a snapshot: a file opened
    after it is protected only by the age gates (mtime/atime past --max-age, ancestor-dir recency), not by the
    open check. <proc> is $HOSTQ_CLEANUP_PROC in test mode, else /proc.
  * Directory ages come from one snapshot taken in the single pre-delete walk and are never re-read (deleting a
    file bumps its parent's mtime), so a dry run lists exactly what the real run deletes.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field

DEFAULT_CACHES_AGE = 3600
DEFAULT_CLAUDE_AGE = 86400
DU_TIMEOUT = 30

RC_OK, RC_ERR, RC_REFUSED = 0, 1, 3


def test_mode() -> bool:
    return os.environ.get("HOSTQ_NO_UNIT") == "1"


class Log:
    def __init__(self, sub: str) -> None:
        self.sub = sub
        self.path = os.environ.get("HOSTQ_CLEANUP_LOG", "")

    def __call__(self, msg: str) -> None:
        now = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        line = f"{stamp} epoch={int(now)} sweep={self.sub} {msg}\n"
        if self.path:
            try:
                with open(self.path, "a", encoding="utf-8", errors="replace") as fh:
                    fh.write(line)
                return
            except OSError:
                pass
        sys.stderr.write(line)
        sys.stderr.flush()


def check_root(root: str, sub: str) -> str | None:
    """Return a refusal reason, or None when ROOT is safe to sweep."""
    if not root:
        return "unset"
    if not os.path.isabs(root):
        return "relative"
    if ".." in root.split("/"):
        return "dotdot"
    if os.path.islink(root.rstrip("/") or "/"):
        return "symlink"
    real = os.path.realpath(root)
    allowed = real == "/tmp" or real.startswith("/tmp/")
    prefix = os.environ.get("HOSTQ_CLEANUP_ALLOWED_PREFIX", "") if test_mode() else ""
    if prefix and not allowed:
        base = os.path.realpath(prefix).rstrip("/")
        allowed = bool(base) and real.startswith(base + "/")
    if not allowed:
        return "outside-allowed-roots"
    if sub == "claude-old" and real == "/tmp":
        return "tmp-itself"
    return None


def open_set(log: Log) -> tuple[set[str], set[tuple[int, int]]] | None:
    """Files held open (fd) or mapped by any readable process: realpaths and (dev, ino) pairs.

    None when <proc> cannot be listed or holds no pid: the caller must refuse (fail closed)."""
    started = time.monotonic()
    proc = os.environ.get("HOSTQ_CLEANUP_PROC", "") if test_mode() else ""
    proc = proc or "/proc"
    paths: set[str] = set()
    inodes: set[tuple[int, int]] = set()
    pids = 0

    def add(path: str) -> None:
        if path.endswith(" (deleted)"):
            return
        try:
            st = os.stat(path)
        except OSError:
            return
        if stat.S_ISREG(st.st_mode):
            inodes.add((st.st_dev, st.st_ino))
            paths.add(os.path.realpath(path))

    try:
        names = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError as exc:
        log(f"error path={proc!r} err={exc.strerror or exc}")
        return None
    if not names:
        return None
    seen_maps: set[str] = set()
    for name in names:
        pids += 1
        fd_dir = os.path.join(proc, name, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            fds = []
        for fd in fds:
            link = os.path.join(fd_dir, fd)
            try:
                st = os.stat(link)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                inodes.add((st.st_dev, st.st_ino))
                try:
                    target = os.readlink(link)
                except OSError:
                    continue
                if target.startswith("/") and not target.endswith(" (deleted)"):
                    paths.add(os.path.realpath(target))
        try:
            with open(os.path.join(proc, name, "maps"), encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.rstrip("\n").split(None, 5)
                    if len(parts) == 6 and parts[5].startswith("/") and parts[5] not in seen_maps:
                        seen_maps.add(parts[5])
                        add(parts[5])
        except OSError:
            continue
    log(f"open-scan pids={pids} paths={len(paths)} duration={time.monotonic() - started:.2f}")
    return paths, inodes


@dataclass
class DirNode:
    path: str
    mtime: float
    parent: DirNode | None
    top: bool = False
    files: list[tuple[str, os.stat_result]] = field(default_factory=list)
    subdirs: list[DirNode] = field(default_factory=list)
    kept: int = 0  # children that stay no matter what (symlinks, special files, kept files)


def snapshot(path: str, parent: DirNode | None, log: Log, top: bool = False) -> DirNode | None:
    """One pre-delete walk: lstat every entry, never follow a symlink, record each directory's mtime."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    node = DirNode(path, st.st_mtime, parent, top)
    try:
        with os.scandir(path) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        log(f"error path={path!r} err={exc.strerror or exc}")
        node.kept += 1
        return node
    for entry in entries:
        try:
            est = entry.stat(follow_symlinks=False)
        except OSError:
            node.kept += 1
            continue
        if stat.S_ISLNK(est.st_mode):
            log(f"skip symlink path={entry.path!r}")
            node.kept += 1
        elif stat.S_ISDIR(est.st_mode):
            child = snapshot(entry.path, node, log)
            if child is not None:
                node.subdirs.append(child)
        elif stat.S_ISREG(est.st_mode):
            node.files.append((entry.path, est))
        else:
            node.kept += 1
    return node


def walk(node: DirNode):
    yield node
    for sub in node.subdirs:
        yield from walk(sub)


class Sweeper:
    def __init__(self, sub: str, root: str, dry_run: bool, max_age: int, log: Log) -> None:
        self.sub, self.dry_run, self.max_age, self.log = sub, dry_run, max_age, log
        self.root = root
        self.real_root = os.path.realpath(root)
        self.now = time.time()
        self.deleted = 0
        self.freed_bytes = 0
        self.errors = 0
        self.open_paths: set[str] = set()
        self.open_inodes: set[tuple[int, int]] = set()

    def is_open(self, path: str, st: os.stat_result) -> bool:
        return (st.st_dev, st.st_ino) in self.open_inodes or os.path.realpath(path) in self.open_paths

    def under_root(self, path: str) -> bool:
        return os.path.realpath(path).startswith(self.real_root.rstrip("/") + "/")

    def unlink(self, path: str, st: os.stat_result) -> bool:
        """Delete (or announce) one regular file; True when it is gone (or would be)."""
        if not self.under_root(path):
            self.log(f"skip outside-root path={path!r}")
            return False
        if self.dry_run:
            self.log(f"would-delete path={path!r}")
        else:
            try:
                now_st = os.lstat(path)
                if not stat.S_ISREG(now_st.st_mode) or (now_st.st_ino, now_st.st_mtime_ns) != (st.st_ino, st.st_mtime_ns):
                    self.log(f"skip changed path={path!r}")
                    return False
                os.unlink(path)
            except FileNotFoundError:
                return False
            except OSError as exc:
                self.errors += 1
                self.log(f"error path={path!r} err={exc.strerror or exc}")
                return False
            self.log(f"delete path={path!r}")
        self.deleted += 1
        self.freed_bytes += st.st_size
        return True

    def rmdir(self, node: DirNode) -> bool:
        if self.dry_run:
            self.log(f"would-rmdir path={node.path!r}")
            return True
        try:
            os.rmdir(node.path)
        except OSError as exc:
            self.errors += 1
            self.log(f"error path={node.path!r} err={exc.strerror or exc}")
            return False
        self.log(f"rmdir path={node.path!r}")
        return True

    def old(self, ts: float) -> bool:
        return self.now - ts > self.max_age

    def sweep_caches(self) -> None:
        patterns = re.compile(r"node-compile-cache|go-build[0-9]+")
        try:
            names = sorted(os.listdir(self.root))
        except OSError as exc:
            self.log(f"error path={self.root!r} err={exc.strerror or exc}")
            self.errors += 1
            return
        for name in names:
            if not (patterns.fullmatch(name) or fnmatch.fnmatchcase(name, "playwright-transform-cache-*")):
                continue
            path = os.path.join(self.root, name)
            if os.path.islink(path) or not os.path.isdir(path):
                self.log(f"skip not-a-cache-dir path={path!r}")
                continue
            top = snapshot(path, None, self.log, top=True)
            if top is not None:
                self.sweep_cache_tree(top)

    def sweep_cache_tree(self, top: DirNode) -> None:
        removed: set[str] = set()
        for node in walk(top):
            for path, st in node.files:
                if self.old(st.st_mtime) and not self.is_open(path, st):
                    if self.unlink(path, st):
                        continue
                node.kept += 1
        # deepest first: a dir goes when everything inside it went and its snapshot mtime is old
        for node in reversed(list(walk(top))):
            if node.kept or any(sub.path not in removed for sub in node.subdirs):
                continue
            if self.old(node.mtime):
                if self.rmdir(node):
                    removed.add(node.path)

    def sweep_claude(self) -> None:
        top = snapshot(self.root, None, self.log, top=True)
        if top is not None:
            for node in walk(top):
                recent_ancestor = False
                cur = node
                while cur.parent is not None:  # ancestors strictly below ROOT, the dir itself included
                    if not self.old(cur.mtime):
                        recent_ancestor = True
                        break
                    cur = cur.parent
                if recent_ancestor:
                    continue
                for path, st in node.files:
                    if self.old(st.st_mtime) and self.old(st.st_atime) and not self.is_open(path, st):
                        self.unlink(path, st)
        self.report_scratchpads()

    def report_scratchpads(self) -> None:
        parent = os.path.dirname(self.real_root.rstrip("/"))
        try:
            names = sorted(n for n in os.listdir(parent) if fnmatch.fnmatchcase(n, "claude-*"))
        except OSError:
            return
        for name in names:
            path = os.path.join(parent, name)
            if os.path.islink(path) or not os.path.isdir(path):
                continue
            size = "unknown"
            try:
                out = subprocess.run(["du", "-sk", path], capture_output=True, text=True, timeout=DU_TIMEOUT)
                first = out.stdout.split()
                if first and first[0].isdigit():
                    size = first[0]
            except (subprocess.TimeoutExpired, OSError):
                pass
            self.log(f"report path={path!r} size_kib={size}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sub", choices=("caches", "claude-old"))
    ap.add_argument("root")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-age", type=int, default=None)
    args = ap.parse_args(argv)
    log = Log(args.sub)
    reason = check_root(args.root, args.sub)
    if reason:
        log(f"refused root={args.root!r} reason={reason}")
        return RC_REFUSED
    max_age = args.max_age if args.max_age is not None else (
        DEFAULT_CACHES_AGE if args.sub == "caches" else DEFAULT_CLAUDE_AGE)
    if not os.path.isdir(args.root):
        log(f"root-missing root={args.root!r}")
        print("summary deleted=0 freed_kib=0")
        return RC_OK
    sweeper = Sweeper(args.sub, args.root, args.dry_run, max_age, log)
    scanned = open_set(log)
    if scanned is None:
        log(f"refused root={args.root!r} reason=proc-unreadable")
        return RC_REFUSED
    sweeper.open_paths, sweeper.open_inodes = scanned
    if args.sub == "caches":
        sweeper.sweep_caches()
    else:
        sweeper.sweep_claude()
    freed = -(-sweeper.freed_bytes // 1024)
    log(f"done deleted={sweeper.deleted} freed_kib={freed} errors={sweeper.errors} dry_run={int(args.dry_run)}")
    print(f"summary deleted={sweeper.deleted} freed_kib={freed}")
    return RC_ERR if sweeper.errors else RC_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
