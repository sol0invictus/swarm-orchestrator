"""A submission's status changes only from the state its changer expects: races have one winner."""

import asyncio
import threading

import pytest
from conftest import HEAD, WORKERS, commit, drain, statuses

from swarm import plants
from swarm.controller import Controller
from swarm.db import DB
from swarm.errors import SwarmError
from swarm.mergeq import git, pending


@pytest.mark.parametrize("other", ["reject", "withdraw"])
def test_an_approval_that_loses_a_race_does_not_queue_the_submission(make, other):
    cfg, db, ctl = make(HEAD + "[merge]\nrequired_reviews = 1\n" + WORKERS.format(n=3))
    commit(cfg, "w1", "a.txt", "x\n")
    sid = ctl.mq.submit("w1", "a")["id"]
    db.x("UPDATE submissions SET reviewers=',w2,w3,' WHERE id=?", sid)
    real, raced = ctl.mq._reviewers, []

    def reviewers(author):  # w2 has read the submission; w3's reject or w1's withdraw lands now
        if not raced:
            raced.append(1)
            if other == "reject":
                ctl.mq.review("w3", sid, False, "broken")
            else:
                ctl.mq.withdraw("w1", sid)
        return real(author)

    ctl.mq._reviewers = reviewers
    with pytest.raises(SwarmError, match="no longer waiting for review"):
        ctl.mq.review("w2", sid, True, "looks fine")
    assert statuses(db) == ["rejected" if other == "reject" else "withdrawn"]
    assert db.val("SELECT COUNT(*) FROM reviews WHERE reviewer='w2'") == 0
    drain(ctl)
    assert statuses(db) == ["rejected" if other == "reject" else "withdrawn"] and pending(db) == 0


def test_concurrent_submits_respect_the_open_submission_limit(make):
    cfg, db, ctl = make(
        HEAD + '[merge]\npreflight = "sleep 1"\n[limits]\nmax_open_submissions = 1\n' + WORKERS.format(n=1)
    )
    commit(cfg, "w", "a.txt", "a\n")
    first = git(cfg.worktree("w"), "rev-parse", "HEAD")
    commit(cfg, "w", "b.txt", "b\n")
    errors = []

    def submit(ref):
        try:
            ctl.mq.submit("w", ref, ref=ref)
        except SwarmError as e:
            errors.append(str(e))

    threads = [threading.Thread(target=submit, args=(ref,)) for ref in (first, cfg.branch("w"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert db.val("SELECT COUNT(*) FROM submissions") == 1
    assert len(errors) == 1 and "already have 1" in errors[0]


def test_being_gated_again_after_an_interruption_survives_a_restart(make, tmp_path):
    log = tmp_path / "gate.log"
    cfg, db, ctl = make(
        HEAD + f'[merge]\ntest_command = "echo x >> {log}; kill -TERM $$"\n' + WORKERS.format(n=1)
    )
    commit(cfg, "w", "a.txt", "a\n")
    ctl.mq.submit("w", "a")
    sub = db.q("SELECT * FROM submissions")
    asyncio.run(ctl.mq._process(sub))  # interrupted once: queued again
    assert statuses(db) == ["queued"]
    ctl.release()
    again = Controller(cfg, DB(cfg.data_dir / "swarm.db"))
    again.setup()
    drain(again)
    row = again.db.one("SELECT * FROM submissions")
    assert (row["status"], row["reason"]) == ("rejected", "interrupted")
    assert len(log.read_text().splitlines()) == 2


def test_plants_made_at_once_do_not_collide(make, tmp_path):
    folder = tmp_path / "plants"
    folder.mkdir()
    (folder / "bad.patch").write_text("--- a/README\n+++ b/README\n@@ -1 +1,2 @@\n base\n+bad\n")
    cfg, db, ctl = make(HEAD + '[merge]\nrequired_reviews = 1\nplants = "plants"\n' + WORKERS.format(n=3))
    threads = [threading.Thread(target=plants.plant, args=(ctl.mq,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert db.val("SELECT COUNT(*) FROM submissions WHERE plant=1 AND status='in_review'") == 4
    assert len(git(cfg.run.repo, "worktree", "list").splitlines()) == 1 + len(ctl.specs)  # no plant worktree
