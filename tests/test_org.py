import pytest
from conftest import NEVER, ORG, WORKERS, bosses, serving

from swarm import board
from swarm.config import ConfigError, load
from swarm.controller import Controller
from swarm.db import DB
from swarm.metrics import compute


def test_hierarchy_delegates_down_reports_up_and_limits_who_talks(make):
    cfg, db, ctl = make(NEVER + ORG)
    assert bosses(db) == {
        "director": "", "lead1": "director", "lead2": "director",
        "w1": "lead1", "w2": "lead2", "w3": "lead1", "w4": "lead2",
    }  # fmt: skip
    kickoff = ctl._kickoff(ctl.specs["lead1"], False)
    assert "you report to director" in kickoff and "You manage: w1, w3" in kickoff
    assert "swarm assign <id> <agent>" in kickoff and "#team-director, #team-lead1, #merges" in kickoff
    assert "your manager assigns them" in ctl._kickoff(ctl.specs["w1"], False)
    # An agent that only gets assigned work does not spend a turn before it has any.
    assert ctl._next_prompt(ctl.specs["w1"], db.agent("w1")) is None
    assert ctl._next_prompt(ctl.specs["director"], db.agent("director"))[2] == "kickoff"
    assert ctl.mq._reviewers("w1") == ["lead1"] and ctl.mq._reviewers("director") != []
    with serving(cfg, db, ctl) as (call, _):

        def told(agent):
            return [m["body"] for m in board.inbox(db, agent)]

        # Work goes down the chain of command, one level at a time.
        assert call("director", "POST", "/api/tasks", {"title": "the guide"}) == (200, {"id": 1})
        assert "assigns your tasks" in call("w1", "POST", "/api/tasks/1/claim")[1]["detail"]
        assert call("director", "POST", "/api/tasks/1/assign", {"to": "w1"}) == (
            400,
            {"detail": "you can assign tasks to: lead1, lead2"},
        )
        assert call("director", "POST", "/api/tasks/1/assign", {"to": "lead1"})[0] == 200
        assert "director assigned you task #1: the guide" in told("lead1")[-1]
        call("lead1", "POST", "/api/tasks", {"title": "page one", "body": "about Mars", "parent": 1})
        assert call("lead1", "POST", "/api/tasks/2/assign", {"to": "w3"})[0] == 200
        assert told("w3")[-1] == "lead1 assigned you task #2: page one\nabout Mars"
        # Results come back up it.
        assert call("w3", "POST", "/api/tasks/2/done", {"result": "pages/mars.md"})[0] == 200
        assert told("lead1")[-1] == "Task #2 (page one) was finished by w3. Result: pages/mars.md"
        call("lead1", "POST", "/api/tasks/1/done", {"result": "one page"})
        assert told("director")[-1] == "Task #1 (the guide) was finished by lead1. Result: one page"
        # Talking stays inside the team.
        assert (
            "only message: lead1, w3"
            in call("w1", "POST", "/api/dm", {"to": "w2", "body": "hi"})[1]["detail"]
        )
        assert call("w1", "POST", "/api/dm", {"to": "lead1", "body": "free for work"})[0] == 200
        post = {"channel": "general", "body": "hello @w2"}
        assert call("w1", "POST", "/api/messages", post) == (
            400,
            {"detail": "you can only post in: #team-lead1"},
        )
        assert call("w1", "POST", "/api/messages", {**post, "channel": "team-lead1"})[0] == 200
        assert not any("hello" in body for body in told("w2"))  # a mention does not cross the team line
        assert call("w1", "GET", "/api/messages?channel=general")[0] == 403
        assert call("w1", "GET", "/api/messages?channel=merges")[0] == 200
        assert call("lead1", "POST", "/api/messages", {**post, "channel": "team-director"})[0] == 200
        assert call("human", "GET", "/api/org")[1]["directions"] == {
            "up": 1,
            "down": 0,
            "lateral": 0,
            "cross": 2,
        }
        # The operator reorganises a live run; agents cannot unless the run lets them.
        assert "is fixed" in call("w1", "POST", "/api/org/boss", {"boss": "lead2"})[1]["detail"]
        assert call("human", "POST", "/api/org/boss", {"agent": "w1", "boss": "lead2"})[0] == 200
        assert "w1 now reports to you" in told("lead2")[-1]
        assert (
            "a loop"
            in call("human", "POST", "/api/org/boss", {"agent": "director", "boss": "w1"})[1]["detail"]
        )
        assert call("human", "POST", "/api/agents/lead2/retire")[0] == 200
        assert bosses(db)["w1"] == bosses(db)["w2"] == "director"
        shape = call("human", "GET", "/api/org")[1]
        assert shape["depth"] == 3
        assert {"src": "lead1", "dst": "w3", "n": 1, "done": 1} in shape["handed"]
        assert [c["agent"] for c in shape["changes"]] == ["w4", "w2", "w1", "w1"]
    s = compute(db)["summary"]  # after the retirement: director and the retired lead, their four reports, w3
    assert (s["org_depth"], s["managers"], s["tasks_assigned"], s["tasks_with_result"]) == (3, 2, 2, 2)
    assert s["talk_lateral_share"] == 1 and [row["agents"] for row in compute(db)["per_level"]] == [2, 4, 1]


def test_one_config_gives_flat_and_tall_organisations(make, tmp_path):
    make(NEVER + ORG)
    for n, (overrides, expect) in enumerate([
        ({"agents.lead.count": 0}, {"director": "", "w1": "director", "w4": "director"}),
        ({"agents.lead.count": 0, "agents.director.count": 0}, {"w1": "", "w4": ""}),
    ]):  # fmt: skip
        cfg = load(tmp_path / "swarm.toml", {**overrides, "run.name": f"v{n}"})
        cfg.data_dir.mkdir(parents=True)
        db = DB(cfg.data_dir / "swarm.db")
        Controller(cfg, db).setup()
        assert {k: v for k, v in bosses(db).items() if k in expect} == expect
    with pytest.raises(ConfigError, match="reporting lines go round in a loop"):
        load(tmp_path / "swarm.toml", {"agents.director.reports_to": "w"})
    with pytest.raises(ConfigError, match=r"\[org\] comms"):
        load(tmp_path / "swarm.toml", {"org.comms": "shouting"})


def test_agents_reshape_the_organisation_and_hire(make):
    cfg, db, ctl = make(
        NEVER
        + '[org]\nself_organize = true\nhire = true\nmax_agents = 4\nassign = "subtree"\n'
        + WORKERS.format(n=3)
    )
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/org/boss", {"boss": "w2"})[0] == 200
        assert "a loop" in call("w2", "POST", "/api/org/boss", {"boss": "w1"})[1]["detail"]
        assert call("w1", "POST", "/api/hire", {"template": "w"}) == (200, {"added": ["w4"]})
        assert "capped at 4" in call("w1", "POST", "/api/hire", {"template": "w"})[1]["detail"]
        assert bosses(db) == {"w1": "w2", "w2": "", "w3": "", "w4": "w1"}
        call("human", "POST", "/api/tasks", {"title": "t"})
        assert call("w2", "POST", "/api/tasks/1/assign", {"to": "w4"})[0] == 200  # two levels down
        assert call("w1", "POST", "/api/org/boss", {"boss": "none"})[0] == 200
    assert bosses(db)["w1"] == "" and compute(db)["summary"]["org_changes"] == 3
