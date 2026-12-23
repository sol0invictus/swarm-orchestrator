"""A run that does not stop when asked is killed, and what its agents were running ends with it."""

import asyncio
import subprocess
import sys
import time

from swarm import proc, runproc
from swarm.db import DB

STUBBORN = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"


def test_a_run_killed_after_the_stop_grace_leaves_no_agent_turn_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(runproc, "STOP_SECONDS", 0.5)
    db = DB(tmp_path / "swarm.db")
    turn = subprocess.Popen(["sleep", "300"], start_new_session=True)  # an agent's turn the run started
    db.x("INSERT INTO procs(pgid, started, owner) VALUES(?,?,?)", turn.pid, proc._started(turn.pid), "a")
    children = runproc.Children()
    run = subprocess.Popen([sys.executable, "-c", STUBBORN], stdout=subprocess.PIPE, text=True)
    assert run.stdout.readline().strip() == "up"
    children.procs["k"], children.dirs["k"] = run, tmp_path
    asyncio.run(children.stop("k"))
    deadline = time.time() + 5
    while turn.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    assert run.poll() is not None and turn.poll() is not None
    assert db.val("SELECT COUNT(*) FROM procs") == 0
