"""Plumbing tests. Agents are shell scripts (the `command` harness), so no model is called."""

import socket
import subprocess
import threading
import time

import pytest
import uvicorn

from swarm import board
from swarm.config import load
from swarm.controller import Controller
from swarm.db import DB
from swarm.server import create_app


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def test_notifications_push_only_dms_mentions_and_own_threads(db):
    root = board.post(db, "ada", "general", "starting the parser")
    board.post(db, "bob", "general", "unrelated chatter")
    reply = board.post(db, "bob", "general", "which grammar?", thread=root)
    nested = board.post(
        db, "cy", "general", "LL(1) I think", thread=reply
    )  # reply to a reply joins the root thread
    mention = board.post(db, "bob", "backend", "ping @ada, also @adam")
    dm = board.post(db, "human", board.dm_channel("ada", "human"), "please stop")
    board.post(db, "bob", board.dm_channel("bob", "cy"), "private")

    assert db.one("SELECT thread FROM messages WHERE id=?", nested)["thread"] == root
    assert [m["id"] for m in board.notifications(db, "ada", 0)] == [reply, nested, mention, dm]
    assert [m["id"] for m in board.notifications(db, "ada", mention)] == [dm]
    assert board.notifications(db, "adam", 0)[0]["id"] == mention


def test_post_rules(db):
    with pytest.raises(board.BoardError, match="cap is 10"):
        board.post(db, "ada", "general", "x" * 11, max_chars=10)
    with pytest.raises(board.BoardError, match="not part of that DM"):
        board.post(db, "ada", board.dm_channel("bob", "cy"), "hi")
    with pytest.raises(board.BoardError, match="is not in"):
        board.post(db, "ada", "general", "reply", thread=999)
    assert not board.can_access("ada", board.dm_channel("bob", "cy"))
    assert board.can_access("human", board.dm_channel("bob", "cy"))


GOOD = """
if git log --oneline | grep -q "add good"; then echo "nothing left"; exit 0; fi
set -e
swarm claim 1
swarm post general "taking the good file"
echo ok > good.txt && git add good.txt && git commit -qm "add good"
swarm submit "add good" && swarm done 1
"""

# First submission breaks the merge gate; once told so, it fixes the branch and resubmits.
BAD = """
prompt=$(cat)
set -e
if grep -q "was not merged" <<<"$prompt"; then
  git rm -q FAIL && echo fixed > fixed.txt && git add fixed.txt && git commit -qm "fix"
  swarm submit "fixed"
elif ! git log --oneline | grep -q "break"; then
  touch FAIL && git add FAIL && git commit -qm "break"
  swarm submit "broken"
fi
"""


def test_scripted_swarm_merges_through_the_gate(tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.invalid")
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    (tmp_path / "good.sh").write_text(GOOD)
    (tmp_path / "bad.sh").write_text(BAD)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "swarm.toml").write_text(f"""
[run]
name = "t"
repo = "repo"
test_command = "test ! -f FAIL"
port = {port}
[limits]
max_turns = 4
[[agents]]
name = "good"
harness = "command"
command = "bash {tmp_path}/good.sh"
[[agents]]
name = "bad"
harness = "command"
command = "bash {tmp_path}/bad.sh"
[[tasks]]
title = "add the good file"
""")
    cfg = load(tmp_path / "swarm.toml")
    cfg.data_dir.mkdir(parents=True)
    db = DB(cfg.data_dir / "swarm.db")
    ctl = Controller(cfg, db)
    ctl.setup()
    server = uvicorn.Server(uvicorn.Config(create_app(cfg, db, ctl), port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            if len(db.q("SELECT 1 FROM submissions WHERE status='merged'")) == 2:
                break
            time.sleep(0.5)
    finally:
        server.should_exit = True
        thread.join()

    subs = {s["title"]: s for s in db.q("SELECT * FROM submissions")}
    assert {t: s["status"] for t, s in subs.items()} == {
        "add good": "merged",
        "broken": "rejected",
        "fixed": "merged",
    }
    assert "`test ! -f FAIL` failed" in subs["broken"]["detail"]

    def tree(ref: str) -> list[str]:
        cmd = ["git", "-C", str(repo), "ls-tree", "--name-only", ref]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.split()

    assert tree(cfg.integration_branch) == ["fixed.txt", "good.txt"]
    assert tree("main") == []  # the user's base branch is never touched
    assert db.one("SELECT status, owner FROM tasks WHERE id=1") == {"status": "done", "owner": "good"}
    assert any(
        "was not merged" in e["data"]
        for e in db.q("SELECT data FROM events WHERE agent='bad' AND kind='prompt'")
    )
    assert all(a["turns"] <= 4 for a in db.q("SELECT turns FROM agents"))


def test_merge_conflict_is_rejected_and_undone(tmp_path, monkeypatch):
    import asyncio

    from swarm.controller import INTEGRATION, git

    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.invalid")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "f.txt").write_text("base\n")
    git(repo, "add", "f.txt")
    git(repo, "commit", "-q", "-m", "init")
    (tmp_path / "swarm.toml").write_text("""
[run]
name = "c"
repo = "repo"
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 2
""")
    cfg = load(tmp_path / "swarm.toml")
    cfg.data_dir.mkdir(parents=True)
    db = DB(cfg.data_dir / "swarm.db")
    ctl = Controller(cfg, db)
    ctl.setup()
    for agent in ("w1", "w2"):
        wt = cfg.worktree(agent)
        (wt / "f.txt").write_text(f"{agent}\n")
        git(wt, "commit", "-q", "-am", f"change by {agent}")
        ctl.submit(agent, f"edit by {agent}")
    for sub in db.q("SELECT * FROM submissions ORDER BY id"):
        asyncio.run(ctl._merge(sub))

    first, second = db.q("SELECT * FROM submissions ORDER BY id")
    assert first["status"] == "merged"
    assert second["status"] == "rejected" and "Merge conflict in: f.txt" in second["detail"]
    integ = cfg.worktree(INTEGRATION)
    assert git(integ, "status", "--porcelain") == ""  # the failed merge left nothing behind
    assert (integ / "f.txt").read_text() == "w1\n"
    told = board.notifications(db, "w2", 0)
    assert len(told) == 1 and "resolve the conflicts" in told[0]["body"]
    with pytest.raises(ValueError, match="already in the queue|no commits beyond"):
        ctl.submit("w1", "again")
