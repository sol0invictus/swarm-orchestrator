import pytest
from conftest import HEAD, WORKERS, commit, drain, serving

from swarm.errors import SwarmError
from swarm.mergeq import git


def test_withdraw_frees_the_slot_and_is_not_a_rejection(make):
    cfg, db, ctl = make(HEAD + "[limits]\nmax_open_submissions = 1\n" + WORKERS.format(n=2))
    heard = []
    db.emit = lambda event, **what: (
        heard.append((event, what["submission"]["id"])) if "submission" in what else None
    )
    commit(cfg, "w1", "a.txt", "a\n")
    first = ctl.mq.submit("w1", "A")["id"]
    heard.clear()
    commit(cfg, "w1", "b.txt", "b\n")
    with pytest.raises(SwarmError, match="already have 1"):
        ctl.mq.submit("w1", "B")
    with pytest.raises(SwarmError, match="no submission"):
        ctl.mq.withdraw("w2", first)  # only the author
    ctl.mq.withdraw("w1", first)
    row = db.one("SELECT status, reason FROM submissions WHERE id=?", first)
    assert (row["status"], row["reason"]) == ("withdrawn", "withdrawn")
    assert "withdrawn by w1" in db.q("SELECT body FROM messages WHERE channel='reviews'")[-1]["body"]
    assert heard == [("withdrawn", first)]
    with pytest.raises(SwarmError, match="only one waiting"):
        ctl.mq.withdraw("w1", first)
    ctl.mq.submit("w1", "B")
    drain(ctl)
    assert db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'") == 1
    assert db.val("SELECT COUNT(*) FROM submissions WHERE status='rejected'") == 0


def test_a_submission_can_take_one_tasks_commits(make):
    cfg, db, ctl = make(HEAD + "[limits]\nmax_open_submissions = 2\n" + WORKERS.format(n=2))
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('one', 'claimed', 'w1', 1)")
    commit(cfg, "w1", "a.txt", "a\n")
    git(cfg.worktree("w1"), "branch", "task-one")
    commit(cfg, "w1", "b.txt", "b\n")  # a later task's work, on the branch head
    with pytest.raises(SwarmError, match="task 9 is not yours"):
        ctl.mq.submit("w1", "x", task=9, ref="task-one")
    r = ctl.mq.submit("w1", "task one", task=1, ref="task-one")
    assert r["sha"] == git(cfg.run.repo, "rev-parse", "task-one")
    assert db.one("SELECT task, branch FROM submissions WHERE id=?", r["id"]) == {
        "task": 1,
        "branch": "task-one",
    }
    ctl.mq.submit("w1", "the rest")  # the branch head: independent of the first
    with pytest.raises(SwarmError, match="no such|Needed a single revision|not a valid"):
        ctl.mq.submit("w1", "x", ref="nope")
    commit(cfg, "w2", "c.txt", "c\n")
    with pytest.raises(SwarmError, match="not on your own branch"):
        ctl.mq.submit("w1", "theirs", ref=cfg.branch("w2"))
    first = ctl.mq.diff(r["id"])
    assert "a.txt" in first and "b.txt" not in first


def test_assigning_over_max_claimed_tasks_is_refused(make):
    cfg, db, ctl = make(
        HEAD
        + "[limits]\nmax_claimed_tasks = 1\n"
        + '[org]\nassign = "subtree"\n'
        + '[[agents]]\nname = "boss"\nharness = "command"\ncommand = "true"\ncan_create_tasks = true\n'
        + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\nreports_to = "boss"\n'
    )
    with serving(cfg, db, ctl) as (call, _):
        ids = [call("human", "POST", "/api/tasks", {"title": t})[1]["id"] for t in ("a", "b")]
        assert call("boss", "POST", f"/api/tasks/{ids[0]}/assign", {"to": "w"})[0] == 200
        code, err = call("boss", "POST", f"/api/tasks/{ids[1]}/assign", {"to": "w"})
        assert code == 400 and "already holds 1" in err["detail"]
        assert call("human", "POST", f"/api/tasks/{ids[1]}/assign", {"to": "w"})[0] == 200
