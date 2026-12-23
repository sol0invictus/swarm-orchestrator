"""Why an agent is held, its failure streak and its back-off live on its row: they mean the same after
a restart, a resume clears them, and only agents that can still work hold a run open for them."""

import time

from conftest import HEAD, NEVER, serving, wait_for

from swarm import mods
from swarm.controller import Controller

ONE = (
    HEAD.replace("quiescent", "tasks_done")
    + '[[agents]]\nname = "a"\nharness = "command"\ncommand = "true"\n'
)


def quiet_for_hours(ctl) -> str:
    ctl.idle_seconds = lambda: 9999.0
    return mods.stop_when.get("tasks_done")(ctl)


def with_open_task(make):
    cfg, db, ctl = make(ONE)
    db.x("UPDATE agents SET turns=1, session_id='s' WHERE name='a'")
    db.x("INSERT INTO tasks(title) VALUES('work')")
    return cfg, db, ctl


def failure_paused(db) -> None:
    db.x(
        "UPDATE agents SET hold='paused', held_by='failure', failures=3, retry=1, state='idle' WHERE name='a'"
    )


def test_an_agent_paused_by_failures_then_resumed_and_paused_by_the_operator_lets_the_run_end(make):
    _, db, ctl = with_open_task(make)
    failure_paused(db)
    assert quiet_for_hours(ctl) == ""  # held by a failure that may clear
    ctl.control("a", "resume")
    a = db.agent("a")
    assert (a["hold"], a["held_by"], a["failures"], a["not_before"]) == ("", "", 0, 0)
    ctl.control("a", "pause")  # later, for another reason
    assert db.agent("a")["held_by"] == "operator"
    assert quiet_for_hours(ctl).startswith("stuck")


def test_a_restarted_driver_sees_the_same_held_agents(make):
    cfg, db, ctl = with_open_task(make)
    failure_paused(db)
    before = quiet_for_hours(ctl)
    ctl.release()
    again = Controller(cfg, db)
    again.setup()
    assert before == quiet_for_hours(again) == ""
    again.release()


def test_a_retired_agents_back_off_does_not_hold_the_run_open(make):
    _, db, ctl = with_open_task(make)
    db.x("UPDATE agents SET not_before=?, retry=1 WHERE name='a'", time.time() + 6 * 3600)
    assert quiet_for_hours(ctl) == ""
    db.x("UPDATE agents SET hold='retired' WHERE name='a'")
    assert quiet_for_hours(ctl).startswith("stuck")


QUEUED = """
[limits]
max_parallel = 1
[[agents]]
name = "x"
harness = "command"
command = "cat >/dev/null; sleep 4"
[[agents]]
name = "y"
harness = "command"
command = "cat >/dev/null"
"""


def test_an_agent_paused_while_queued_for_a_slot_gets_its_offer_when_resumed(make):
    cfg, db, ctl = make(NEVER + QUEUED)
    db.x("UPDATE agents SET turns=1, session_id='s' WHERE name='y'")
    db.x("INSERT INTO tasks(title) VALUES('open work')")
    db.x("UPDATE agents SET hold='paused'")
    with serving(cfg, db, ctl):
        db.x("UPDATE agents SET hold='' WHERE name='x'")  # x takes the only slot first
        wait_for(lambda: db.agent("x")["state"] == "running", 30)
        db.x("UPDATE agents SET hold='' WHERE name='y'")
        wait_for(lambda: ctl.runtime["y"].busy, 10)  # y is queued with the task in its prompt
        ctl.control("y", "pause")
        wait_for(lambda: db.agent("x")["turns"] == 1, 30)
        time.sleep(1)
        assert db.agent("y")["turns"] == 1  # it did not run while paused
        ctl.control("y", "resume")
        wait_for(lambda: db.agent("y")["turns"] == 2, 30)
    assert "open work" in db.val("SELECT data FROM events WHERE agent='y' AND kind='prompt'")


def test_a_lowered_max_parallel_takes_effect_on_a_live_run(make):
    cfg, db, ctl = make(NEVER + QUEUED.replace("max_parallel = 1", "max_parallel = 8"))
    cfg.limits.max_parallel = 1  # what `swarm set limits.max_parallel=1` does
    db.x("UPDATE agents SET session_id='', turns=0")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT SUM(turns) FROM agents") >= 2, 40)
    first, second = db.q("SELECT started, ended FROM turns ORDER BY started LIMIT 2")
    assert second["started"] >= first["ended"] - 0.5  # one turn at a time


def test_a_raised_max_parallel_lets_queued_turns_start_at_once(make):
    cfg, db, ctl = make(NEVER + QUEUED.replace('null"', 'null; sleep 20"').replace("sleep 4", "sleep 20"))
    running = lambda: db.val("SELECT COUNT(*) FROM agents WHERE state='running'")
    with serving(cfg, db, ctl):
        wait_for(lambda: running() == 1, 30)
        time.sleep(1)
        assert running() == 1
        cfg.limits.max_parallel = 2
        wait_for(lambda: running() == 2, 30)
        assert running() == 2  # the first turn has not ended: the raise counted at once
