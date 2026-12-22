"""Helpers for plumbing tests. Agents are shell scripts (the `command` harness): no model is called."""

import asyncio
import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from swarm import board
from swarm.config import load
from swarm.controller import Controller
from swarm.db import DB
from swarm.mergeq import git
from swarm.server import create_app


@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    # A suite run by an agent of a swarm must not inherit that agent's identity (SWARM_AGENT, SWARM_TOKEN, ...).
    for var in [v for v in os.environ if v.startswith("SWARM_")]:
        monkeypatch.delenv(var)
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.invalid")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def make(tmp_path):
    """make(toml, scripts) -> (cfg, db, ctl) for a fresh repo. `{dir}` and `{port}` are filled in."""

    def build(toml: str, scripts: dict[str, str] | None = None, files: dict[str, str] | None = None):
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        for name, text in (files or {"README": "base\n"}).items():
            (repo / name).write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        for name, text in (scripts or {}).items():
            (tmp_path / name).write_text(text)
        (tmp_path / "swarm.toml").write_text(
            toml.replace("{dir}", str(tmp_path)).replace("{port}", str(free_port()))
        )
        cfg = load(tmp_path / "swarm.toml", {"limits.poll_seconds": 0.2})
        cfg.data_dir.mkdir(parents=True)
        db = DB(cfg.data_dir / "swarm.db")
        ctl = Controller(cfg, db)
        ctl.setup()
        return cfg, db, ctl

    return build


@contextmanager
def serving(cfg, db, ctl):
    """Run the controller and API in a background thread. Yields call(agent, method, path, body)."""
    server = uvicorn.Server(uvicorn.Config(create_app(cfg, db, ctl), port=cfg.run.port, log_level="warning"))
    ctl.on_finish = lambda: setattr(server, "should_exit", True)
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)

    def call(agent: str, method: str, path: str, body: dict | None = None):
        token = db.operator_token() if agent == "human" else ctl.token(agent)
        req = urllib.request.Request(
            f"http://127.0.0.1:{cfg.run.port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )  # fmt: skip
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    try:
        yield call, thread
    finally:
        server.should_exit = True
        thread.join()


def wait_for(condition, timeout: float = 240) -> None:
    """Return when the event has happened. The timeout only ends a hang; a loaded machine is slow, not wrong."""
    deadline = time.time() + timeout
    while not condition() and time.time() < deadline:
        time.sleep(0.2)


def run_to_finish(cfg, db, ctl, timeout: float = 90) -> None:
    """Serve until the run reports itself finished (the server then exits on its own)."""
    with serving(cfg, db, ctl) as (_, thread):
        thread.join(timeout)
    assert db.meta("finished_at"), "the run did not finish in time"


HEAD = """
[run]
name = "t"
repo = "repo"
port = {port}
stop_when = "quiescent"
quiet_seconds = 3
"""


def agents(db: DB, **lanes: str) -> None:
    for name, lane in lanes.items():
        policy, _, lane = lane.rpartition(":")
        db.x(
            "INSERT INTO agents(name, lane, notify, spec) VALUES(?,?,?,'{}')",
            name,
            lane,
            policy or "mentions",
        )


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def inbox(db, agent):
    return [m["id"] for m in board.inbox(db, agent)]


WORKERS = '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\ncount = {n}\n'


def commit(cfg, agent: str, path: str, text: str) -> None:
    wt = cfg.worktree(agent)
    (wt / path).write_text(text)
    git(wt, "add", path)
    git(wt, "commit", "-q", "-m", f"{agent} edits {path}")


def drain(ctl) -> None:
    async def go():
        while subs := ctl.db.q(
            "SELECT * FROM submissions WHERE status='queued' ORDER BY id LIMIT ?", ctl.cfg.merge.batch_size
        ):
            await ctl.mq._process(subs)

    asyncio.run(go())


def statuses(db) -> list[str]:
    return [s["status"] for s in db.q("SELECT status FROM submissions ORDER BY id")]


ORG = """
[org]
claim = "assigned"
comms = "team"
review_by = "manager"
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 4
reports_to = "lead"
[[agents]]
name = "lead"
harness = "command"
command = "true"
count = 2
reports_to = "director"
[[agents]]
name = "director"
harness = "command"
command = "true"
"""


NEVER = HEAD.replace('stop_when = "quiescent"', 'stop_when = "never"')


def bosses(db) -> dict:
    return {r["name"]: r["boss"] for r in db.q("SELECT name, boss FROM agents WHERE hold!='retired'")}


SOLO = """
cat > /dev/null
[ -f mine.txt ] && exit 0
set -e
echo "$SWARM_AGENT" > "$SWARM_AGENT.txt" && cp "$SWARM_AGENT.txt" mine.txt
git add "$SWARM_AGENT.txt" && git commit -qm "$SWARM_AGENT" && swarm submit "file from $SWARM_AGENT"
"""


TEAM = """
[[agents]]
name = "boss"
harness = "command"
command = "true"
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 3
reports_to = "boss"
"""


MODS = Path(__file__).parent.parent / "examples" / "mods"
WITH_MODS = HEAD.replace("[run]", f'[run]\nmods = ["{MODS}/standup.py", "{MODS}/rules.py"]')
