import pytest
from conftest import serving
from test_swarm import HEAD, WORKERS

from swarm import board


def test_a_mod_can_register_a_kind_that_waits_for_an_answer(make):
    mod = "from swarm import mods\n\nmods.kind('approval', ask=True, escalate=True)(None)\nmods.kind('note')(None)\n"
    _, db, _ = make(
        HEAD.replace("[run]", '[run]\nmods = ["{dir}/asks.py"]') + WORKERS.format(n=2), {"asks.py": mod}
    )
    assert "approval" in board.ask_kinds(db) and "note" not in board.ask_kinds(db)
    with pytest.raises(board.BoardError, match="needs someone to answer"):
        board.post(db, "w1", "general", "may I?", kind="approval")
    one = board.post(db, "w1", "general", "@w2 may I drop the table?", kind="approval")
    two = board.post(db, "w1", "general", "@w2 may I drop the index?", kind="approval")
    board.post(db, "w1", "general", "@w2 fyi", kind="note")
    assert f"approval: answer with `swarm reply {one}`" in board.render(board.inbox(db, "w2")[0])
    assert [m["id"] for m in board.asks(db, of="w2")] == [one, two]
    assert "may I drop the table" in board.digest(db, None, 60).split("Waiting for an answer")[1]
    board.post(db, "w2", "general", "yes", thread=one)  # a reply answers it
    assert db.one("SELECT answered_by FROM messages WHERE id=?", one) == {"answered_by": "w2"}
    board.resolve(db, "w1", two)  # the asker withdraws it
    assert board.asks(db) == []
    third = board.post(db, "w1", "general", "@w2 and the view?", kind="approval")
    db.x("UPDATE messages SET ts=ts-1000 WHERE id=?", third)
    board.escalate(db, 15)  # escalated like a blocker
    assert db.val("SELECT escalated IS NOT NULL FROM messages WHERE id=?", third)
    with pytest.raises(board.BoardError, match="is not an ask"):
        board.resolve(db, "w1", board.post(db, "w1", "general", "hi", kind="note"))


def test_the_api_says_which_messages_are_asks(make):
    mod = "from swarm import mods\n\nmods.kind('sign-off', ask=True)(None)\n"
    cfg, db, ctl = make(
        HEAD.replace("[run]", '[run]\nmods = ["{dir}/askflag.py"]') + WORKERS.format(n=2), {"askflag.py": mod}
    )
    board.post(db, "w1", "general", "@w2 may I?", kind="sign-off")
    board.post(db, "w1", "general", "plain")
    with serving(cfg, db, ctl) as (call, _):
        got = call("w2", "GET", "/api/messages?channel=general")[1]
        assert [(m["kind"], m["ask"]) for m in got] == [("sign-off", True), ("", False)]
        assert call("w2", "GET", "/api/asks")[1]["waiting_on_you"][0]["ask"] is True
