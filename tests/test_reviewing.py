"""A review goes to someone who can do it, and a run does not wait for one that cannot come."""

from conftest import HEAD, WORKERS, commit

from swarm import mods, reviewing

FOUR = HEAD.replace("quiescent", "tasks_done") + "[merge]\nrequired_reviews = 1\n" + WORKERS.format(n=4)


def submitted(cfg, db, ctl) -> str:
    """The agent asked to review a new submission of w1's."""
    db.x("INSERT INTO tasks(title, status, owner, claimed) VALUES('t', 'claimed', 'w1', 1)")
    commit(cfg, "w1", "a.txt", "x\n")
    ctl.mq.submit("w1", "a", 1)
    return asked(db)


def asked(db) -> str:
    return db.val("SELECT reviewers FROM submissions").strip(",")


def exhaust(db, *names: str) -> None:
    for name in names:
        db.x("UPDATE agents SET state='exhausted', note='run time limit reached' WHERE name=?", name)


def ended(ctl) -> str:
    ctl.idle_seconds = lambda: 9999.0
    return mods.stop_when.get("tasks_done")(ctl)


def test_a_free_agent_is_asked_before_a_busy_or_spent_one(make):
    cfg, db, ctl = make(FOUR)
    db.x("UPDATE agents SET state='running' WHERE name='w2'")
    exhaust(db, "w3")
    assert submitted(cfg, db, ctl) == "w4"
    assert all(
        reviewing.ready(db, order) == ["w4", "w2", "w3"] for order in (["w2", "w3", "w4"], ["w3", "w4", "w2"])
    )


def test_a_review_moves_on_from_a_spent_reviewer(make):
    cfg, db, ctl = make(FOUR)
    first = submitted(cfg, db, ctl)
    reviewing.reassign(ctl)
    assert asked(db) == first  # it can still answer
    exhaust(db, first)
    reviewing.reassign(ctl)
    second = asked(db)
    assert second not in (first, "w1")
    ctl.mq.review(second, 1, True, "read it")
    assert db.val("SELECT status FROM submissions") == "queued"


def test_a_run_whose_agents_are_all_spent_ends_though_a_review_waits(make):
    cfg, db, ctl = make(FOUR)
    last = submitted(cfg, db, ctl)
    exhaust(db, *({"w1", "w2", "w3", "w4"} - {last}))
    assert "waits for a review" in ended(ctl)  # it could still do it, and in all this time did not
    exhaust(db, last)
    reviewing.reassign(ctl)
    db.x("UPDATE submissions SET status='awaiting_approval'")
    assert ended(ctl) == ""  # the operator's to decide
    db.x("UPDATE submissions SET status='in_review'")
    assert ended(ctl) == "out of time"
