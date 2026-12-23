"""A run with a goal does not finish while work can be done, and says why when it finishes without it."""

import time

from conftest import HEAD, run_to_finish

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
    for name in "ab":  # both were offered it and did not take it
        ctl.runtime[name].offered = frozenset({1})
    ctl._tasks_at = 0
    assert ctl._next_prompt(ctl.specs["a"], db.agent("a")) is None
    assert ended(ctl) == ""
    ctl._tasks_at = 0  # woken: the next look at the task counts as an offer
    assert "#1 work" in ctl._next_prompt(ctl.specs["a"], db.agent("a"))[0]


def test_an_agent_not_taking_the_work_is_woken_a_few_times_and_then_the_task_is_stuck(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    exhaust(db, "b")
    add_task(db)
    reasons = [ended(ctl) for _ in range(5)]
    assert reasons[:3] == ["", "", ""]
    assert reasons[3] == "stuck: a did not take tasks 1, offered 3 times"


def test_a_failure_that_may_clear_holds_the_run_open(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    add_task(db)
    db.x("UPDATE agents SET not_before=? WHERE name='a'", time.time() + 600)  # a rate limit or an outage
    assert ended(ctl) == ""
    db.x("UPDATE agents SET not_before=0, retry=1 WHERE name='a'")  # a failed turn waiting to be retried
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


def served(make, limits: str, tasks: int = 1):
    """A run of two scripted agents that do nothing, served until the run loop ends it."""
    cfg, db, ctl = make(
        TWO.replace("quiet_seconds = 3", "quiet_seconds = 1").replace("max_turns = 5", limits)
    )
    for i in range(tasks):
        add_task(db, f"work {i}")
    run_to_finish(cfg, db, ctl)
    return db


def blockers(db) -> list[str]:
    return [m["body"] for m in db.q("SELECT body FROM messages WHERE kind='blocker' AND channel='general'")]


def test_a_run_whose_agents_spend_their_turns_ends_out_of_budget_and_says_so(make):
    db = served(make, "max_turns = 1")
    assert db.meta("finish_reason") == "out of budget"
    assert any("@human" in b and "out of budget" in b for b in blockers(db))


def test_a_run_with_agents_that_never_take_the_work_ends_stuck_and_says_so(make):
    db = served(make, "max_turns = 50")
    reason = db.meta("finish_reason")
    assert reason == "stuck: a, b did not take tasks 1, offered 3 times"
    assert any("@human" in b and reason in b for b in blockers(db))


def test_wake_counts_start_again_when_the_open_tasks_change(make):
    _, db, ctl = make(TWO)
    started(db, "a")
    exhaust(db, "b")
    first = add_task(db)
    assert [ended(ctl) for _ in range(3)] == ["", "", ""]
    db.x("UPDATE tasks SET status='done' WHERE id=?", first)
    add_task(db, "more")
    assert [ended(ctl) for _ in range(3)] == ["", "", ""]  # woken again for the new task
    assert ended(ctl) == "stuck: a did not take tasks 2, offered 3 times"
