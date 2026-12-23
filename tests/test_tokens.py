"""The operator's tokens are never printed or logged, and the files that hold them are the owner's alone."""

import contextlib
import json
import os
import signal
import sqlite3
import stat
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from conftest import free_port, wait_for

from swarm import hub as hubmod
from swarm import mcp_server

BASE = '[run]\nname = "quiet"\nrepo = "workspace"\nstop_when = "never"\n[[agents]]\nname = "w"\nharness = "command"\ncommand = "cat > /dev/null"\n'  # fmt: skip


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def call(base: str, token: str, method: str, path: str, body=None, host: str = ""):
    req = urllib.request.Request(
        base + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", **({"Host": host} if host else {})},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_no_token_is_printed_logged_or_left_readable_and_a_run_link_opens_one_run(tmp_path, monkeypatch):
    home, project, port = tmp_path / "home", tmp_path / "project", free_port()
    home.mkdir(mode=0o755)
    project.mkdir()
    (project / "swarm.toml").write_text(BASE)
    old = "older-hub-token-printed-in-clear"
    (home / "hub.json").write_text(json.dumps({"url": f"http://127.0.0.1:{port}", "token": old}))
    (home / "hub.log").write_text(
        f"open:     http://127.0.0.1:{port}/#token={old}\n"
    )  # as an older version did
    for f in ("hub.json", "hub.log"):
        (home / f).chmod(0o644)
    monkeypatch.setenv("SWARM_HOME", str(home))
    monkeypatch.setattr(mcp_server, "HOME", home)
    url, token = mcp_server.hub()  # starts the hub in the background, as `swarm mcp` does
    hub_pid = int(subprocess.check_output(["pgrep", "-f", f"swarm.cli hub --port {port}"]).split()[0])
    try:
        assert token == old and (mode(home), mode(home / "hub.json"), mode(home / "hub.log")) == (
            0o700,
            0o600,
            0o600,
        )
        printed = (home / "hub.log").read_text().splitlines()[-1]
        assert "#code=" in printed and token not in printed

        pid = call(url, token, "POST", "/api/hub/projects", {"path": str(project)})[1]["id"]
        key = call(url, token, "POST", "/api/hub/runs", {"project": pid, "config": "swarm.toml"})[1]["key"]
        data = Path(
            next(r["path"] for p in call(url, token, "GET", "/api/hub/projects")[1] for r in p["runs"])
        )
        wait_for(lambda: "dashboard:" in (data / "serve.log").read_text(), 60)
        run_token = (data / "operator.token").read_text().strip()
        assert [mode(data / f) for f in ("", "swarm.db", "operator.token", "serve.log")] == [
            0o700,
            0o600,
            0o600,
            0o600,
        ]
        served = (data / "serve.log").read_text()
        assert "#code=" in served and run_token not in served and token not in served

        # A one-run link gives that run's operator token: it opens that run, not the hub or other runs.
        code = call(url, token, "POST", "/api/hub/link", {"run": key})[1]["code"]
        assert call(url, "", "POST", "/api/hub/exchange", {"code": code})[0] == 401  # not a code for the hub
        code = call(url, token, "POST", "/api/hub/link", {"run": key})[1]["code"]
        assert call(url, "", "POST", "/api/hub/exchange", {"code": code, "run": key}) == (
            200,
            {"token": run_token},
        )
        assert call(url, run_token, "GET", f"/r/{key}/api/state")[0] == 200
        assert call(url, run_token, "GET", "/api/hub/projects")[0] == 401
        code = call(url, token, "POST", "/api/hub/link")[1]["code"]
        assert call(url, "", "POST", "/api/hub/exchange", {"code": code}) == (200, {"token": token})

        # Only the names the servers are known by are answered (no DNS rebinding).
        assert call(url, token, "GET", "/api/hub/projects", host="evil.example")[0] == 421
        assert call(url, token, "GET", "/api/hub/projects", host=f"localhost:{port}")[0] == 200
        with contextlib.closing(sqlite3.connect(data / "swarm.db")) as con:
            child = con.execute("SELECT value FROM meta WHERE key='url'").fetchone()[0]
        assert (
            call(child, run_token, "GET", "/api/state", host=f"evil.example:{child.rpartition(':')[2]}")[0]
            == 421
        )

        # Rotating: the old token opens nothing at once, and the log that holds it is named.
        said = hubmod.rotate()
        new = json.loads((home / "hub.json").read_text())["token"]
        assert "uses the new token now" in said and str(home / "hub.log") in said and new != old
        assert call(url, old, "GET", "/api/hub/projects")[0] == 401
        assert call(url, new, "GET", "/api/hub/projects")[0] == 200 and mode(home / "hub.json") == 0o600
        call(url, new, "POST", f"/api/hub/runs/{key}/stop", {})
    finally:
        os.kill(hub_pid, signal.SIGTERM)
        with contextlib.suppress(ChildProcessError):  # it is this process's child, unless already reaped
            os.waitpid(hub_pid, 0)


def test_rotating_a_hub_that_is_not_running_rewrites_its_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("SWARM_HOME", str(home))
    home.mkdir()
    (home / "hub.json").write_text(json.dumps({"url": f"http://127.0.0.1:{free_port()}", "token": "a" * 32}))
    said = hubmod.rotate()
    saved = json.loads((home / "hub.json").read_text())
    assert "not running" in said and saved["token"] != "a" * 32 and mode(home / "hub.json") == 0o600
