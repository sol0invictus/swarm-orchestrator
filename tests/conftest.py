"""Helpers for plumbing tests. Agents are shell scripts (the `command` harness): no model is called."""

import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest
import uvicorn

from swarm.config import load
from swarm.controller import Controller
from swarm.db import DB
from swarm.server import create_app


@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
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
        cfg = load(tmp_path / "swarm.toml")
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
        for attempt in range(
            5
        ):  # a turn of the agent itself may take its token away: ask again with a new one
            token = db.operator_token() if agent == "human" else db.issue_token(agent)
            req = urllib.request.Request(
                f"http://127.0.0.1:{cfg.run.port}{path}", method=method,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )  # fmt: skip
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                if e.code != 401 or agent == "human" or attempt == 4:
                    return e.code, json.load(e)

    try:
        yield call, thread
    finally:
        server.should_exit = True
        thread.join()


def run_to_finish(cfg, db, ctl, timeout: float = 90) -> None:
    """Serve until the run reports itself finished (the server then exits on its own)."""
    with serving(cfg, db, ctl) as (_, thread):
        thread.join(timeout)
    assert db.meta("finished_at"), "the run did not finish in time"
