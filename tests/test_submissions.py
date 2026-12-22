from conftest import serving
from test_failures import wait_for
from test_swarm import HEAD, WORKERS, commit

from swarm import board
from swarm.mergeq import git

GATE = HEAD + '[merge]\ntest_command = "test ! -f FAIL"\n' + WORKERS.format(n=2)


def own_notices(db, agent):
    return [
        m["body"]
        for m in db.q("SELECT body FROM messages WHERE channel=?", board.dm_channel(agent, "merge-bot"))
    ]


def settled(db, sub):
    wait_for(lambda: db.val("SELECT status FROM submissions WHERE id=?", sub) in ("merged", "rejected"))


def test_done_waits_for_the_merge_and_the_merge_closes_the_task(make):
    cfg, db, ctl = make(GATE)
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('one', 'claimed', 'w1', 1)")
    commit(cfg, "w1", "a.txt", "a\n")
    with serving(cfg, db, ctl) as (call, _):
        call("w1", "POST", "/api/submit", {"title": "A", "task": 1})
        code, err = call("w1", "POST", "/api/tasks/1/done", {"result": "x"})
        assert code == 400 and "submission 1" in err["detail"] and "merges" in err["detail"]
        settled(db, 1)
    task = db.one("SELECT status, result FROM tasks WHERE id=1")
    assert task["status"] == "done" and "merged as" in task["result"]
    assert len(own_notices(db, "w1")) == 1  # one notice, a DM; the #merges post names no one to tell


def test_a_rejection_keeps_the_task_and_blocks_done_until_it_merges(make):
    cfg, db, ctl = make(GATE)
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('one', 'claimed', 'w1', 1)")
    commit(cfg, "w1", "FAIL", "x\n")
    with serving(cfg, db, ctl) as (call, _):
        call("w1", "POST", "/api/submit", {"title": "A", "task": 1})
        settled(db, 1)
        assert db.val("SELECT status FROM tasks WHERE id=1") == "claimed"
        notices = own_notices(db, "w1")
        assert len(notices) == 1 and "--task 1" in notices[0]
        code, err = call("w1", "POST", "/api/tasks/1/done", {"result": "x"})
        assert code == 400 and "rejected" in err["detail"]
        git(cfg.worktree("w1"), "rm", "-q", "FAIL")
        git(cfg.worktree("w1"), "commit", "-qm", "fix")
        call("w1", "POST", "/api/submit", {"title": "A again", "task": 1})
        settled(db, 2)
    assert db.val("SELECT status FROM tasks WHERE id=1") == "done"


def test_a_task_never_submitted_closes_by_hand(make):
    cfg, db, ctl = make(GATE)
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('answer', 'claimed', 'w1', 1)")
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/tasks/1/done", {"result": "42"})[0] == 200


def test_submissions_list_own_status_reviews_and_reason(make):
    # never finish by itself: on a loaded machine the run would end, and the server with it, before the GET
    cfg, db, ctl = make(
        GATE.replace("[merge]", "[merge]\nrequired_reviews = 1").replace('"quiescent"', '"never"')
    )
    commit(cfg, "w1", "FAIL", "x\n")
    commit(cfg, "w2", "b.txt", "b\n")
    with serving(cfg, db, ctl) as (call, _):
        a = call("w1", "POST", "/api/submit", {"title": "A"})[1]["id"]
        call("w2", "POST", "/api/submit", {"title": "B"})
        call("w2", "POST", f"/api/submissions/{a}/approve", {"reason": "reads fine"})
        settled(db, a)
        rows = call("w1", "GET", "/api/submissions?agent=w1")[1]
    assert [(r["id"], r["status"], r["reason"]) for r in rows] == [(a, "rejected", "tests")]
    assert rows[0]["reviews"] == [{"reviewer": "w2", "verdict": "approve"}]
