"""Restarting a run on the installed code, and the run database's schema version."""

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from conftest import free_port

from swarm import mcp_server as m
from swarm.db import DB, SCHEMA_VERSION, SchemaError
from swarm.hub import Hub, key_of


def version(path) -> int:
    con = sqlite3.connect(path)
    try:
        return con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()


def test_a_new_database_carries_the_schema_version_and_an_old_one_is_migrated(tmp_path):
    path = tmp_path / "swarm.db"
    DB(path).close()
    assert version(path) == SCHEMA_VERSION

    old = (
        tmp_path / "old.db"
    )  # written before versions: user_version 0, and a tasks table without later columns
    con = sqlite3.connect(old)
    con.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT)")
    con.execute("INSERT INTO tasks VALUES(1, 'a')")
    con.commit()
    con.close()
    db = DB(old)
    assert db.one("SELECT * FROM tasks")["result"] == ""
    db.close()
    assert version(old) == SCHEMA_VERSION


def test_older_code_refuses_a_newer_database_and_says_so(tmp_path):
    folder = tmp_path / "project"
    data = folder / ".swarm" / "future"
    data.mkdir(parents=True)
    DB(data / "swarm.db").close()
    con = sqlite3.connect(data / "swarm.db")
    con.execute(f"PRAGMA user_version={SCHEMA_VERSION + 7}")
    con.close()
    said = f"this run was written by a newer agent-swarm (schema {SCHEMA_VERSION + 7}); upgrade"

    with pytest.raises(SchemaError, match=re.escape(said)):
        DB(data / "swarm.db")
    assert version(data / "swarm.db") == SCHEMA_VERSION + 7  # refusing changes nothing

    out = subprocess.run(
        [sys.executable, "-m", "swarm.cli", "status", str(data)], check=False, capture_output=True, text=True
    )
    assert out.returncode != 0 and said in out.stderr and "Traceback" not in out.stderr

    hub = Hub(tmp_path / "home", "http://127.0.0.1:1")
    hub.add(str(folder))
    (listed,) = hub.projects()
    assert listed["runs"] == []  # a run this hub cannot read is not listed as if it were broken
    with pytest.raises(SchemaError, match="upgrade"):
        asyncio.run(hub.resume(key_of(data)))


@pytest.fixture
def hub_home(tmp_path, monkeypatch):
    """A private hub that `swarm mcp` tools start on a free port, stopped after the test."""
    home, started, popen = tmp_path / "home", [], subprocess.Popen
    home.mkdir()
    (home / "hub.json").write_text(json.dumps({"url": f"http://127.0.0.1:{free_port()}"}))
    monkeypatch.setenv("SWARM_HOME", str(home))
    monkeypatch.setattr(m, "HOME", home)

    def spawn(args, **kw):
        started.append(popen(args, **kw))
        return started[-1]

    monkeypatch.setattr(m, "subprocess", SimpleNamespace(Popen=spawn, DEVNULL=subprocess.DEVNULL))
    yield home
    for proc in started:
        proc.terminate()
        proc.wait(30)


def until(check, why: str, seconds: float = 60):
    deadline = time.time() + seconds
    while not (found := check()):
        assert time.time() < deadline, why
        time.sleep(0.1)
    return found


def test_restart_moves_one_run_onto_new_processes_and_leaves_others_alone(tmp_path, hub_home):
    project = tmp_path / "essays"
    project.mkdir()
    (project / "gate").touch()
    # A turn that stays open: it only ends when the test opens the gate (a FIFO), or the run is cut off.
    (project / "hold.sh").write_text(
        f'cat > /dev/null\necho turn >> "{project}/turns-$SWARM_AGENT"\ncat "{project}/gate.fifo"\n'
    )
    subprocess.run(["mkfifo", str(project / "gate.fifo")], check=True)
    (project / "done.sh").write_text("cat > /dev/null\n")
    for name, script in (("live", "hold.sh"), ("done", "done.sh")):
        (project / f"{name}.toml").write_text(
            f'[run]\nname = "{name}"\nrepo = "workspace"\nquiet_seconds = 2\n[limits]\nmax_turns = 2\n'
            f'[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {project}/{script}"\n'
        )

    def run(name):
        return next(r for p in m.projects() for r in p["runs"] if r["name"] == name)

    def turns(name):
        file = project / f"turns-{name}"
        return len(file.read_text().split()) if file.exists() else 0

    def served_at(name):
        con = sqlite3.connect(project / ".swarm" / name / "swarm.db")
        try:
            return con.execute("SELECT value FROM meta WHERE key='url'").fetchone()[0]
        finally:
            con.close()

    m.start_run(str(project), "live.toml", name="live")
    m.start_run(str(project), "done.toml", name="done")
    until(lambda: turns("w") == 1, "the live run's agent did not start its turn")
    until(lambda: run("done")["state"] == "finished", "the other run did not finish")
    live_url, done_url = served_at("live"), served_at("done")

    assert m.restart_run("live") == "live: restarted"
    until(lambda: turns("w") == 2, "the agent did not take up its work after the restart")
    assert run("live")["state"] == "running"
    assert (
        served_at("done") == done_url and run("done")["state"] == "finished"
    )  # the other run was not touched
    assert served_at("live") != live_url  # a new process serves it
    assert m.status("live")["run"] == "live"  # and the hub passes its API on

    # A finished run stays finished unless it is reopened.
    with pytest.raises(ValueError, match="finished"):
        m.restart_run("done")
    assert run("done")["state"] == "finished"
    m.restart_run("done", reopen=True)
    assert run("done")["state"] != "finished"
    assert m.control_run("live", "stop") == "live: stopped"
    assert m.restart_run("live") == "live: restarted"  # a stopped run is started
    assert run("live")["state"] == "running"
