import pytest
from conftest import NEVER, TEAM

from swarm import protocols
from swarm.metrics import records


def test_a_voter_who_leaves_or_runs_out_is_not_waited_for(make):
    cfg, db, ctl = make(NEVER + TEAM)
    first = protocols.open_decision(db, cfg, "boss", "Tabs?", ["tabs", "spaces"], rounds=1)
    for agent in ("boss", "w1"):
        assert protocols.vote(db, cfg, agent, first, 1, "") == "open"
    ctl.retire("w3", "boss", "gone")  # w2 has not voted yet
    assert db.one("SELECT status FROM decisions WHERE id=?", first)["status"] == "open"
    ctl.retire("w2", "boss", "gone")  # nobody is left to wait for: it closes at once, no tick
    assert db.one("SELECT status, outcome FROM decisions WHERE id=?", first) == {
        "status": "decided",
        "outcome": 1,
    }

    second = protocols.open_decision(db, cfg, "boss", "Spaces?", ["yes", "no"], rounds=1)
    protocols.vote(db, cfg, "boss", second, 2, "")
    protocols.vote(db, cfg, "w1", second, 2, "")
    assert db.one("SELECT status FROM decisions WHERE id=?", second)["status"] == "decided"
    # a voter that runs out of turns is dropped the same way
    db.x("UPDATE agents SET hold='' WHERE name IN ('w2', 'w3')")  # as if still here, for the next decision
    third = protocols.open_decision(db, cfg, "boss", "Wrap?", ["yes", "no"], rounds=1)
    for agent in ("boss", "w1", "w2"):
        protocols.vote(db, cfg, agent, third, 1, "")
    db.x("UPDATE agents SET state='exhausted' WHERE name='w3'")
    protocols.recount(db)
    assert db.one("SELECT status FROM decisions WHERE id=?", third)["status"] == "decided"


def test_voters_add_options_in_the_first_round_of_an_open_decision(make):
    cfg, db, ctl = make(NEVER + TEAM)
    with pytest.raises(ValueError, match="2 to 8 different options"):
        protocols.open_decision(db, cfg, "boss", "Closed?", [])
    with pytest.raises(ValueError, match="2 to 6 rounds"):
        protocols.open_decision(db, cfg, "boss", "Which?", [], rounds=1, free=True)
    d = protocols.open_decision(db, cfg, "boss", "What should we name it?", ["swarm"], free=True)
    assert "--add" in ctl.db.q("SELECT body FROM messages ORDER BY id DESC LIMIT 1")[0]["body"]
    assert protocols.view(db)[0]["rounds"] == 2  # a round to collect options, one to choose
    protocols.vote(db, cfg, "boss", d, 0, "short", add="hive")
    protocols.vote(db, cfg, "w1", d, 0, "same", add="HIVE")  # an equal option is the same option
    protocols.vote(db, cfg, "w2", d, 1, "plain")
    protocols.vote(db, cfg, "w3", d, 0, "friendly", add="colony")
    got = protocols.view(db)[0]
    assert got["options"] == ["swarm", "hive", "colony"] and got["round"] == 2
    assert [b["choice"] for b in got["ballots"] if b["round"] == 1] == [2, 2, 1, 3]
    from swarm import board

    assert "w3 chose 3: friendly" in board.inbox(db, "w1")[-1]["body"]
    with pytest.raises(ValueError, match="first round"):
        protocols.vote(db, cfg, "w1", d, 0, "", add="nest")
    for agent in ("boss", "w1", "w2", "w3"):
        protocols.vote(db, cfg, agent, d, 2, "")
    assert protocols.view(db)[0]["outcome"] == 2
    closed = protocols.open_decision(db, cfg, "boss", "Fixed?", ["a", "b"])
    with pytest.raises(ValueError, match="first round of an open"):
        protocols.vote(db, cfg, "w1", closed, 0, "", add="c")


def _won(db, agent, task, bid, used):
    """An auctioned task `agent` won with `bid` turns and finished after `used` turns."""
    db.x("INSERT INTO tasks(id, title, status, owner, assigned_by, claimed, done) VALUES(?,?,?,?,?,?,?)",
         task, f"t{task}", "done", agent, "auction", 100.0, 200.0)  # fmt: skip
    db.x("INSERT INTO bids(task, agent, turns, why, ts) VALUES(?,?,?,?,?)", task, agent, bid, "", 1.0)
    for i in range(used):
        db.x(
            "INSERT INTO turns(agent, turn, started, ended, ok) VALUES(?,?,?,?,1)",
            agent,
            i,
            110.0 + i,
            111.0 + i,
        )


def test_a_bid_is_weighed_by_how_far_the_agent_overran_its_bids(make):
    cfg, db, _ = make(NEVER + '[org]\nclaim = "auction"\nuse_records = true\n' + TEAM)
    _won(db, "w1", 1, bid=2, used=6)
    _won(db, "w2", 2, bid=4, used=4)
    ratio = {r["name"]: r["bid_ratio"] for r in records(db)}
    assert (ratio["w1"], ratio["w2"], ratio["w3"]) == (3.0, 1.0, None)
    bids = [{"agent": "w1", "turns": 2, "ts": 1}, {"agent": "w2", "turns": 4, "ts": 2}]
    auction = protocols.Auction()
    assert auction.winner(bids, {})["agent"] == "w1"  # taken at its word
    assert auction.winner(bids, {}, ratio={"w1": 3.0, "w2": 1.0})["agent"] == "w2"
    # An open task is awarded with the ratios when the run uses records.
    db.x("INSERT INTO tasks(id, title) VALUES(9, 'open')")
    for agent, turns in (("w1", 2), ("w2", 4), ("w3", 40), ("boss", 40)):
        protocols.bid(db, cfg, agent, 9, turns, "")
    db.x("UPDATE bids SET ts=0 WHERE task=9")
    protocols.tick(db, cfg)
    assert db.one("SELECT owner FROM tasks WHERE id=9")["owner"] == "w2"
