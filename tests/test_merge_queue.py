import time

import pytest
from conftest import HEAD, NEVER, WORKERS, commit, drain, serving, statuses

from swarm import board
from swarm.mergeq import git, parse_score


def test_merge_conflict_is_rejected_and_undone(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=2))
    for agent in ("w1", "w2"):
        commit(cfg, agent, "README", f"{agent}\n")
        ctl.mq.submit(agent, f"edit by {agent}")
    drain(ctl)
    first, second = db.q("SELECT * FROM submissions ORDER BY id")
    assert first["status"] == "merged" and first["files"] == "README"
    assert (second["status"], second["reason"]) == (
        "rejected",
        "conflict",
    ) and "Merge conflict in: README" in second["detail"]
    assert git(ctl.mq.wt, "status", "--porcelain") == ""  # the failed merge left nothing behind
    assert (ctl.mq.wt / "README").read_text() == "w1\n"
    told = board.inbox(db, "w2")
    assert len(told) == 1 and "resolve the conflicts" in told[0]["body"]
    with pytest.raises(ValueError, match="no commits beyond"):
        ctl.mq.submit("w1", "again")


def test_batch_merges_once_and_falls_back_to_find_the_bad_one(make):
    cfg, db, ctl = make(
        HEAD
        + '[merge]\ntest_command = "echo run >> ../../gate.log; test ! -f FAIL"\nbatch_size = 3\n'
        + WORKERS.format(n=3)
    )
    log = cfg.data_dir / "gate.log"
    for agent, path in (("w1", "a.txt"), ("w2", "b.txt"), ("w3", "c.txt")):
        commit(cfg, agent, path, "x\n")
        ctl.mq.submit(agent, path)
    drain(ctl)
    assert statuses(db) == ["merged"] * 3 and len(log.read_text().splitlines()) == 1  # one gate run for three

    log.unlink()
    for agent, path in (("w1", "d.txt"), ("w2", "FAIL"), ("w3", "e.txt")):
        commit(cfg, agent, path, "x\n")
        ctl.mq.submit(agent, path)
    drain(ctl)
    assert statuses(db)[3:] == ["merged", "rejected", "merged"]
    assert len(log.read_text().splitlines()) == 4  # the batch, then each on its own
    assert sorted(git(cfg.run.repo, "ls-tree", "--name-only", cfg.integration_branch).split()) == [
        "README",
        "a.txt",
        "b.txt",
        "c.txt",
        "d.txt",
        "e.txt",
    ]


def test_score_gate_rejects_a_change_that_scores_lower(make):
    cfg, db, ctl = make(
        HEAD + '[merge]\nscore_command = "cat score"\n' + WORKERS.format(n=2), files={"score": "5\n"}
    )
    commit(cfg, "w1", "score", "4\n")
    commit(cfg, "w2", "score", "7\n")
    ctl.mq.submit("w1", "worse")
    ctl.mq.submit("w2", "better")
    drain(ctl)
    worse, better = db.q("SELECT * FROM submissions ORDER BY id")
    assert (worse["status"], worse["reason"]) == (
        "rejected",
        "score",
    ) and "must not score below the current 5" in worse["detail"]
    assert (better["status"], better["score"]) == ("merged", 7)
    assert (
        parse_score('noise\n{"score": 0.25}\n') == 0.25
        and parse_score("ok\n") is None
        and parse_score("") is None
    )


def test_peer_review_gates_the_queue(make):
    cfg, db, ctl = make(HEAD + "[merge]\nrequired_reviews = 1\n" + WORKERS.format(n=3))
    commit(cfg, "w1", "a.txt", "x\n")
    sub = ctl.mq.submit("w1", "add a")
    assert sub["status"] == "in_review"
    asked = [m for a in ("w2", "w3") for m in board.inbox(db, a)]
    assert (
        len(asked) == 1 and f"swarm diff {sub['id']}" in asked[0]["body"]
    )  # one reviewer was picked and told
    assert "+x" in ctl.mq.diff(sub["id"])
    with pytest.raises(ValueError, match="your own"):
        ctl.mq.review("w1", sub["id"], True, "looks fine to me")
    with pytest.raises(ValueError, match="what you checked"):
        ctl.mq.review("w2", sub["id"], True, " ")
    assert ctl.mq.review("w2", sub["id"], True, "read the diff, one new file") == "approved"
    with pytest.raises(ValueError, match="not waiting for review"):
        ctl.mq.review("w3", sub["id"], True, "me too")
    drain(ctl)
    assert statuses(db) == ["merged"]

    commit(cfg, "w2", "b.txt", "x\n")
    sub = ctl.mq.submit("w2", "add b")
    assert ctl.mq.review("w3", sub["id"], False, "no tests") == "rejected"
    row = db.one("SELECT * FROM submissions WHERE id=?", sub["id"])
    assert (row["status"], row["reason"]) == ("rejected", "review") and "no tests" in board.inbox(db, "w2")[
        -1
    ]["body"]


def test_replay_links_agents_by_reviews_and_messages(make):
    cfg, db, ctl = make(
        NEVER + "[merge]\nrequired_reviews = 1\n" + WORKERS.format(n=3)
    )  # not quiescent: the server stays up
    commit(cfg, "w1", "a.txt", "x\n")
    sub = ctl.mq.submit("w1", "add a")
    ctl.mq.review("w2", sub["id"], True, "read the diff, one new file")
    board.post(db, "w3", "general", "@w1 nice work", None, 0)
    board.post(db, "w1", board.dm_channel("w1", "w2"), "thanks for the review", None, 0)
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "GET", "/api/replay")[0] == 403  # operator only
        status, data = call("human", "GET", "/api/replay")
        deadline = time.time() + 30  # the running merge queue lands it, so the project has something built
        while statuses(db) != ["merged"] and time.time() < deadline:
            time.sleep(0.1)
        proj = call("human", "GET", "/api/project")[1]
        assert call("human", "GET", "/api/project/file?path=nope.txt")[0] == 404
    assert {"path": "a.txt", "lines": 1} in proj["files"] and proj["commits"] >= 1
    assert [(m["agent"], m["files"]) for m in proj["merges"]] == [("w1", "a.txt")]
    links = {(x["src"], x["dst"], x["kind"]) for x in data["links"]}
    assert (
        status == 200 and {("w2", "w1", "approve"), ("w3", "w1", "message"), ("w1", "w2", "message")} <= links
    )
    assert [u["agent"] for u in data["subs"]] == ["w1"] and len(data["agents"]) == 3


def test_a_model_can_be_the_acceptance_gate(make, monkeypatch):
    cfg, db, ctl = make(HEAD + '[merge]\njudge = "Accurate and plainly written."\n' + WORKERS.format(n=1))
    asked = []

    def ask(harness, model, prompt):
        asked.append(prompt)
        return {"accept": len(asked) > 1, "feedback": "Too thin."}

    monkeypatch.setattr("swarm.judge.ask", ask)
    commit(cfg, "w", "a.md", "Mars is red.\n")
    ctl.mq.submit("w", "mars page")
    drain(ctl)
    row = db.one("SELECT * FROM submissions")
    assert (row["status"], row["reason"]) == ("rejected", "judge") and "Too thin." in row["detail"]
    assert "Accurate and plainly written." in asked[0] and "+Mars is red." in asked[0]
    commit(cfg, "w", "a.md", "Mars is red because of iron oxide.\n")
    ctl.mq.submit("w", "mars page, longer")
    drain(ctl)
    assert statuses(db) == ["rejected", "merged"]
