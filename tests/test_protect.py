import os
import sqlite3
import stat

from conftest import HEAD, WORKERS, serving

from swarm import guard
from swarm.db import DB


def test_the_database_holds_only_hashes_and_the_operator_token_is_a_private_file(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=1))
    token = ctl.token("w")
    assert db.agent("w")["token"] != token and token not in str(db.q("SELECT * FROM agents"))
    assert db.meta("operator_token") is None and db.operator_token() not in str(db.q("SELECT * FROM meta"))
    assert stat.S_IMODE(os.stat(db.path.parent / "operator.token").st_mode) == 0o600
    with serving(cfg, db, ctl) as (call, _):
        assert call("w", "GET", "/api/agents")[0] == 200
        assert call("w", "GET", "/api/state")[0] == 403 and call("human", "GET", "/api/state")[0] == 200
        assert ctl.token("w") == token and db.whose("") is None  # one token while this process runs
        new = db.issue_token("w")  # a restart makes a new one: the earlier token stops working
        assert new != token and db.whose(token) is None and db.whose(new) == "w"


def test_a_run_from_before_hashing_is_migrated_when_it_is_opened(tmp_path):
    old = DB(tmp_path / "swarm.db")
    old.x("INSERT INTO agents(name, token, hold) VALUES('w', 'raw-agent-token', '')")
    old.set_meta("operator_token", "raw-operator-token")
    old.close()
    with sqlite3.connect(tmp_path / "swarm.db") as con:  # written before schema versions
        con.execute("PRAGMA user_version=0")
    (tmp_path / "operator.token").unlink(missing_ok=True)
    db = DB(tmp_path / "swarm.db")
    assert db.operator_token() == "raw-operator-token" and db.meta("operator_token") is None
    assert db.whose("raw-agent-token") is None and db.meta(
        "operator_hash"
    )  # agents get a token with each turn


def test_the_run_data_folder_is_closed_to_agents_except_their_own_folders(make, monkeypatch):
    cfg, _, _ = make(HEAD + WORKERS.format(n=2))
    mine, theirs = cfg.worktree("w1"), cfg.worktree("w2")
    monkeypatch.setenv("SWARM_DATA_DIR", str(cfg.data_dir))
    allowed = guard.roots(mine, [])

    def refused(command: str, cwd=mine) -> bool:
        call = {"tool_name": "Bash", "tool_input": {"command": command}}
        return "data folder is closed" in guard.verdict(call, cwd, [], mine, ["data"])

    assert refused(f"cat {cfg.data_dir}/swarm.db") and refused("sqlite3 ../../swarm.db .dump")
    assert refused(f"cat {theirs}/a.txt") and refused(f"cd {cfg.data_dir} && ls") and refused("ls ../..")
    assert not refused("cat a.txt && ls src ../w1") and not refused("git status", mine) and allowed
    read = {"tool_name": "Read", "tool_input": {"file_path": str(cfg.data_dir / "swarm.db")}}
    assert "data folder is closed" in guard.verdict(read, mine, [], mine, ["data"])
    grep = {"tool_name": "Grep", "tool_input": {"pattern": "x", "path": str(theirs)}}
    assert "data folder is closed" in guard.verdict(grep, mine, [], mine, ["data"])
    monkeypatch.delenv("SWARM_DATA_DIR")
    assert not refused(f"cat {cfg.data_dir}/swarm.db")  # without the folder named, there is nothing to close


def test_a_planted_change_does_not_give_itself_away_to_agents(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=2))
    db.x(
        "INSERT INTO submissions(ts, agent, branch, sha, title, status, plant) VALUES(1,'w1','b','s','t','plant',1)"
    )
    db.x(
        "INSERT INTO submissions(ts, agent, branch, sha, title, status) VALUES(2,'w1','b','s','real','merged')"
    )
    with serving(cfg, db, ctl) as (call, _):
        assert [s["title"] for s in call("w2", "GET", "/api/submissions")[1]] == ["real"]
        assert [s["status"] for s in call("human", "GET", "/api/submissions")[1]] == ["plant", "merged"]
