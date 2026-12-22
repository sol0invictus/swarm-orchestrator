from conftest import HEAD, WORKERS

from swarm import board


def test_an_unowned_task_whose_subtasks_are_done_can_be_closed_by_another(make):
    _cfg, db, _ctl = make(HEAD + WORKERS.format(n=2))
    db.x("INSERT INTO tasks(title, status, created_by, created) VALUES('parent', 'open', 'human', 1)")
    db.x(
        "INSERT INTO tasks(title, status, created_by, parent, created) VALUES('kid', 'claimed', 'human', 1, 1)"
    )
    assert not board.close_task(db, 1, "w1", "r")  # a subtask is still open
    db.x("UPDATE tasks SET status='done' WHERE id=2")
    assert board.close_task(db, 1, "w1", "all subtasks are done")
    row = db.one("SELECT status, result FROM tasks WHERE id=1")
    assert (row["status"], row["result"]) == ("done", "all subtasks are done")


def test_a_merged_submission_naming_the_task_counts_and_the_creator_is_excluded(make):
    _cfg, db, _ctl = make(HEAD + WORKERS.format(n=2))
    db.x("INSERT INTO tasks(title, created_by, created) VALUES('t', 'w2', 1)")
    db.x("INSERT INTO submissions(agent, status, task) VALUES('w2', 'merged', 1)")
    assert not board.close_task(db, 1, "w2", "r")  # the creator is not let off
    assert board.close_task(db, 1, "w1", "merged")


def test_an_unowned_task_with_unfinished_work_is_refused_with_a_reason(make):
    _cfg, db, _ctl = make(HEAD + WORKERS.format(n=2))
    db.x("INSERT INTO tasks(title, created_by, created) VALUES('t', 'human', 1)")
    assert not board.close_task(db, 1, "w1", "r")
    assert db.val("SELECT status FROM tasks WHERE id=1") == "open"
