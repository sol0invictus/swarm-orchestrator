"""Who drives a run. The process that runs a run's agents holds an exclusive lock on `driver.lock` in
its data directory for as long as it does. The operating system drops the lock when the process
ends, however it ends, so a crashed run is never mistaken for a live one."""

import fcntl
import os
from pathlib import Path
from typing import IO

from .mergeq import SwarmError


def hold(data_dir: Path) -> IO[str]:
    """Take the lock, or say who has it. Keep the returned file open; closing it releases the lock."""
    f = (data_dir / "driver.lock").open("a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        pid = f.read().strip()
        f.close()
        raise SwarmError(f"another process (pid {pid or '?'}) is driving this run") from None
    f.truncate(0)
    f.write(str(os.getpid()))
    f.flush()
    return f


def held(data_dir: Path) -> bool:
    """Whether some process drives the run now."""
    if not (data_dir / "driver.lock").exists():
        return False
    try:
        hold(data_dir).close()
    except SwarmError:
        return True
    return False
