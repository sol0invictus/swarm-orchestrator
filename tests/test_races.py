"""Requests that each read, then write: of two at once, never both win and never one's write lost.
Each race runs a few hundred times, on threads behind a barrier (conftest.race), as the API's thread
pool runs concurrent requests on the one shared database connection."""

from collections import Counter
from functools import partial

from conftest import NEVER, WORKERS, endpoints, race

from swarm import board, memory, org, protocols
from swarm.auth import Principal
from swarm.controller import _act
from swarm.errors import SwarmError
from swarm.server import create_app

N = 200


def ok(results) -> int:
    return sum(isinstance(r, dict) and r.get("ok") for r in results)


def test_two_last_ballots_settle_a_decision_once_and_close_a_round_once(make):
    cfg, db, _ctl = make(NEVER + WORKERS.format(n=2))
    decided = Counter()
    db.emit = lambda event, **what: event == "decided" and decided.update([what["decision"]["id"]])
    for _ in range(N):
        d = protocols.open_decision(db, cfg, "w1", "q?", ["a", "b"], rule="majority", rounds=1)
        race(*(lambda d=d, w=w: protocols.vote(db, cfg, w, d, 1, "") for w in ("w1", "w2")))
        late = protocols.open_decision(db, cfg, "w1", "q?", ["a", "b"], rule="majority", rounds=1)
        protocols.vote(db, cfg, "w1", late, 1, "")  # the last ballot races the event loop's tick
        race(lambda d=late: protocols.vote(db, cfg, "w2", d, 1, ""), lambda: protocols.tick(db, cfg))
    assert len(decided) == 2 * N and set(decided.values()) == {1}
    assert (
        db.val("SELECT COUNT(*) FROM messages WHERE channel='dm:swarm:w1' AND body LIKE '%is settled%'")
        == 2 * N
    )
    for _ in range(N):  # a split first round of three goes on to round 2, announced once
        d = protocols.open_decision(db, cfg, "w1", "q?", ["a", "b"], rule="majority", rounds=3)
        race(
            lambda d=d: protocols.vote(db, cfg, "w1", d, 1, ""),
            lambda d=d: protocols.vote(db, cfg, "w2", d, 2, ""),
        )
        assert db.val("SELECT round FROM decisions WHERE id=?", d) == 2
        said = f"Decision #{d}, round 2 of 3%"
        assert db.val("SELECT COUNT(*) FROM messages WHERE channel='dm:swarm:w1' AND body LIKE ?", said) == 1


def test_options_added_at_once_are_all_kept_and_each_ballot_counts_for_its_own(make):
    cfg, db, _ctl = make(NEVER + WORKERS.format(n=3))
    for i in range(N):
        d = protocols.open_decision(db, cfg, "w1", f"q{i}?", [], rule="majority", rounds=2, free=True)
        race(
            *(
                lambda d=d, w=w: protocols.vote(db, cfg, w, d, 0, "", add=f"option of {w}")
                for w in ("w1", "w2")
            )
        )
        options = protocols._row(db, d)["options"]
        assert sorted(options) == ["option of w1", "option of w2"]
        assert {b["agent"]: options[b["choice"] - 1] for b in protocols.ballots(db, d, 1)} == {
            "w1": "option of w1", "w2": "option of w2",
        }  # fmt: skip
    d = protocols.open_decision(db, cfg, "w1", "same?", [], rule="majority", rounds=2, free=True)
    race(*(lambda w=w: protocols.vote(db, cfg, w, d, 0, "", add="Use SQLite") for w in ("w1", "w2", "w3")))
    assert protocols._row(db, d)["options"] == ["Use SQLite"]  # the same option, however it is cased, once


def test_a_voted_action_is_carried_out_once(make):
    _cfg, db, ctl = make(NEVER + '[org]\nfire = "vote"\n' + WORKERS.format(n=4))
    for target in ("w3", "w4"):
        d = ctl._put("w1", f"Retire {target}?", {"do": "fire", "agent": target, "why": "idle"})
        decision = {**protocols._row(db, d), "outcome": 1}
        assert race(partial(_act, ctl, decision), partial(_act, ctl, decision)) == [None, None]
        assert db.agent(target)["hold"] == "retired"
    assert db.val("SELECT COUNT(*) FROM messages WHERE body LIKE '%could not be done%'") == 0
    assert db.val("SELECT COUNT(*) FROM messages WHERE kind='handoff'") == 2


def test_a_claim_an_assign_and_a_close_of_one_task_never_both_win(make):
    cfg, db, ctl = make(
        NEVER
        + WORKERS.format(n=3)
        + 'reports_to = "lead"\n[[agents]]\nname = "lead"\nharness = "command"\ncommand = "true"\n'
    )
    ep = endpoints(create_app(cfg, db, ctl))
    claim, assign, done = (ep[("POST", f"/api/tasks/{{task_id}}/{a}")] for a in ("claim", "assign", "done"))
    w1, w2, lead, human = (Principal(n) for n in ("w1", "w2", "lead", "human"))

    def task() -> int:
        return db.x("INSERT INTO tasks(title, created) VALUES('t', 0)")[0]

    for _ in range(N):
        t = task()
        got = race(partial(claim, task_id=t, me=w1), partial(assign, task_id=t, body={"to": "w2"}, me=lead))
        winner = "w1" if isinstance(got[0], dict) else "w2"
        assert ok(got) == 1 and db.val("SELECT owner FROM tasks WHERE id=?", t) == winner
        assert db.val(
            "SELECT COUNT(*) FROM messages WHERE body LIKE ?", f"lead assigned you task #{t}:%"
        ) == (winner == "w2")
    for _ in range(N):
        t = task()
        assign(task_id=t, body={"to": "w1"}, me=human)
        got = race(
            partial(done, task_id=t, body={"result": "r"}, me=w1),
            partial(assign, task_id=t, body={"to": "w2"}, me=human),
        )
        row = db.one("SELECT status, owner, done FROM tasks WHERE id=?", t)
        assert ok(got) == 1 and (row["status"], bool(row["done"])) in (("done", True), ("claimed", False))
    for _ in range(N):
        t = task()
        assert ok(race(partial(claim, task_id=t, me=w1), partial(claim, task_id=t, me=w2))) == 1


def test_one_agent_claiming_two_tasks_at_once_stays_within_its_cap(make):
    cfg, db, ctl = make(NEVER + WORKERS.format(n=1) + "[limits]\nmax_claimed_tasks = 1\n")
    claim = endpoints(create_app(cfg, db, ctl))[("POST", "/api/tasks/{task_id}/claim")]
    for _ in range(N):
        a, b = (db.x("INSERT INTO tasks(title, created) VALUES('t', 0)")[0] for _ in range(2))
        race(partial(claim, task_id=a, me=Principal("w1")), partial(claim, task_id=b, me=Principal("w1")))
        assert db.val("SELECT COUNT(*) FROM tasks WHERE status='claimed' AND owner='w1'") == 1
        db.x("UPDATE tasks SET status='done' WHERE id IN (?, ?)", a, b)


def test_the_same_lesson_stored_at_once_is_stored_once_and_the_cap_holds(make):
    _cfg, db, _ctl = make(NEVER + WORKERS.format(n=2))
    for i in range(N):
        got = race(
            partial(memory.remember, db, "w1", f"lesson {i}"),
            partial(memory.remember, db, "w2", f"Lesson  {i} "),
        )
        assert got[0][0] == got[1][0] and sorted(new for _, new in got) == [False, True]
    assert db.val("SELECT COUNT(*) FROM lessons") == N
    cap = N + 1
    got = race(*(lambda w=w: memory.remember(db, w, f"new {w}", cap=cap) for w in ("w1", "w2", "w3")))
    assert (
        db.val("SELECT COUNT(*) FROM lessons") == cap
        and sum(isinstance(r, memory.RecallError) for r in got) == 2
    )


def test_the_last_two_acceptors_settle_a_proposal_once(make):
    _cfg, db, _ctl = make(NEVER + WORKERS.format(n=3))
    for i in range(N):
        p = board.post(db, "w1", "general", f"@w2 @w3 proposal {i}", kind="proposal")
        got = race(partial(board.respond, db, "w2", p, True), partial(board.respond, db, "w3", p, True))
        assert (
            "accepted" in got
            and db.val("SELECT COUNT(*) FROM messages WHERE thread=? AND author='swarm'", p) == 1
        )


def test_two_agents_picking_each_other_as_manager_make_no_loop(make):
    _cfg, db, ctl = make(NEVER + WORKERS.format(n=2) + "[org]\nself_organize = true\n")
    for _ in range(N):
        db.x("UPDATE agents SET boss=''")
        got = race(lambda: ctl.set_boss("w1", "w2", "w1"), lambda: ctl.set_boss("w2", "w1", "w2"))
        t = org.tree(db)
        assert not (t["w1"] == "w2" and t["w2"] == "w1")
        assert sum(isinstance(r, SwarmError) and "loop" in str(r) for r in got) == 1
