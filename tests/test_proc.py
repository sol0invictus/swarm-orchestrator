"""Child processes end with whatever stopped them: a timeout, a cancellation, the end of a turn. Nothing
a command started in the background outlives it, and a child holding the output pipe holds up nobody."""

import asyncio
import os
import time

import pytest
from conftest import HEAD, WORKERS, commit, run_to_finish

from swarm import proc
from swarm.errors import SwarmError


def gone(pid_file) -> bool:
    """The process whose pid the command wrote to this file has ended."""
    deadline = time.time() + 3
    while not pid_file.exists() and time.time() < deadline:
        time.sleep(0.05)
    pid = int(pid_file.read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    os.kill(pid, 9)  # leave nothing behind for the next test
    return False


def test_a_command_that_ignores_sigterm_is_killed_after_the_grace(tmp_path):
    pid = tmp_path / "pid"
    t = time.time()
    rc, out = asyncio.run(
        proc.sh(
            ["bash", "-c", f"trap '' TERM; echo so far; sleep 30 & echo $! > {pid}; wait"],
            tmp_path,
            timeout=1,
        )
    )
    assert rc == proc.TIMED_OUT and out == "so far\ntimed out after 1s"  # what it said is kept
    assert time.time() - t < 1 + proc.GRACE + 2
    assert gone(pid)


def test_a_cancelled_command_leaves_nothing_running(tmp_path):
    pid = tmp_path / "pid"

    async def main():
        task = asyncio.create_task(proc.sh(["bash", "-c", f"sleep 30 & echo $! > {pid}; wait"], tmp_path, 60))
        while not pid.exists():
            await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return True
        return False

    assert asyncio.run(main())
    assert gone(pid)


def test_a_turn_ends_with_its_background_children_and_is_not_held_up_by_them(make, tmp_path):
    toml = (
        HEAD
        + "[limits]\nmax_turns = 1\nturn_timeout_minutes = 0.25\n"
        + "".join(
            f'[[agents]]\nname = "{name}"\nharness = "command"\ncommand = "cat >/dev/null; {cmd} & echo $! > {{dir}}/{name}.pid; echo started"\n'
            for name, cmd in (
                ("quiet", "nohup sleep 301 >/dev/null 2>&1"),  # its output goes elsewhere
                ("pipe", "sleep 302"),  # it keeps the turn's output pipe open
            )
        )
    )
    cfg, db, ctl = make(toml)
    run_to_finish(cfg, db, ctl)
    turns = {r["agent"]: r for r in db.q("SELECT agent, ok, error, ended-started AS secs FROM turns")}
    assert {a: (t["ok"], t["error"]) for a, t in turns.items()} == {"quiet": (1, ""), "pipe": (1, "")}
    assert all(t["secs"] < 10 for t in turns.values())  # well short of the 15 s turn timeout
    assert gone(tmp_path / "quiet.pid") and gone(tmp_path / "pipe.pid")


def test_a_preflight_that_times_out_leaves_no_child(make, tmp_path):
    pid = tmp_path / "pid"
    cfg, _, ctl = make(
        HEAD + f'[merge]\npreflight = "sleep 30 & echo $! > {pid}; wait"\n' + WORKERS.format(n=1)
    )
    cfg.limits.test_timeout_minutes = 0.02
    commit(cfg, "w", "a.txt", "a\n")
    with pytest.raises(SwarmError, match=r"\(exit 124\)(.|\n)*timed out after 1s"):
        ctl.mq.submit("w", "slow preflight")
    assert gone(pid)
