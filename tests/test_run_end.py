"""A run with a goal does not finish while work can be done, and says why when it finishes without it."""

import time

from conftest import HEAD

from swarm import mods

TWO = (
    HEAD.replace("quiescent", "tasks_done")
    + """
[limits]
max_turns = 5
[[agents]]
name = "a"
harness = "command"
command = "true"
[[agents]]
name = "b"
harness = "command"
command = "true"
"""
)


def ended(ctl, goal="tasks_done") -> str:
    """What the stop rule says after the swarm has been quiet for hours."""
    ctl.idle_seconds = lambda: 9999.0
    return mods.stop_when.get(goal)(ctl)


def add_task(db, title="work", **cols) -> int:
    ids = db.x("INSERT INTO tasks(title) VALUES(?)", title)
    for k, v in cols.items():
        db.x(f"UPDATE tasks SET {k}=? WHERE id=?", v, ids[0])
    return ids[0]


def started(db, name):
    db.x("UPDATE agents SET turns=1, session_id='s' WHERE name=?", name)


def exhaust(db, name, note="turn budget used (5)"):
    db.x("UPDATE agents SET state='exhausted', note=? WHERE name=?", note, name)


def test_an_idle_agent_is_woken_for_open_work_instead_of_the_run_finishing(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    started(db, "b")
    add_task(db)
    ctl.offered = {"a": {1}, "b": {1}}  # both were offered it and did not take it
    assert ended(ctl) == ""
    assert ctl.offered == {}  # the next look at the task counts as an offer
    ctl._tasks_at = 0
    assert "#1 work" in ctl._next_prompt(ctl.specs["a"], db.agent("a"))[0]


def test_an_agent_not_taking_the_work_is_woken_a_few_times_and_then_the_task_is_stuck(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    exhaust(db, "b")
    add_task(db)
    reasons = [ended(ctl) for _ in range(5)]
    assert reasons[:3] == ["", "", ""]
    assert reasons[3] == "stuck: tasks 1 have no one who can close them"


def test_a_failure_that_may_clear_holds_the_run_open(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    add_task(db)
    ctl.not_before["a"] = time.time() + 600  # a rate limit or an outage
    assert ended(ctl) == ""
    ctl.not_before.clear()
    ctl.retry.add("a")  # a failed turn waiting to be retried
    assert ended(ctl) == ""


def test_a_parent_task_whose_owner_is_gone_is_closed_when_its_subtasks_are_done(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    exhaust(db, "a")
    exhaust(db, "b")
    parent = add_task(db, "parent", status="claimed", owner="a")
    add_task(db, "part", parent=parent, status="done")
    assert ended(ctl) == ""
    assert db.one("SELECT status FROM tasks WHERE id=?", parent)["status"] == "done"
    assert ended(ctl) == "tasks_done"


def test_out_of_budget_and_out_of_time_name_the_cause(make):
    _, db, ctl = make(TWO)
    add_task(db)
    exhaust(db, "a")
    exhaust(db, "b")
    assert ended(ctl) == "out of budget"
    exhaust(db, "b", "run time limit reached")
    assert ended(ctl) == "out of time"


def test_a_run_finished_without_its_goal_tells_the_operator(make):
    from swarm import runend

    _, db, ctl = make(TWO)
    runend.announce(ctl, "tasks_done")
    assert db.val("SELECT COUNT(*) FROM messages WHERE kind='blocker'") == 0
    runend.announce(ctl, "stuck: tasks 21, 27 have no one who can close them")
    m = db.one("SELECT * FROM messages WHERE kind='blocker'")
    assert "@human" in m["body"] and "stuck: tasks 21, 27" in m["body"]


def test_a_verified_run_with_every_task_done_but_no_pass_is_unverified(make):
    _, db, ctl = make(
        TWO.replace("tasks_done", "verified").replace(
            'harness = "command"', 'can_verify = true\nharness = "command"', 1
        )
    )
    add_task(db, status="done")
    assert ended(ctl, "verified") == "unverified"
