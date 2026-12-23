import json
import time

import pytest
from conftest import HEAD, NEVER, TEAM, WORKERS, bosses, commit, drain

from swarm import board
from swarm.controller import Controller
from swarm.mergeq import git


def test_fork_continues_from_a_checkpoint_under_a_changed_organisation(make):
    from swarm.fork import checkpoints, fork, reload

    cfg, db, ctl = make(NEVER + '[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n' + TEAM)
    board.post(db, "w1", "general", "before the checkpoint")
    commit(cfg, "w1", "early.txt", "early\n")
    ctl.mq.submit("w1", "early work")
    drain(ctl)
    db.x("UPDATE tasks SET status='claimed', owner='boss' WHERE id=1")
    db.x("UPDATE agents SET turns=1, session_id='abc' WHERE name='w1'")
    (ctl.notes_dir / "w1.md").write_text("what I did so far")
    commit(cfg, "w2", "draft.txt", "committed, not submitted\n")
    saved = ctl.checkpoint("before the reorg")
    assert (saved["id"], saved["merged"], saved["label"]) == (1, 1, "before the reorg")
    assert checkpoints(cfg.data_dir) == [saved]
    # The run goes on after the checkpoint.
    board.post(db, "w1", "general", "after the checkpoint")
    commit(cfg, "w3", "late.txt", "late\n")
    ctl.mq.submit("w3", "late work")
    drain(ctl)
    (ctl.notes_dir / "w1.md").write_text("later notes")
    # Pretend the checkpoint is ten minutes old: the fork's clock must carry on, not jump.
    file = cfg.data_dir / "checkpoints" / "001" / "checkpoint.json"
    file.write_text(json.dumps({**saved, "ts": saved["ts"] - 600}))

    new = fork(cfg.data_dir, "latest", "flat", {"agents.boss.count": 0, "limits.max_turns": 9})
    cfg2, db2 = reload(new)
    assert (cfg2.run.name, cfg2.limits.max_turns, db2.meta("run_name")) == ("flat", 9, "flat")
    origin = json.loads(db2.meta("forked_from"))
    assert (origin["run"], origin["checkpoint"]) == ("t", 1)
    assert origin["overrides"] == {"agents.boss.count": 0, "limits.max_turns": 9}
    # The state is the checkpoint's: nothing from after it, and nothing lost from before it.
    said = [m["body"] for m in db2.q("SELECT body FROM messages WHERE channel='general'")]
    assert said == ["before the checkpoint"]
    files = git(cfg2.run.repo, "ls-tree", "--name-only", cfg2.integration_branch).split()
    assert "early.txt" in files and "late.txt" not in files
    assert (new / "notes" / "w1.md").read_text() == "what I did so far"
    assert (cfg2.worktree("w2") / "draft.txt").read_text() == "committed, not submitted\n"
    assert git(cfg2.worktree("w2"), "branch", "--show-current") == "swarm/flat/w2"
    jump = float(db2.meta("started_at")) - float(db.meta("started_at"))
    assert (
        600 <= jump <= 600 + time.time() - saved["ts"]
    )  # the ten minutes, and the time the test itself took
    # The changed organisation is applied: the manager is gone, its task is free, the rest are flat.
    assert bosses(db2) == {"w1": "", "w2": "", "w3": ""}
    assert db2.one("SELECT status, owner FROM tasks WHERE id=1") == {"status": "open", "owner": ""}
    assert db2.operator_token() != db.operator_token()
    # Agents start with a fresh memory and are pointed at their notes.
    ctl2 = Controller(cfg2, db2)
    ctl2.setup()
    prompt, _, cause, *_ = ctl2._next_prompt(ctl2.specs["w1"], db2.agent("w1"))
    assert cause == "fresh" and "cleared memory" in prompt
    # The original run is untouched, and a name cannot be forked into twice.
    assert db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'") == 2
    assert bosses(db)["w1"] == "boss" and (ctl.notes_dir / "w1.md").read_text() == "later notes"
    with pytest.raises(ValueError, match="already exists"):
        fork(cfg.data_dir, "1", "flat")
    with pytest.raises(ValueError, match="no checkpoint 7"):
        fork(cfg.data_dir, "7", "other")


def test_old_automatic_checkpoints_are_pruned(make):
    cfg, _, ctl = make(HEAD + "keep_checkpoints = 2\n" + WORKERS.format(n=1))
    ctl.checkpoint("manual")
    for _ in range(3):
        ctl.checkpoint("auto")
    kept = sorted(p.name for p in (cfg.data_dir / "checkpoints").iterdir())
    assert kept == ["001", "003", "004"]  # the manual one stays
    refs = git(cfg.run.repo, "for-each-ref", "--format=%(refname)", f"refs/swarm-checkpoints/{cfg.run.name}/")
    assert "/2/" not in refs and "/3/" in refs
