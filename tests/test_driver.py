"""One process drives a run. A second one is refused before it changes anything; one that starts after
a driver died ends what the dead one left running; and a driver that stops leaves nothing behind."""

import asyncio
import os
import subprocess
import sys
import threading
import time

import pytest
from conftest import HEAD, NEVER, WORKERS, commit, statuses, wait_for

from swarm.controller import Controller
from swarm.db import DB
from swarm.errors import SwarmError
from swarm.mergeq import git

DRIVER = """
import asyncio, sys
from swarm.config import load
from swarm.controller import Controller
from swarm.db import DB
cfg = load(sys.argv[1], {"limits.poll_seconds": 0.2})
ctl = Controller(cfg, DB(cfg.data_dir / "swarm.db"))
ctl.setup()
async def main():
    await ctl.start()
    await asyncio.sleep(3600)
asyncio.run(main())
"""


def running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_second_driver_is_refused_before_it_changes_anything(make):
    cfg, db, ctl = make(HEAD + '[merge]\ntest_command = "sleep 5"\n' + WORKERS.format(n=2))
    commit(cfg, "w1", "a.txt", "a\n")
    ctl.mq.submit("w1", "adds a.txt")
    db.x("UPDATE agents SET state='running' WHERE name='w2'")  # the live driver has a turn going
    subs = db.q("SELECT * FROM submissions WHERE status='queued'")
    gate = threading.Thread(target=lambda: asyncio.run(ctl.mq._process(subs)))
    gate.start()

    def gating() -> bool:  # the gate's export of the candidate holds the change
        return any((cfg.data_dir / "export").glob("gate-*/a.txt"))

    wait_for(lambda: gating() and statuses(db) == ["testing"], 30)
    with pytest.raises(SwarmError, match=r"^another process \(pid \d+.*\) is driving this run$"):
        Controller(cfg, DB(cfg.data_dir / "swarm.db")).setup()
    assert statuses(db) == ["testing"] and db.agent("w2")["state"] == "running" and gating()
    gate.join()
    assert statuses(db) == ["merged"]
    assert "a.txt" in git(cfg.run.repo, "ls-tree", "--name-only", cfg.integration_branch).split()
    cli = subprocess.run(
        [sys.executable, "-m", "swarm.cli", "run", str(cfg.data_dir)],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    assert cli.returncode == 1 and cli.stdout == ""
    assert cli.stderr.strip().startswith("swarm: another process (pid ") and len(cli.stderr.splitlines()) == 1
    assert db.agent("w2")["state"] == "running"


def test_a_driver_that_starts_after_one_died_ends_its_turns(make, tmp_path):
    cfg, db, ctl = make(
        NEVER + '[[agents]]\nname = "a"\nharness = "command"\n'
        'command = "cat >/dev/null; echo $$ > {dir}/turn.pid; while true; do sleep 0.2; done"\n'
    )
    ctl.release()
    driver = subprocess.Popen([sys.executable, "-c", DRIVER, str(tmp_path / "swarm.toml")])
    pid_file = tmp_path / "turn.pid"
    wait_for(lambda: pid_file.exists() and pid_file.read_text().strip(), 60)
    pid = int(pid_file.read_text())
    driver.kill()  # kill -9, OOM: the driver gets no chance to stop its turns
    driver.wait()
    time.sleep(0.5)
    assert running(pid) and db.agent("a")["state"] == "running"  # the turn lives on without a driver
    Controller(cfg, DB(cfg.data_dir / "swarm.db")).setup()
    assert not running(pid) and db.agent("a")["state"] == "idle"


def test_a_group_whose_id_was_reused_is_left_alone(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=1))
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)  # not this run's: it got the id later
    try:
        db.x("INSERT INTO procs(pgid, started, owner) VALUES(?, 'Thu Jan  1 00:00:00 1970', 'w')", other.pid)
        ctl.release()
        Controller(cfg, DB(cfg.data_dir / "swarm.db")).setup()
        assert other.poll() is None
        assert not db.q("SELECT * FROM procs")
    finally:
        other.kill()


def test_stopping_ends_the_eval_and_waits_for_background_work(make, tmp_path):
    pid_file = tmp_path / "eval.pid"
    _, db, ctl = make(
        NEVER + f'[eval]\ncommand = "sleep 30 & echo $! > {pid_file}; wait"\n' + WORKERS.format(n=1)
    )

    def slow_write() -> None:
        time.sleep(1)
        db.set_meta("late", "written")

    async def main():
        await ctl.start()
        while not pid_file.exists():
            await asyncio.sleep(0.05)
        ctl.offload(slow_write)
        await ctl.stop()
        return db.meta("late")

    assert asyncio.run(main()) == "written"  # stop() returned only once the thread had finished
    assert not running(int(pid_file.read_text()))
    assert not db.q("SELECT * FROM procs")
