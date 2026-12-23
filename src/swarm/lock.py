"""Who drives a run. The process that runs a run's agents holds an exclusive lock on `driver.lock` in
its data directory for as long as it does. The operating system drops the lock when the process
ends, however it ends, so a crashed run is never mistaken for a live one. Taking the lock also makes
the run's folder and its database, token and logs readable by their owner only (private.py)."""

import fcntl
import os
import time
from pathlib import Path
from typing import IO

from . import live, private
from .errors import SwarmError

RETRY_SECONDS = 1.0


def _who(f: IO[str]) -> str:
    f.seek(0)
    pid, _, code = f.read().strip().partition(" ")
    return f"pid {pid or '?'}, code {code or '?'}"


def hold(data_dir: Path) -> IO[str]:
    """Take the lock, or say who has it. Keep the returned file open; closing it releases the lock.
    Retries for about a second, so a probe that overlaps the start does not make it fail."""
    private.folder(data_dir)
    files = ("swarm.db", "swarm.db-wal", "swarm.db-shm", "operator.token", "serve.log", "logs")
    private.tighten(*(data_dir / name for name in files))
    f = (data_dir / "driver.lock").open("a+")
    deadline = time.monotonic() + RETRY_SECONDS
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                who = _who(f)
                f.close()
                raise SwarmError(f"another process ({who}) is driving this run") from None
            time.sleep(0.05)
    f.truncate(0)
    f.write(f"{os.getpid()} {live.code_version()}")
    f.flush()
    return f


def holder(data_dir: Path) -> str:
    """Who drives the run now ("pid N, code V"), or "" when nobody does. Reads only: a shared lock
    attempt writes nothing and never blocks a driver that is starting."""
    path = data_dir / "driver.lock"
    if not path.exists():
        return ""
    with path.open("r") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return _who(f)
    return ""
