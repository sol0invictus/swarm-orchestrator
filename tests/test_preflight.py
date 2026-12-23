import pytest
from conftest import HEAD, WORKERS, commit, drain

from swarm.errors import SwarmError
from swarm.mergeq import git
from swarm.metrics import compute

CONFIG = HEAD + '[merge]\npreflight = "test ! -e bad.txt"\n' + WORKERS.format(n=2)


def _counts(db):
    return db.val("SELECT COUNT(*) FROM submissions"), db.val(
        "SELECT COUNT(*) FROM submissions WHERE status='rejected'"
    )


def test_a_failed_preflight_refuses_the_submit_and_reaches_no_reviewer(make):
    cfg, db, ctl = make(CONFIG)
    commit(cfg, "w1", "bad.txt", "x\n")
    with pytest.raises(SwarmError, match=r"Not submitted: `test ! -e bad.txt` failed on the merged result"):
        ctl.mq.submit("w1", "bad")
    assert _counts(db) == (0, 0)
    assert compute(db)["summary"]["preflight_refused"] == 1
    git(cfg.worktree("w1"), "rm", "-q", "bad.txt")
    commit(cfg, "w1", "ok.txt", "ok\n")
    ctl.mq.submit("w1", "fine")
    drain(ctl)
    assert db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'") == 1


def test_a_conflict_refuses_the_submit_and_names_the_files(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=2))
    commit(cfg, "w1", "a.txt", "one\n")
    commit(cfg, "w2", "a.txt", "two\n")
    ctl.mq.submit("w1", "first")
    drain(ctl)
    head = git(cfg.run.repo, "rev-parse", cfg.integration_branch)
    with pytest.raises(SwarmError, match=r"Merge conflict with .* in: a.txt"):
        ctl.mq.submit("w2", "second")
    assert git(cfg.run.repo, "rev-parse", cfg.integration_branch) == head  # nothing was published
    assert _counts(db) == (1, 0)
    assert compute(db)["summary"]["preflight_refused"] == 1


def test_rework_per_merged_task(make):
    cfg, db, ctl = make(CONFIG)
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('one', 'claimed', 'w1', 1)")
    commit(cfg, "w1", "a.txt", "a\n")
    first = ctl.mq.submit("w1", "A", task=1)["id"]
    ctl.mq.withdraw("w1", first)
    db.x("UPDATE submissions SET status='rejected' WHERE id=?", first)
    commit(cfg, "w1", "b.txt", "b\n")
    ctl.mq.submit("w1", "A again", task=1)
    drain(ctl)
    assert compute(db)["summary"]["submissions_per_merged_task"] == 2
