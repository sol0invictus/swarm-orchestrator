"""Child processes. Each starts a session of its own, so it and everything it starts (`cmd &`, `nohup`)
form one process group, and the group is what is stopped: nothing a turn or a gate command started
outlives it. A group may be recorded in the run's database while it runs, so a driver that starts after
one died can end what the dead one left running (`reap`)."""

import asyncio
import logging
import os
import signal
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path

from .db import DB

log = logging.getLogger(__name__)

GRACE = 5.0  # seconds a group gets to end after SIGTERM before it is sent SIGKILL
DRAIN = 2.0  # seconds to keep reading output after the leader exits, while a child holds the pipe open
POLL = 0.05
TIMED_OUT = 124  # the exit code of a command that ran out of time, as `timeout` reports it
LIMIT = 2**24  # the longest output line read whole


async def spawn(argv: list[str], cwd: str | Path, env: dict | None = None, stdin=subprocess.DEVNULL):
    """Start a command in a new session, its output (stdout and stderr) on one pipe."""
    return await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        limit=LIMIT, start_new_session=True,
    )  # fmt: skip


def _signal(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):  # gone, or (on macOS) only an unreaped zombie is left
        pass


def terminate(proc: asyncio.subprocess.Process) -> None:
    """Ask the process and everything it started to end, without waiting."""
    _signal(proc.pid, signal.SIGTERM)


def alive(pgid: int) -> bool:
    """Some process of the group is still there."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def exited(proc: asyncio.subprocess.Process) -> None:
    """Wait for the leader to exit. Unlike `proc.wait()`, this does not also wait for every process
    holding its output pipe."""
    while proc.returncode is None:
        await asyncio.sleep(POLL)


async def stop(proc: asyncio.subprocess.Process, grace: float = GRACE) -> None:
    """End the process and its whole group, even when the leader has already exited: SIGTERM, then
    SIGKILL for whatever is left after `grace` seconds. Never waits longer than that and a second."""

    async def ended(seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while proc.returncode is None or alive(proc.pid):
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(POLL)
        return True

    try:
        terminate(proc)
        if not await ended(grace):
            _signal(proc.pid, signal.SIGKILL)
            await ended(1.0)
    except BaseException:  # cancelled while waiting: leave nothing running
        _signal(proc.pid, signal.SIGKILL)
        raise


async def lines(proc: asyncio.subprocess.Process, drain: float = DRAIN) -> AsyncIterator[bytes]:
    """The output, line by line, until the leader exits; then what is left of it for at most `drain`
    seconds, so a child that keeps the pipe open cannot hold up the reader. A line over LIMIT is skipped."""
    gone = asyncio.ensure_future(exited(proc))
    read: asyncio.Future | None = None
    deadline = None
    try:
        while True:
            read = read or asyncio.ensure_future(proc.stdout.readline())
            if deadline is None:
                await asyncio.wait({read, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not read.done():
                    deadline = time.monotonic() + drain
                    continue
            elif not (await asyncio.wait({read}, timeout=max(0, deadline - time.monotonic())))[0]:
                return
            done, read = read, None
            try:
                line = done.result()
            except ValueError:
                continue
            if not line:
                return
            yield line
    finally:
        gone.cancel()
        if read:
            read.cancel()


async def sh(
    argv: list[str],
    cwd: str | Path,
    timeout: float | None = None,
    env: dict | None = None,
    db: DB | None = None,
    owner: str = "",
) -> tuple[int, str]:
    """Run a command to its end: (exit code, output). On a timeout the code is TIMED_OUT and the output
    so far ends with a line saying so. The group is stopped however this ends, cancellation included.
    With `db`, the group is recorded there while it runs, under `owner`."""
    proc = await spawn(argv, cwd, env)
    out = bytearray()

    async def collect() -> None:
        async for line in lines(proc):
            out.extend(line)
        await exited(proc)

    try:
        if db is not None:
            await record(db, proc, owner)
        await asyncio.wait_for(collect(), timeout)
    except TimeoutError:
        so_far = out.decode(errors="replace").rstrip("\n")
        return TIMED_OUT, "\n".join(filter(None, [so_far, f"timed out after {timeout:.0f}s"]))
    finally:
        await stop(proc)
        if db is not None:
            forget(db, proc)
    return proc.returncode, out.decode(errors="replace")


# ---- what a driver that died left running ------------------------------------------------


def _started(pid: int) -> str:
    """When the process started, as `ps` says it, or "" if there is no such process."""
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return r.stdout.strip()


async def record(db: DB, proc: asyncio.subprocess.Process, owner: str) -> None:
    """Keep the group in the run's database until `forget`, so `reap` can find it after a crash."""
    started = await asyncio.to_thread(_started, proc.pid)
    db.x("INSERT OR REPLACE INTO procs(pgid, started, owner) VALUES(?,?,?)", proc.pid, started, owner)


def forget(db: DB, proc: asyncio.subprocess.Process) -> None:
    db.x("DELETE FROM procs WHERE pgid=?", proc.pid)


def reap(db: DB) -> list[str]:
    """Kill every recorded group that is still running, and forget them all; returns their owners.
    Only the driver may call this. A group id is not reused while any process of the group lives, so a
    live group whose leader is gone is the one recorded; a live leader must have the recorded start
    time, or the id now belongs to an unrelated process and is left alone."""
    killed = []
    for row in db.q("SELECT pgid, started, owner FROM procs"):
        pgid = row["pgid"]
        if alive(pgid) and _started(pgid) in ("", row["started"]):
            _signal(pgid, signal.SIGKILL)
            killed.append(row["owner"])
            log.warning(
                "killed what %s left running (process group %d) when its driver died", row["owner"], pgid
            )
            deadline = time.monotonic() + 2
            while alive(pgid) and time.monotonic() < deadline:
                time.sleep(POLL)
    db.x("DELETE FROM procs")
    return killed
