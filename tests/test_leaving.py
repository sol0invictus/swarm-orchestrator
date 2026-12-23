"""What an agent leaves when it goes (it retires, or runs out of budget): its tasks, the asks put to it
and the bids it made. Who can still act is judged when it matters, not copied when the ask was made."""

import pytest
from conftest import NEVER, WORKERS, endpoints

from swarm import board, protocols
from swarm.auth import Principal
from swarm.errors import SwarmError
from swarm.server import create_app


def answered(db, msg: int) -> bool:
    return db.val("SELECT answered FROM messages WHERE id=?", msg) is not None


def test_asks_put_to_an_agent_that_leaves_are_judged_over_those_still_here(make):
    _cfg, db, ctl = make(NEVER + WORKERS.format(n=5))
    split = board.post(db, "w1", "general", "@w2 @w3 shall we split the parser?", kind="proposal")
    rename = board.post(db, "w1", "general", "@w2 @w4 rename load()?", kind="proposal")
    where = board.post(db, "w1", "general", "@w3 where is the config read?", kind="question")
    held = board.post(db, "w1", "general", "@w5 can you look at #3?", kind="question")
    assert board.respond(db, "w2", rename, True) == "recorded (1 of 2 have accepted)"
    db.x("UPDATE agents SET hold='paused' WHERE name='w5'")  # held, not gone: it may answer later

    ctl.retire("w3", "human", "test")
    assert answered(db, where) and not answered(db, split) and not answered(db, held)
    withdrawn = board.inbox(db, "w1")[-1]
    assert withdrawn["thread"] == where and withdrawn["body"].startswith("Withdrawn: nobody this question")
    assert board.respond(db, "w2", split, True) == "accepted"

    db.x("UPDATE agents SET state='exhausted' WHERE name='w4'")  # out of budget: its turn loop recounts
    protocols.recount(db)
    told = [m["body"] for m in board.inbox(db, "w1")]
    assert answered(db, rename) and f"Proposal {rename} was accepted by w2." in told
    assert [m["id"] for m in board.asks(db, by="w1")] == [held]


def test_an_auction_goes_to_an_agent_that_can_still_work(make):
    cfg, db, _ = make(NEVER + WORKERS.format(n=3) + '[org]\nclaim = "auction"\nauction_seconds = 0\n')

    def task(*bids) -> int:
        t = db.x("INSERT INTO tasks(title, created) VALUES('t', 0)")[0]
        for agent, turns in bids:
            protocols.bid(db, cfg, agent, t, turns, "")
        return t

    cheap_but_spent, cheap_but_paused, only_spent = (
        task(("w1", 1), ("w3", 5)),
        task(("w2", 1), ("w3", 4)),
        task(("w1", 1)),
    )
    db.x("UPDATE agents SET state='exhausted' WHERE name='w1'")
    db.x("UPDATE agents SET hold='paused' WHERE name='w2'")
    protocols.tick(db, cfg)
    owners = {r["id"]: (r["status"], r["owner"]) for r in db.q("SELECT * FROM tasks")}
    assert owners == {
        cheap_but_spent: ("claimed", "w3"),
        cheap_but_paused: ("claimed", "w3"),
        only_spent: ("open", ""),
    }
    assert not protocols.pending(db)  # a bid nobody able made does not keep the run waiting


def test_an_owner_gives_a_task_back_and_one_out_of_budget_does_too(make):
    cfg, db, ctl = make(NEVER + WORKERS.format(n=3))
    ep = endpoints(create_app(cfg, db, ctl))
    assign, release = (
        ep[("POST", "/api/tasks/{task_id}/assign")],
        ep[("POST", "/api/tasks/{task_id}/release")],
    )
    first, second = (
        db.x("INSERT INTO tasks(title, created) VALUES(?, 0)", t)[0] for t in ("first", "second")
    )
    db.x("UPDATE agents SET boss='w3' WHERE name IN ('w1', 'w2')")
    assign(task_id=first, body={"to": "w1"}, me=Principal("w3"))
    assign(task_id=second, body={"to": "w2"}, me=Principal("w3"))
    with pytest.raises(ValueError, match="is w1's to give back"):
        release(task_id=first, me=Principal("w2"))
    assert release(task_id=first, me=Principal("w1")) == {"ok": True}
    assert db.one("SELECT status, owner, assigned_by FROM tasks WHERE id=?", first) == {
        "status": "open", "owner": "", "assigned_by": "",
    }  # fmt: skip
    assert board.inbox(db, "w3")[-1]["body"] == f"w1 gave task #{first} (first) back: it is open again."
    with pytest.raises(ValueError, match=f"task {first} is open"):
        release(task_id=first, me=Principal("w1"))

    db.x("UPDATE agents SET state='exhausted' WHERE name='w2'")
    protocols.recount(db)
    assert db.one("SELECT status, owner FROM tasks WHERE id=?", second) == {"status": "open", "owner": ""}


def test_a_retirement_that_fails_halfway_changes_nothing(make):
    _cfg, db, ctl = make(NEVER + WORKERS.format(n=2))
    db.x("UPDATE agents SET boss='w2' WHERE name='w1'")  # a loop, as two concurrent moves once could make
    db.x("UPDATE agents SET boss='w1' WHERE name='w2'")
    task = db.x("INSERT INTO tasks(title, status, owner, created) VALUES('held', 'claimed', 'w1', 0)")[0]
    with pytest.raises(SwarmError, match="loop"):
        ctl.retire("w1", "human", "test")
    assert db.agent("w1")["hold"] == "" and db.agent("w2")["boss"] == "w1"
    assert db.one("SELECT status, owner FROM tasks WHERE id=?", task) == {"status": "claimed", "owner": "w1"}
    assert not db.q("SELECT 1 FROM messages WHERE kind='handoff'")
