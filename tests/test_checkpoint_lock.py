"""Checkpoints keep how far the log tables had grown, not a copy of them; a lock says who drives a run."""

import fcntl
import json
import sqlite3
import subprocess
import sys
import threading

import pytest
from conftest import NEVER, TEAM

from swarm import live, lock
from swarm.db import LOGS
from swarm.errors import SwarmError
from swarm.fork import fork, reload

HOLDER = "import sys, pathlib; from swarm import lock; f = lock.hold(pathlib.Path(sys.argv[1])); print('held', flush=True); sys.stdin.read()"


def rows(path, table):
    con = sqlite3.connect(path)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def test_a_checkpoint_keeps_marks_for_the_logs_and_a_fork_gets_the_rows_up_to_them(make):
    cfg, db, ctl = make(NEVER + TEAM)
    for i in range(3):
        db.x("INSERT INTO events(ts, agent, turn, kind, data) VALUES(1, 'w1', 1, 'text', ?)", f"before {i}")
    db.x("INSERT INTO incidents(ts, agent, turn, rule, excerpt) VALUES(1, 'w1', 1, 'r', 'x')")
    saved = ctl.checkpoint("m")
    for i in range(2):
        db.x("INSERT INTO events(ts, agent, turn, kind, data) VALUES(2, 'w1', 2, 'text', ?)", f"after {i}")
    point = json.loads((cfg.data_dir / "checkpoints" / "001" / "checkpoint.json").read_text())
    assert point["marks"] == saved["marks"] and set(point["marks"]) == set(LOGS)
    assert point["marks"]["events"] == db.val("SELECT MAX(id) FROM events") - 2
    # The checkpoint holds no log rows; everything else is there.
    saved_db = cfg.data_dir / "checkpoints" / "001" / "swarm.db"
    assert [rows(saved_db, t) for t in ("events", "incidents")] == [0, 0]
    assert rows(saved_db, "agents") == db.val("SELECT COUNT(*) FROM agents")

    _, db2 = reload(fork(cfg.data_dir, "latest", "again"))
    data = [r["data"] for r in db2.q("SELECT data FROM events ORDER BY id")]
    assert data == ["before 0", "before 1", "before 2"]
    assert db2.val("SELECT COUNT(*) FROM incidents") == 1


def test_a_checkpoint_made_before_marks_existed_still_forks(make):
    cfg, _, ctl = make(NEVER + TEAM)
    ctl.checkpoint("old")
    file = cfg.data_dir / "checkpoints" / "001" / "checkpoint.json"
    file.write_text(json.dumps({k: v for k, v in json.loads(file.read_text()).items() if k != "marks"}))
    assert reload(fork(cfg.data_dir, "latest", "plain"))[0].run.name == "plain"


def test_the_lock_is_refused_while_held_and_free_once_the_holder_ends(tmp_path):
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        who = lock.holder(tmp_path)
        assert who == f"pid {holder.pid}, code {live.code_version()}"
        assert lock.holder(tmp_path) == who  # probing writes nothing
        with pytest.raises(SwarmError, match=f"pid {holder.pid}, code "):
            lock.hold(tmp_path)
    finally:
        holder.kill()
        holder.wait()
    assert not lock.holder(tmp_path)
    lock.hold(tmp_path).close()
    assert not lock.holder(tmp_path)


def test_the_hub_sees_a_run_as_driven_by_the_lock_not_by_recent_writes(make, tmp_path):
    from swarm.hub import Hub

    cfg, db, ctl = make(NEVER + TEAM)
    ctl.release()  # the run is set up and nobody drives it
    hub = Hub(tmp_path / "home", "http://127.0.0.1:1")
    db.set_meta("touched", "now")  # a recent write used to make a stopped run look driven
    assert hub._run(cfg.data_dir, "")["state"] == "stopped"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(cfg.data_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert hub._run(cfg.data_dir, "")["state"] == "external"
    finally:
        holder.kill()
        holder.wait()
    assert hub._run(cfg.data_dir, "")["state"] == "stopped"


def test_hold_waits_for_a_prober_that_lets_go_and_probing_never_blocks_it(tmp_path, monkeypatch):
    monkeypatch.setattr(lock, "RETRY_SECONDS", 5.0)
    probe = (tmp_path / "driver.lock").open("a+")
    fcntl.flock(probe, fcntl.LOCK_SH)
    release = threading.Timer(0.1, probe.close)
    release.start()
    lock.hold(tmp_path).close()
    release.join()


def test_a_run_starts_with_no_git_on_the_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "+" not in live.code_version()
    lock.hold(tmp_path).close()
