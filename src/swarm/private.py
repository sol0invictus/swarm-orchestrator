"""Files only their owner may read: tokens, the logs of servers, a run's folder and the hub's home.

A folder is made 0700 and a file 0600, also when it exists already and is more open, so every start
tightens what an older version left readable."""

import os
from pathlib import Path
from typing import IO


def write(path: Path, text: str) -> None:
    """Replace `path` with `text`, readable by its owner only. A reader sees the old file or the new
    one, never a part, and the text is never in a file that others can read."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def folder(path: Path) -> Path:
    """`path`, made if missing, that only its owner may enter."""
    path.mkdir(parents=True, exist_ok=True)
    tighten(path)
    return path


def log(path: Path) -> IO[bytes]:
    """`path` opened for appending, readable by its owner only."""
    tighten(path)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab")


def tighten(*paths: Path) -> None:
    """Take every permission of group and others off the paths that exist."""
    for path in paths:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        if mode & 0o077:
            path.chmod(mode & 0o700)
