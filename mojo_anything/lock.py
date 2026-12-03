"""A per-unit lock, shared by every step that reads or writes a unit's recording."""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from pathlib import Path

LOCK_FILE = ".mojo-anything.lock"


class LockTimeout(Exception):
    pass


@contextlib.contextmanager
def unit_lock(directory: Path, timeout: float = 60.0):
    """Hold an exclusive lock on `directory` (created if missing) while the block runs."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"another mojo-anything step holds {directory / LOCK_FILE}; wait for it to finish") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)  # closing releases the lock
