"""How a turn ends is decided once: a turn that cannot start, one stopped with the run, and one that
reaches the run's time limit each end the way the operator would expect."""

import asyncio
import shutil
import time

from conftest import HEAD, NEVER, run_to_finish, serving, wait_for

ONE = '[[agents]]\nname = "a"\nharness = "command"\ncommand = "{command}"\n'


def test_a_turn_that_cannot_start_is_a_failure_with_a_turn_row_and_an_incident(make):
    cfg, db, ctl = make(NEVER + ONE.format(command="cat >/dev/null"))
    shutil.rmtree(cfg.worktree("a"))
    db.x("UPDATE agents SET failures=2 WHERE name='a'")  # the third failure in a row pauses it
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["hold"] == "paused", 30)
    a = db.agent("a")
    assert a["held_by"] == "failure" and a["state"] == "idle" and "could not start" in a["note"]
    turn = db.one("SELECT * FROM turns")
    assert turn["ok"] == 0 and "could not start" in turn["error"]
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule='spawn' AND agent='a'") == 1


def test_a_turn_ends_at_the_run_time_limit_even_when_it_reports_nothing(make):
    cfg, db, ctl = make(
        HEAD + "[limits]\nmax_run_minutes = 0.25\n"
        + ONE.format(command="cat >/dev/null; for i in $(seq 90); do echo working; sleep 1; done")
    )  # fmt: skip
    db.set_meta("started_at", str(time.time()))  # the 15 s count from here, however slow setup was
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM turns") == 1, 80)
    started = float(db.meta("started_at"))
    turn = db.one("SELECT * FROM turns")
    assert turn["ended"] - started < 40 and turn["error"] == "run time limit reached"
    assert db.agent("a")["failures"] == 0  # it is no failure of the agent


def test_a_turn_cut_off_by_stopping_the_run_is_recorded_as_stopped(make):
    _, db, ctl = make(NEVER + ONE.format(command="cat >/dev/null; sleep 60"))

    async def go():
        await ctl.start()
        for _ in range(200):
            if db.agent("a")["state"] == "running" and ctl.runtime["a"].proc:
                break
            await asyncio.sleep(0.05)
        await ctl.stop()

    asyncio.run(go())
    turn = db.one("SELECT * FROM turns")
    assert turn["ok"] == 0 and turn["error"] == "stopped with the run" and turn["ended"] < time.time()
    assert db.agent("a")["state"] == "idle" and db.agent("a")["turns"] == 1


def test_a_run_is_not_quiet_while_a_turn_is_still_being_prepared(make):
    cfg, db, ctl = make(
        HEAD.replace("quiet_seconds = 3", "quiet_seconds = 1")
        + "[limits]\nmax_turns = 1\n"
        + ONE.format(command="cat >/dev/null")
    )
    prepare = ctl._command

    async def slow(*args):  # a git view that takes a while to bring up to date, as under load
        await asyncio.sleep(4)
        return await prepare(*args)

    ctl._command = slow
    run_to_finish(cfg, db, ctl)
    assert db.val("SELECT COUNT(*) FROM turns WHERE ok=1") == 1
