import time

import pytest
from test_mcp import hub_home  # noqa: F401  (a private hub for the test)

from swarm import cli
from swarm import mcp_server as m


@pytest.fixture
def finished(tmp_path, hub_home):  # noqa: F811
    """A finished run called `draft` in the project `essays`: (project folder, key)."""
    project = tmp_path / "essays"
    project.mkdir()
    (project / "swarm.toml").write_text(
        '[run]\nname = "draft"\nrepo = "workspace"\nquiet_seconds = 2\n[limits]\nmax_turns = 1\n'
        '[[agents]]\nname = "w"\nharness = "command"\ncommand = "cat > /dev/null"\n'
    )
    key = m.start_run(str(project), name="draft")["key"]
    deadline = time.time() + 60
    while next(r for p in m.projects() for r in p["runs"])["state"] != "finished":
        assert time.time() < deadline, "the run did not finish"
        time.sleep(0.2)
    return project, key


def swarm(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["swarm", *argv])
    cli.main()


def test_every_form_of_naming_a_run_reaches_the_same_run(finished, monkeypatch, capsys):
    project, key = finished
    data_dir = next(project.glob(".swarm/draft"))
    for ref in ("draft", "essays/draft", key, str(data_dir), str(project / "swarm.toml")):
        swarm(monkeypatch, "status", ref)
        assert capsys.readouterr().out.startswith("draft: finished"), ref
        swarm(monkeypatch, "report", ref)
        assert capsys.readouterr().out.strip().endswith("report.html"), ref
    for ref in ("draft", "essays/draft", key, str(data_dir), str(project / "swarm.toml")):
        assert m.status(ref)["state"] == "finished", ref


@pytest.mark.parametrize("command", ["status", "report", "export"])
def test_a_wrong_name_is_one_line_naming_the_runs_that_exist(finished, monkeypatch, command):
    with pytest.raises(SystemExit) as e:
        swarm(monkeypatch, command, "nope")
    assert str(e.value) == "swarm: no run is called nope. Runs: essays/draft"


def test_a_missing_path_is_one_line_too(finished, monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as e:
        swarm(monkeypatch, "status", str(tmp_path / "gone" / "swarm.toml"))
    assert str(e.value).startswith("swarm: no run is called ") and "Runs: essays/draft" in str(e.value)
