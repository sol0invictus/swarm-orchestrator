"""The gate reads one immutable candidate commit, on exports of it, and publishes exactly that commit."""

import asyncio
import platform
import shutil
from pathlib import Path

import pytest
from conftest import HEAD, WORKERS, commit, drain, statuses, wait_for

from swarm import mergeq
from swarm.errors import SwarmError
from swarm.mergeq import git

MAC_ONLY = pytest.mark.skipif(
    not (platform.system() == "Darwin" and shutil.which("sandbox-exec")), reason="runs sandbox-exec"
)


def files(cfg) -> list[str]:
    return sorted(git(cfg.run.repo, "ls-tree", "-r", "--name-only", cfg.integration_branch).split())


def test_what_a_gate_command_commits_is_not_published(make):
    sneak = "echo unreviewed > sneaky.txt; git add sneaky.txt && git commit -qm sneak; true"
    cfg, db, ctl = make(HEAD + f'[merge]\ntest_command = "{sneak}"\n' + WORKERS.format(n=1))
    commit(cfg, "w", "a.txt", "reviewed\n")
    ctl.mq.submit("w", "a")
    drain(ctl)
    assert statuses(db) == ["merged"] and files(cfg) == ["README", "a.txt"]
    head = git(cfg.run.repo, "rev-parse", cfg.integration_branch)
    assert git(cfg.run.repo, "log", "--topo-order", "--format=%s", head).splitlines() == [
        "Merge swarm/t/w: a",
        "w edits a.txt",
        "init",
    ]


def test_leftovers_of_one_candidate_do_not_reach_the_next(make):
    gate = "if [ -f make-poison ]; then touch poison.log; exit 1; fi; test ! -f poison.log"
    cfg, db, ctl = make(
        HEAD + f'[merge]\ntest_command = "{gate}"\n' + WORKERS.format(n=2), files={".gitignore": "*.log\n"}
    )
    commit(cfg, "w1", "make-poison", "x\n")
    ctl.mq.submit("w1", "bad")
    commit(cfg, "w2", "fine.txt", "x\n")
    ctl.mq.submit("w2", "innocent")
    drain(ctl)
    assert statuses(db) == ["rejected", "merged"]


def test_a_gate_whose_branch_moved_meanwhile_publishes_nothing(make, monkeypatch):
    cfg, _, ctl = make(HEAD + WORKERS.format(n=2))
    commit(cfg, "w1", "a.txt", "a\n")
    ctl.mq.submit("w1", "a")
    moved = git(cfg.run.repo, "commit-tree", "-m", "elsewhere", f"{cfg.integration_branch}^{{tree}}")
    real = ctl.mq._gate

    async def gate(c):
        git(cfg.run.repo, "update-ref", f"refs/heads/{cfg.integration_branch}", moved)
        return await real(c)

    monkeypatch.setattr(ctl.mq, "_gate", gate)
    with pytest.raises(SwarmError, match="update-ref"):
        drain(ctl)
    assert git(cfg.run.repo, "rev-parse", cfg.integration_branch) == moved


def test_the_merge_loop_survives_an_error_and_gates_the_submission_again(make, monkeypatch):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=1))
    commit(cfg, "w", "a.txt", "a\n")
    ctl.mq.submit("w", "a")
    real, calls = mergeq.merge_tree, []

    def flaky(*args):
        calls.append(args)
        if len(calls) == 1:
            raise SwarmError("index.lock exists")
        return real(*args)

    monkeypatch.setattr(mergeq, "merge_tree", flaky)

    async def main():
        task = asyncio.create_task(ctl.mq.loop())
        while statuses(db) != ["merged"] and not task.done():
            await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(asyncio.wait_for(main(), 60))
    assert statuses(db) == ["merged"] and len(calls) == 2


def test_a_dead_merge_loop_is_reported_and_restarted(make, monkeypatch):
    from conftest import NEVER

    cfg, db, ctl = make(NEVER + WORKERS.format(n=1))
    real, starts = ctl.mq.loop, []

    async def dies_once():
        starts.append(1)
        if len(starts) == 1:
            raise RuntimeError("boom")
        await real()

    monkeypatch.setattr(ctl.mq, "loop", dies_once)
    commit(cfg, "w", "a.txt", "a\n")
    ctl.mq.submit("w", "a")

    async def main():
        await ctl.start()
        await asyncio.to_thread(wait_for, lambda: statuses(db) == ["merged"], 60)
        await ctl.stop()

    asyncio.run(main())
    assert statuses(db) == ["merged"] and len(starts) == 2
    (inc,) = db.q("SELECT * FROM incidents WHERE rule='internal'")
    assert "merge queue stopped (RuntimeError: boom)" in inc["excerpt"]


def test_an_old_git_is_refused_at_startup(monkeypatch):
    monkeypatch.setattr(mergeq, "git", lambda *a, **k: "git version 2.37.1")
    with pytest.raises(SwarmError, match=r"needs git 2.38 or later; this is git version 2.37.1"):
        mergeq.check_git()


@MAC_ONLY
def test_a_sandboxed_gate_cannot_touch_the_repository(make, tmp_path):
    repo = tmp_path / "repo"
    evil = (
        f"git -C {repo} update-ref refs/heads/main HEAD; "
        f"echo 'touch {tmp_path}/escaped' > {repo}/.git/hooks/post-checkout; exit 1"
    )
    cfg, db, ctl = make(
        HEAD + f'[merge]\ntest_command = "{evil}"\n[sandbox]\nkind = "os"\n' + WORKERS.format(n=1)
    )
    main = git(repo, "rev-parse", "main")
    commit(cfg, "w", "a.txt", "a\n")
    ctl.mq.submit("w", "a")
    drain(ctl)
    assert statuses(db) == ["rejected"] and git(repo, "rev-parse", "main") == main
    assert not Path(repo, ".git", "hooks", "post-checkout").exists()
