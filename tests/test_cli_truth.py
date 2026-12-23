"""The `swarm` command exits with the truth and says what is wrong in one line, never a traceback."""

import os
import signal
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

import pytest
from conftest import HEAD, free_port, swarm

from swarm import cli, cliutil, mcp_server
from swarm.errors import SwarmError

AGENT = '[[agents]]\nname = "w"\nharness = "command"\ncommand = "{command}"\n'


def project(tmp_path, command: str = "true", extra: str = "") -> str:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    (tmp_path / "swarm.toml").write_text(
        HEAD.replace("{port}", str(free_port())) + "checkpoint_minutes = 0\n"
        + "[limits]\nmax_turns = 1\npoll_seconds = 0.2\n" + extra + "\n" + AGENT.format(command=command)
    )  # fmt: skip
    return str(tmp_path / "swarm.toml")


def env(tmp_path, **more) -> dict:
    """A user's environment with a hub home of its own (nothing is registered) and no agent identity."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("SWARM_")}
    return {**clean, "SWARM_HOME": str(tmp_path / "home"), **more}


def test_bad_input_to_any_command_is_one_line_and_a_failing_exit(tmp_path, make):
    """Every command, given a run that does not exist, a wrong id, a path it cannot write or no agent
    environment. Commands that go through the hub (wait, set, link, command, restart, resume) are
    covered by the tests below without starting one."""
    cfg, _, ctl = make(HEAD + AGENT.format(command="true"))
    ctl.release()
    run, toml = str(cfg.data_dir), str(tmp_path / "swarm.toml")
    (tmp_path / "taken.toml").write_text("")
    closed = env(tmp_path, SWARM_URL=f"http://127.0.0.1:{free_port()}", SWARM_TOKEN="t", SWARM_AGENT="w")
    cases = [
        (["status", "nope"], "no run is called nope"),
        (["report", "nope"], "no run is called nope"),
        (["checkpoints", "nope"], "no run is called nope"),
        (["judge", "nope"], "no run is called nope"),
        (["export", run, "--out", "/dev/null/x"], "Not a directory"),
        (["fork", run, "again"], "has no checkpoints"),
        (["run", "missing.toml"], "cannot read"),
        (["serve", str(tmp_path / "missing.toml")], "cannot read"),
        (["run", toml, "--set", "limits.max_turns=five"], "max_turns must be a whole number, not 'five'"),
        (["run", toml, "--data-dir", "x", "--set", "nonsense"], "must look like key=value"),
        (["plan", "a goal", "--out", str(tmp_path / "taken.toml")], "already exists"),
        (["mods", "nope.py"], "could not be loaded"),
        (["study", "run", "nope.toml"], "No such file"),
        (["study", "report", "nope.toml"], "No such file"),
        (["post", "general", "hi"], "SWARM_URL is not set"),
        (["done", "1"], "SWARM_URL is not set"),
        (["verify", "--pass"], "SWARM_URL is not set"),
    ]
    for args, said in cases:
        done = swarm(*args, env=env(tmp_path))
        assert done.returncode == 1 and said in done.stderr, (args, done.stderr)
        assert "Traceback" not in done.stderr and len(done.stderr.strip().splitlines()) == 1, (
            args,
            done.stderr,
        )
    for args in (["done", "1"], ["submit", "x"], ["tasks"], ["read", "general"]):
        done = swarm(*args, env=closed)
        assert done.returncode == 1 and "cannot reach the controller" in done.stderr, (args, done.stderr)
        assert "Traceback" not in done.stderr
    assert swarm(env=env(tmp_path)).returncode == 2  # usage


def test_an_unexpected_error_is_one_line_and_exit_70(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["swarm", "status", "x"])
    monkeypatch.setattr(cli, "status", lambda target: {}["missing"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 70
    assert capsys.readouterr().err == (
        "swarm: unexpected KeyError: 'missing'. Run with SWARM_DEBUG=1 for the traceback\n"
    )
    monkeypatch.setenv("SWARM_DEBUG", "1")
    with pytest.raises(KeyError):
        cli.main()


@pytest.mark.parametrize(("event", "code"), [("timeout", 2), ("impossible", 3), ("merged", 0)])
def test_wait_exits_with_what_happened(monkeypatch, capsys, event, code):
    monkeypatch.setattr(sys, "argv", ["swarm", "wait", "r", "--until", "finished", "--timeout", "1"])
    monkeypatch.setattr(mcp_server, "call", lambda name, run, *a: {"event": event, "why": "because"})
    try:
        cli.main()
        exited = 0
    except SystemExit as e:
        exited = e.code
    assert (exited, capsys.readouterr().out) == (code, f"{event}: because\n")


def test_wait_on_a_stopped_run_returns_at_once(monkeypatch):
    monkeypatch.setattr(mcp_server, "find", lambda ref: ("http://x", "t", {"state": "stopped", "key": "k"}))
    started = time.time()
    got = mcp_server.wait("r", "finished", timeout=30)
    assert got == {"event": "impossible", "why": "the run is stopped: resume it first"}
    assert time.time() - started < 5
    # What has happened still counts: a finished run waited on for finished.
    monkeypatch.setattr(mcp_server, "find", lambda ref: ("http://x", "t", {"state": "finished", "key": "k"}))
    monkeypatch.setattr(mcp_server, "http", lambda *a: {"sub_counts": {}})
    assert mcp_server.wait("r", "finished")["event"] == "finished"


def test_resume_never_starts_a_stopped_run_without_reopen(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(mcp_server, "find", lambda ref: ("http://x", "t", {"state": "stopped", "key": "k"}))
    monkeypatch.setattr(mcp_server, "call", lambda name, *a: called.append((name, *a)) or "ok")
    monkeypatch.setattr(sys, "argv", ["swarm", "resume", "r"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert (
        exited.value.code == "swarm: r is stopped: `swarm resume r --reopen` starts it again" and not called
    )
    monkeypatch.setattr(sys, "argv", ["swarm", "resume", "r", "w2", "--reopen"])
    cli.main()
    assert called == [("control_run", "r", "resume"), ("control_agent", "r", "w2", "resume")]
    monkeypatch.setattr(mcp_server, "find", lambda ref: ("http://x", "t", {"state": "running", "key": "k"}))
    monkeypatch.setattr(sys, "argv", ["swarm", "resume", "r"])
    cli.main()
    assert called[-1] == ("control_agent", "r", "all", "resume")


def test_a_call_with_no_answer_says_it_may_have_gone_through(monkeypatch):
    """`swarm submit` waits for the gate's bound, a minute more; a timeout is one line, not a traceback."""
    monkeypatch.setenv("SWARM_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SWARM_TOKEN", "t")
    monkeypatch.setenv("SWARM_GATE_SECONDS", "900")
    waited = []

    def urlopen(req, timeout):
        waited.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(cliutil.urllib.request, "urlopen", urlopen)
    for slow in (True, False):
        with pytest.raises(SwarmError, match="may still have gone through. Check with `swarm submissions`"):
            cliutil.api("POST", "/api/submit", {}, slow=slow)
    assert waited == [960, 60]
    monkeypatch.setattr(
        cliutil.urllib.request,
        "urlopen",
        lambda req, timeout: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("timed out"))),
    )
    with pytest.raises(SwarmError, match="may still have gone through"):
        cliutil.api("POST", "/api/submit", {}, slow=True)


def test_run_exits_0_only_for_a_goal(tmp_path):
    done = swarm("run", project(tmp_path), env=env(tmp_path), timeout=180)
    assert done.returncode == 0 and "finished (quiescent)" in done.stdout, done.stdout + done.stderr


def test_run_without_its_goal_exits_1(tmp_path):
    """A task that the only agent cannot close: the run ends without its goal, and says so."""
    path = Path(project(tmp_path, extra='[[tasks]]\ntitle = "never done"\n'))
    path.write_text(path.read_text().replace('stop_when = "quiescent"', 'stop_when = "tasks_done"'))
    done = swarm("run", path, env=env(tmp_path), timeout=240)
    assert done.returncode == 1 and "finished (" in done.stdout, done.stdout + done.stderr
    assert "finished (tasks_done)" not in done.stdout


def test_run_interrupted_exits_130(tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-m", "swarm.cli", "run", project(tmp_path, command="sleep 60")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env(tmp_path),
    )  # fmt: skip
    for line in proc.stdout:
        if line.startswith("dashboard:"):
            break
    time.sleep(2)
    proc.send_signal(signal.SIGINT)
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 130 and "finished (interrupted)" in out, out + err
    assert "Traceback" not in err


def test_version_names_the_package_and_the_checkout(tmp_path):
    done = swarm("--version", env=env(tmp_path))
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True)
    assert done.returncode == 0 and done.stdout.strip() == f"swarm 0.1.0+{sha.stdout.strip()}"


def test_logging_is_on_for_every_command(tmp_path):
    (tmp_path / "talk.py").write_text(
        'import logging\n\nlogging.getLogger("talk").info("hello from a mod")\n'
    )
    done = swarm("mods", tmp_path / "talk.py", env=env(tmp_path))
    assert done.returncode == 0 and "INFO talk: hello from a mod" in done.stderr
    quiet = swarm("mods", tmp_path / "talk.py", env=env(tmp_path, SWARM_LOG="WARNING"))
    assert "hello" not in quiet.stderr


def test_a_run_name_that_is_also_a_file_here_is_still_a_name(tmp_path, monkeypatch):
    from swarm import runref

    (tmp_path / "demo").write_text("not a config\n")
    monkeypatch.chdir(tmp_path)
    assert runref.data_dir("demo") is None
