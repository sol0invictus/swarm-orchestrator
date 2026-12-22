import asyncio
import json
import subprocess
import time
from types import SimpleNamespace

import pytest
from conftest import free_port, serving

from swarm import mcp_server as m

IDLE = """
[run]
name = "served"
repo = "repo"
port = {port}
stop_when = "never"
[[agents]]
name = "quiet"
harness = "command"
command = "cat > /dev/null"
"""


@pytest.fixture
def hub_home(tmp_path, monkeypatch):
    """A private hub: `swarm mcp` starts it on a free port, and it is stopped after the test."""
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
        proc.wait(10)


def test_mcp_tools_operate_runs_through_the_hub_and_a_served_run_directly(make, tmp_path, hub_home):
    project = tmp_path / "essays"
    project.mkdir()
    (project / "solo.sh").write_text(
        'cat > /dev/null\n[ -f "$SWARM_AGENT.txt" ] && exit 0\nset -e\n'
        'swarm post general "@human which title, $SWARM_AGENT asks" --question\necho x > "$SWARM_AGENT.txt"\n'
        'git add -A && git commit -qm work && swarm submit "work by $SWARM_AGENT"\n'
    )
    (project / "swarm.toml").write_text(
        '[run]\nname = "draft"\nrepo = "workspace"\nquiet_seconds = 2\n[limits]\nmax_turns = 2\n'
        f'[[agents]]\nname = "w"\ncount = 2\nharness = "command"\ncommand = "bash {project}/solo.sh"\n'
    )

    def run(name):
        return next(r for p in m.projects() for r in p["runs"] if r["name"] == name)

    # Nothing is running: the first tool call starts the hub, and a folder becomes a project by starting a run in it.
    assert m.projects() == []
    key = m.start_run(str(project), name="first")["key"]
    deadline = time.time() + 60
    while run("first")["state"] != "finished":
        assert time.time() < deadline, "the run did not finish"
        time.sleep(0.3)
    (listed,) = m.projects()
    assert (listed["name"], listed["configs"][0]["file"], run("first")["merged"]) == (
        "essays",
        "swarm.toml",
        2,
    )

    # What needs the operator is in the status, and a reply answers it.
    status = m.status("first")
    assert (status["state"], status["submissions"], status["tasks"]) == ("finished", {"merged": 2}, {})
    assert [a["name"] for a in status["agents"]] == ["w1", "w2"] and "general" in status["channels"]
    first, second = (ask["id"] for ask in status["waiting_on_you"])
    assert status["waiting_on_you"][0]["question"] == "open"
    assert m.say("first", "Call it Draft", reply_to=first).startswith("posted as message")
    assert [ask["id"] for ask in m.status("essays/first")["waiting_on_you"]] == [second]
    assert [ask["id"] for ask in m.open_asks(key)] == [second]

    # The board, tasks, decisions, agents and numbers.
    m.say("first", "write shorter", to="w2")
    m.say("first", "@w1 thanks")
    assert m.read_board("first")[-1]["body"] == "@w1 thanks"
    assert [x["channel"] for x in m.read_board("first", search="shorter")] == ["dm:human:w2"]
    assert m.add_task("first", "One more page", after=[]) == "added task 1"
    assert [t["title"] for t in m.tasks("first", "open")] == ["One more page"] and m.tasks(
        "first", "done"
    ) == []
    assert m.decide("first", "Which ending?", ["Open questions", "Nothing"]) == "opened decision 1"
    assert m.status("first")["open_decisions"][0]["question"] == "Which ending?"
    m.control_agent("first", "all", "pause")
    assert {a["status"] for a in m.status("first")["agents"]} == {"paused"}
    merged = m.submissions("first", "merged")
    assert len(merged) == 2 and isinstance(m.diff("first", merged[0]["id"]), str)
    assert m.report("first")["merged"] == 2 and m.agent_log("first", "w1", last=5)
    with pytest.raises(ValueError, match="no run is called nope. Runs: essays/first"):
        m.status("nope")

    # No tool hands out a token.
    token = json.loads((hub_home / "hub.json").read_text())["token"]
    assert token not in json.dumps([m.projects(), m.status("first"), m.report("first")])

    # A stopped run can be read but not changed.
    assert m.control_run("first", "stop") == "first: stopped"
    assert m.read_board("first")[-1]["body"] == "@w1 thanks"
    with pytest.raises(ValueError, match="viewing only"):
        m.say("first", "anyone there?")
    with pytest.raises(ValueError, match="viewing only"):  # also with a body the hub never reads
        m.say("first", "x" * 3_000_000)

    # A run that `swarm serve` drives is not the hub's to change, so its own server is asked.
    cfg, db, ctl = make(IDLE)
    with serving(cfg, db, ctl):
        m.http(*m.hub(), "POST", "/api/hub/projects", {"path": str(tmp_path)})
        assert m.find("served")[0] == f"http://127.0.0.1:{cfg.run.port}"
        m.say("served", "hello swarm")
        assert db.one("SELECT author, body FROM messages ORDER BY id DESC") == {
            "author": "human", "body": "hello swarm",
        }  # fmt: skip

    # The same functions are what an MCP client sees.
    tools = asyncio.run(m.server().list_tools())
    assert {t.name for t in tools} == {t.__name__ for t in m.TOOLS}
    assert all(t.description for t in tools)
    with pytest.raises(Exception, match="viewing only"):  # a refusal is passed on with its reason
        asyncio.run(m.server().call_tool("say", {"run": "first", "text": "anyone there?"}))


def test_mcp_tools_for_verification_plan_staffing_mods_and_incidents(make, tmp_path, monkeypatch, hub_home):
    from swarm import judge

    cfg, db, ctl = make(IDLE)
    with serving(cfg, db, ctl):
        m.http(*m.hub(), "POST", "/api/hub/projects", {"path": str(tmp_path)})
        assert m.verification("served") == {"verdicts": 0, "failed": 0, "evidence": []}
        db.x(
            "INSERT INTO verifications(ts, agent, sha, ok, text, cmd, rc, out) VALUES(1,'v','abc',1,'','true',0,'fine')"
        )
        assert m.verification("served")["evidence"][0]["cmd"] == "true"

        assert "claim: open, assigned, auction" in m.mods("served")
        ctl.incident("quiet", 1, "stall", "task 1")
        ctl.incident("quiet", 1, "guard", "rm -rf")
        assert [i["rule"] for i in m.incidents("served")] == ["guard", "stall"]
        assert [i["rule"] for i in m.incidents("served", "stall")] == ["stall"]

        assert m.hire("served", "quiet", 1)["added"] == ["quiet2"]
        assert m.fire("served", "quiet2") == "quiet2: retired"
        assert db.agent("quiet2")["hold"] == "retired"

    asked = {}

    def ask(harness, model, prompt):
        asked["prompt"] = prompt
        return {
            "agents": [{"name": "writer", "count": 1}, {"name": "checker", "can_verify": True}],
            "tasks": [{"title": "Write it", "body": "x"}],
        }

    monkeypatch.setattr(judge, "ask", ask)
    project = tmp_path / "essay"
    project.mkdir()
    assert "Nothing has started" in m.plan("an essay on tides", str(project))
    assert "writer" in (project / "swarm.toml").read_text() and "tides" in asked["prompt"]
    with pytest.raises(ValueError, match="already exists"):
        m.plan("again", str(project))
