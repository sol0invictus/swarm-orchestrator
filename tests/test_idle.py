"""An idle agent that could take an open task is woken once for it, and `status` says when it was not."""

from conftest import NEVER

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


def started(db, name, claimed=0):
    """The agent has had its first turn and holds that many tasks."""
    db.x("UPDATE agents SET turns=1, session_id='s' WHERE name=?", name)
    for i in range(claimed):
        db.x("INSERT INTO tasks(title, status, owner) VALUES(?, 'claimed', ?)", f"mine{i}", name)


def add_task(db, title="work") -> int:
    return db.x("INSERT INTO tasks(title) VALUES(?)", title)[0]


def wake(ctl, name):
    """The turn the agent is due now, started as the turn loop would start it."""
    ctl._tasks_at = 0  # the task view is cached for a second
    offer = ctl._next_prompt(ctl.specs[name], ctl.db.agent(name))
    if offer:
        ctl._offered(name, offer)
    return offer


def test_an_idle_agent_is_woken_once_for_each_open_task(make):
    _, db, ctl = make(NEVER + TWO)
    started(db, "a")
    assert wake(ctl, "a") is None
    add_task(db, "first")
    assert "#1 first" in wake(ctl, "a")[0]
    assert wake(ctl, "a") is None  # offered once; nothing new
    add_task(db, "second")
    assert "#2 second" in wake(ctl, "a")[0]
    assert ctl.idle_with_work() == ["a"]  # it did not take them: the operator is told


def test_tasks_hidden_from_a_busy_agent_wake_it_when_it_becomes_free(make):
    _, db, ctl = make(NEVER + TWO)
    started(db, "a", claimed=1)
    add_task(db, "extra")
    assert (
        "extra" not in wake(ctl, "a")[0] and ctl.idle_with_work() == []
    )  # it holds a task: not offered, not idle
    db.x("UPDATE tasks SET status='done' WHERE owner='a'")
    assert "#2 extra" in wake(ctl, "a")[0]  # it was never offered #2, so it is now


def test_an_agent_at_max_claimed_tasks_is_not_woken_or_listed(make):
    _, db, ctl = make(NEVER + "[limits]\nmax_claimed_tasks = 1\n" + TWO)
    started(db, "a", claimed=1)
    started(db, "b")
    add_task(db, "extra")
    assert "extra" not in wake(ctl, "a")[0]  # a nudge for its own task, with no offer
    assert ctl.idle_with_work() == ["b"]
