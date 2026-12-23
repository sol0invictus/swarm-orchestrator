from conftest import NEVER, serving

from swarm import board, org
from swarm.config import ConfigError, load
from swarm.metrics import compute

CMD = 'harness = "command"\ncommand = "true"\n'
MATRIX = (
    NEVER
    + f"""
[org]
claim = "assigned"
comms = "team"
review_by = "team"
[[agents]]
name = "lead"
lane = "build"
{CMD}
[[agents]]
name = "quality"
lane = "qa"
{CMD}
[[agents]]
name = "w"
count = 2
reports_to = "lead"
also_reports_to = ["quality"]
{CMD}
"""
)


def told(db, agent):
    return [m["body"] for m in board.inbox(db, agent)]


def test_dotted_line_is_team_assigns_in_its_lane_and_hears_results(make):
    cfg, db, ctl = make(MATRIX)
    t = org.tree(db)
    assert t["w1"] == "lead" and t.also == {"w1": {"quality"}, "w2": {"quality"}}
    # The primary line is untouched; the dotted one adds team.
    assert org.reports(t, "quality") == [] and org.reports(t, "lead") == ["w1", "w2"]
    assert org.team(t, "w1") == {"w2", "quality"} and org.team(t, "quality") == {
        "w1",
        "w2",
        "lead",
    }  # top-level agents are one team
    assert "team-quality" in org.channels(t, "w1", "team") and "team-quality" in org.channels(
        t, "quality", "team"
    )
    assert set(ctl.mq._reviewers("w1")) == {"w2", "quality"}
    kickoff = ctl._kickoff(ctl.specs["w1"], False)
    assert "dotted line, to quality" in kickoff and "Your teammates under the same manager: w2" in kickoff
    assert "dotted line you also work with: w1, w2" in ctl._kickoff(ctl.specs["quality"], False)
    with serving(cfg, db, ctl) as (call, _):
        call("human", "POST", "/api/tasks", {"title": "tests", "lane": "qa"})
        call("human", "POST", "/api/tasks", {"title": "build", "lane": "build"})
        # quality may assign only in its own lane, and only to its dotted reports.
        assert call("quality", "POST", "/api/tasks/1/assign", {"to": "w1"})[0] == 200
        assert (
            "you can assign tasks to: nobody"
            in call("quality", "POST", "/api/tasks/2/assign", {"to": "w1"})[1]["detail"]
        )
        assert call("quality", "POST", "/api/tasks/1/assign", {"to": "lead"})[0] == 400
        # The assigner is told once, not twice; a dotted-line manager who did not assign is told too.
        assert call("w1", "POST", "/api/tasks/1/done", {"result": "ok"})[0] == 200
        assert told(db, "quality")[-1] == "Task #1 (tests) was finished by w1. Result: ok"
        call("human", "POST", "/api/tasks", {"title": "more", "lane": "build"})
        call("lead", "POST", "/api/tasks/3/assign", {"to": "w2"})
        call("w2", "POST", "/api/tasks/3/done", {"result": "ok"})
        assert told(db, "quality")[-1].endswith("was finished by w2, your dotted-line report.")
        assert call("human", "GET", "/api/org")[1]["dotted"][0] == {"agent": "w1", "manager": "quality"}
        assert call("human", "GET", "/api/agents")[1][3]["also"] == "quality"
    assert compute(db)["summary"]["dotted_lines"] == 2


def test_team_mention_reaches_dotted_line(make):
    _, db, _ = make(MATRIX)
    board.post(db, "w1", "general", "@team hello")
    assert any("hello" in b for b in told(db, "quality")) and any("hello" in b for b in told(db, "w2"))
    assert not any("hello" in b for b in told(db, "lead"))


def test_no_dotted_line_behaves_as_before(make):
    _, db, _ = make(MATRIX.replace('also_reports_to = ["quality"]\n', ""))
    t = org.tree(db)
    assert t.also == {} and org.team(t, "w1") == {"w2"}
    assert compute(db)["summary"]["dotted_lines"] == 0


def test_also_reports_to_must_name_another_template(tmp_path):
    for bad in ('["nobody"]', '["w"]'):
        (tmp_path / "s.toml").write_text(
            f'[run]\nname = "t"\nrepo = "."\n[[agents]]\nname = "w"\n{CMD}also_reports_to = {bad}\n'
        )
        try:
            load(tmp_path / "s.toml", {})
        except ConfigError as e:
            assert "also_reports_to" in str(e)
        else:
            raise AssertionError("accepted")
