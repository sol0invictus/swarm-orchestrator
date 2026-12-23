"""A run waits for what it is waiting on, says what that is, and finishes cleanly when it finishes."""

import asyncio
import time

from conftest import HEAD, serving

from swarm import mods

SOLO = (
    HEAD.replace("quiescent", "tasks_done")
    + '[[agents]]\nname = "a"\nharness = "command"\ncommand = "true"\n'
)


def awaiting_approval(db) -> None:
    db.x("UPDATE agents SET turns=1, session_id='s' WHERE name='a'")
    task = db.x("INSERT INTO tasks(title, status, owner) VALUES('work', 'claimed', 'a')")[0]
    db.x(
        "INSERT INTO submissions(ts, agent, branch, sha, title, status, files, task) VALUES(?,?,?,?,?,?,?,?)",
        time.time(), "a", "b", "deadbeef", "the work", "awaiting_approval", "", task,
    )  # fmt: skip


def test_a_goal_run_whose_work_awaits_the_operator_waits_and_says_so(make):
    cfg, db, ctl = make(SOLO.replace("[[agents]]", "[merge]\nrequire_approval = true\n[[agents]]"))
    awaiting_approval(db)
    ctl.idle_seconds = lambda: 9999.0  # quiet for hours
    assert [mods.stop_when.get("tasks_done")(ctl) for _ in range(5)] == [""] * 5
    del ctl.idle_seconds
    with serving(cfg, db, ctl) as (call, _):
        _, state = call("human", "GET", "/api/state")
    assert any(
        p["kind"] == "operator" and "submission #1 waits for the operator" in p["what"]
        for p in state["pending"]
    )


def test_verifiers_are_not_asked_while_work_awaits_approval(make):
    from swarm import upkeep

    _, db, ctl = make(
        SOLO.replace("tasks_done", "verified").replace(
            'harness = "command"', 'can_verify = true\nharness = "command"'
        )
    )
    awaiting_approval(db)
    db.x("UPDATE tasks SET status='done'")
    upkeep.ask_verifiers(ctl)
    assert db.meta("verify_asked") is None
    db.x("UPDATE submissions SET status='merged'")
    upkeep.ask_verifiers(ctl)
    assert db.meta("verify_asked") == ctl.mq.head


def test_a_run_whose_final_steps_fail_still_records_its_end_and_lets_the_server_exit(make):
    _, db, ctl = make(
        HEAD.replace("quiet_seconds = 3", "quiet_seconds = 1")
        + '[limits]\nmax_turns = 1\n[[agents]]\nname = "a"\nharness = "command"\ncommand = "true"\n'
    )
    exits = []
    ctl.on_finish = lambda: exits.append(1)

    async def broken(final=False):
        raise RuntimeError("database is locked")

    ctl.mq.evaluate = broken

    async def go():
        await ctl.start()
        for _ in range(300):
            if exits:
                break
            await asyncio.sleep(0.1)
        await ctl.stop()

    asyncio.run(go())
    assert exits == [1] and db.meta("finish_reason") == "quiescent" and db.meta("finished_at")
