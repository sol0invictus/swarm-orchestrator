from conftest import NEVER, serving

from swarm import hub, metrics

TWO = """
[[agents]]
name = "a"
harness = "command"
command = "true"
[[agents]]
name = "b"
harness = "command"
command = "true"
"""


def test_a_retired_agents_spend_stays_in_every_total(make):
    cfg, db, ctl = make(NEVER + TWO)
    db.x("UPDATE agents SET turns=3, tokens_in=100, tokens_out=10, usd=1.5 WHERE name='a'")
    db.x("UPDATE agents SET turns=2, tokens_in=50, tokens_out=5, usd=0.25 WHERE name='b'")
    ctl.retire("b", "human", "no longer needed")
    want = {
        "agents": 2,
        "active": 1,
        "turns": 5,
        "tokens_in": 150,
        "tokens_out": 15,
        "tokens": 165,
        "usd": 1.75,
        "usd_estimated": 0,
    }
    assert db.totals() == want

    summary = metrics.compute(db)["summary"]
    assert (summary["agents"], summary["agents_active"], summary["usd"], summary["tokens_in"]) == (
        2,
        1,
        1.75,
        150,
    )
    listed = hub._summary(cfg.data_dir)
    assert {k: listed[k] for k in ("agents", "agents_ever", "turns", "tokens", "usd")} == {
        "agents": 1, "agents_ever": 2, "turns": 5, "tokens": 165, "usd": 1.75,
    }  # fmt: skip

    ctl.sample()
    assert db.one("SELECT agents, turns, usd FROM samples") == {"agents": 1, "turns": 5, "usd": 1.75}

    with serving(cfg, db, ctl) as (call, _):
        state = call("human", "GET", "/api/state")[1]
        assert state["totals"] == want and [a["name"] for a in state["agents"]] == ["a"]
        left = state["departed"]
        assert [(d["name"], d["usd"], d["note"]) for d in left] == [("b", 0.25, "no longer needed")]
        assert call("human", "GET", "/api/overview")[1]["lanes"][0]["turns"] == 5


def test_a_run_over_its_cost_limit_counts_agents_that_left(make):
    cfg, db, ctl = make(NEVER + TWO)
    cfg.limits.max_run_usd = 1.0
    db.x("UPDATE agents SET usd=0.9 WHERE name='b'")
    ctl.retire("b", "human", "gone")
    assert db.totals()["usd"] == 0.9
    db.x("UPDATE agents SET usd=0.2 WHERE name='a'")
    assert ctl._exhausted(db.agent("a")) == "run cost limit reached"
