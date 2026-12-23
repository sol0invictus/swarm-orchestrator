"""The store: transactions that commit whole or not at all, and opening a run another process is writing."""

import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from conftest import agents

from swarm import board
from swarm import db as dbmod
from swarm.db import DB


def locker(path, seconds: float) -> subprocess.Popen:
    """Another process holding the run's write lock for `seconds`, with a write of its own in flight."""
    holder = subprocess.Popen(
        [sys.executable, "-c", (
            "import sqlite3, sys, time\n"
            f"c = sqlite3.connect({str(path)!r}, isolation_level=None)\n"
            "c.execute('BEGIN IMMEDIATE'); c.execute(\"INSERT INTO meta VALUES('other', 'x')\")\n"
            f"print('locked', flush=True); time.sleep({seconds}); c.execute('COMMIT')\n"
        )],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    assert holder.stdout.readline().strip() == "locked"
    return holder


def test_a_write_that_fails_on_a_lock_leaves_no_transaction_open(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "BUSY_SECONDS", 0.3)
    path = tmp_path / "t.db"
    db = DB(path)
    agents(db, w1="", w2="")
    holder = locker(path, 1.5)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        board.delivered(db, "w1", [{"id": 1}])  # db.many under another process's lock
    holder.wait()
    db.x("INSERT INTO tasks(title, created) VALUES('written after the failure', 0)")
    board.post(db, "w2", "general", "@w1 after the failure")
    other = sqlite3.connect(path, isolation_level=None, timeout=1)
    assert other.execute("SELECT title FROM tasks").fetchall() == [("written after the failure",)]
    assert other.execute("SELECT COUNT(*) FROM messages").fetchone() == (1,)
    other.execute("INSERT INTO meta VALUES('third', 'x')")  # nobody is left holding the write lock


def test_tx_commits_whole_rolls_back_whole_and_nests(db):
    with db.tx():
        db.x("INSERT INTO meta VALUES('a', '1')")
        with db.tx():  # joins the outer transaction
            db.x("INSERT INTO meta VALUES('b', '2')")
        assert db.val("SELECT COUNT(*) FROM meta WHERE key IN ('a', 'b')") == 2
    with pytest.raises(KeyboardInterrupt), db.tx():
        db.x("INSERT INTO meta VALUES('c', '3')")
        with db.tx():
            db.x("INSERT INTO meta VALUES('d', '4')")
        raise KeyboardInterrupt
    other = DB(db.path)
    assert [r["key"] for r in other.q("SELECT key FROM meta WHERE key IN ('a','b','c','d') ORDER BY key")] == [
        "a", "b",
    ]  # fmt: skip
    assert db.x("UPDATE meta SET value='9' WHERE key='a' AND value='1'")[1] == 1  # compare-and-set took
    assert db.x("UPDATE meta SET value='9' WHERE key='a' AND value='1'")[1] == 0  # and does not again


def test_read_then_write_in_tx_never_loses_an_update(db):
    db.set_meta("n", "0")

    def bump() -> None:
        for _ in range(200):
            with db.tx():
                n = int(db.meta("n"))
                time.sleep(0)  # let the other thread try to read the same value
                db.set_meta("n", str(n + 1))

    threads = [threading.Thread(target=bump) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert DB(db.path).meta("n") == "400"


def test_a_run_another_process_is_writing_can_still_be_opened_and_read(tmp_path):
    path = tmp_path / "t.db"
    DB(path).set_meta("run_name", "t")
    holder = locker(path, 4)
    try:
        t = time.time()
        reader = DB(path)  # a report, or the hub listing its runs
        assert reader.meta("run_name") == "t"
        assert time.time() - t < 2
    finally:
        holder.wait()
