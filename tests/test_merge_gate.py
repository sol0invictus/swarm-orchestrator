from test_swarm import HEAD, WORKERS, commit, drain

from swarm.mergeq import git

SEEN = "git -C {dir}/repo rev-parse swarm/t/main > {dir}/seen; test -f {dir}/pass"


def test_integration_branch_moves_only_after_the_gate_passes(make, tmp_path):
    cfg, db, ctl = make(HEAD + f'[merge]\ntest_command = "{SEEN}"\n' + WORKERS.format(n=2))
    start = git(cfg.run.repo, "rev-parse", cfg.integration_branch)
    commit(cfg, "w1", "a.txt", "refused\n")
    first = ctl.mq.submit("w1", "refused work")
    assert len(first["sha"]) == 40
    drain(ctl)
    # While the gate ran, the branch agents fetch from still pointed at the old commit; it still does.
    assert (tmp_path / "seen").read_text().strip() == start
    assert git(cfg.run.repo, "rev-parse", cfg.integration_branch) == start
    assert git(ctl.mq.wt, "rev-parse", "HEAD") == start and ctl.mq.head == start
    assert [s["status"] for s in db.q("SELECT * FROM submissions")] == ["rejected"]
    # A passing gate publishes the merge.
    (tmp_path / "pass").write_text("")
    commit(cfg, "w2", "b.txt", "fine\n")
    ctl.mq.submit("w2", "good work")
    drain(ctl)
    head = git(cfg.run.repo, "rev-parse", cfg.integration_branch)
    assert head != start and head == ctl.mq.head
    assert "b.txt" in git(cfg.run.repo, "ls-tree", "--name-only", head).split()
    assert "a.txt" not in git(cfg.run.repo, "ls-tree", "--name-only", head).split()
