#!/usr/bin/env python3
"""Leaf module: the plan-file write lock (flock + atomic replace) shared by plan_mark and plan_backfill.

Imports no plan_* module, so both can import it without a cycle. plan_mark re-exports every name here.
Writes are serialized by an exclusive flock on $PLAN_MARK_LOCK (default /tmp/claude/plan-mark.lock, 10 s bounded wait).
"""

from __future__ import annotations

import fcntl
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

LOCK_ENV = "PLAN_MARK_LOCK"
DEFAULT_LOCK = "/tmp/claude/plan-mark.lock"
LOCK_TIMEOUT_S = 10.0
LOCK_POLL_S = 0.1


class LockError(Exception):
    """Base of LockTimeout and WriteError (exit 6)."""


class LockTimeout(LockError):
    pass


class WriteError(LockError):
    pass


def locked_rewrite(path: Path, fn: Callable[[str], str | None]) -> bool:
    """Re-read `path` under the exclusive plan-mark lock, apply fn, atomically write when fn returns text."""
    lock_path = Path(os.environ.get(LOCK_ENV) or DEFAULT_LOCK)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError as err:
        raise WriteError(f"cannot open lock {lock_path}: {err}") from err
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as err:
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"timed out after {LOCK_TIMEOUT_S:g}s waiting for lock {lock_path}") from err
                time.sleep(LOCK_POLL_S)
        new_text = fn(path.read_text())  # FileNotFoundError propagates unchanged
        if new_text is None:
            return False
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".plan-mark-")
        except OSError as err:
            raise WriteError(f"cannot create temp file in {path.parent}: {err}") from err
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(new_text)
            os.chmod(tmp, path.stat().st_mode & 0o777)
            os.replace(tmp, path)
        except OSError as err:
            raise WriteError(f"cannot write {path}: {err}") from err
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True
    finally:
        os.close(lock_fd)  # closing releases the flock
