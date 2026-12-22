import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import run_to_finish, serving

from swarm import board, guard, mods, plan, upkeep
from swarm.config import AgentSpec, ConfigError, Limits, load, parse_override
from swarm.controller import Controller
from swarm.db import DB
from swarm.harness import Parsed, TurnContext
from swarm.mergeq import git, parse_score
from swarm.metrics import _asks as compute_asks
from swarm.metrics import compute, export, write_report
from swarm.metrics import records as metrics_records

HEAD = """
[run]
name = "t"
repo = "repo"
port = {port}
stop_when = "quiescent"
quiet_seconds = 3
"""


def agents(db: DB, **lanes: str) -> None:
    for name, lane in lanes.items():
        policy, _, lane = lane.rpartition(":")
        db.x(
            "INSERT INTO agents(name, lane, notify, spec) VALUES(?,?,?,'{}')",
            name,
            lane,
            policy or "mentions",
        )


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def inbox(db, agent):
    return [m["id"] for m in board.inbox(db, agent)]


# ---- board -----------------------------------------------------------------------------


def test_board_pushes_only_dms_mentions_and_own_threads(db):
    agents(db, ada="", adam="", bob="", cy="")
    root = board.post(db, "ada", "general", "starting the parser")
    board.post(db, "bob", "general", "unrelated chatter")
    reply = board.post(db, "bob", "general", "which grammar?", thread=root)
    nested = board.post(
        db, "cy", "general", "LL(1) I think", thread=reply
    )  # a reply to a reply joins the root
    mention = board.post(db, "bob", "backend", "ping @ada, also @adam")
    dm = board.post(db, "human", board.dm_channel("ada", "human"), "please stop")
    board.post(db, "bob", board.dm_channel("bob", "cy"), "private")

    assert db.val("SELECT thread FROM messages WHERE id=?", nested) == root
    assert inbox(db, "ada") == [dm, reply, nested, mention]  # the operator's message comes first
    assert inbox(db, "adam") == [mention]
    board.delivered(db, "ada", board.inbox(db, "ada")[1:])
    assert inbox(db, "ada") == [dm]


def test_notify_policies_and_broadcast_rules(db):
    agents(db, lena="lane:backend", quiet="none:backend", bob="backend")
    post = board.post(db, "bob", "backend", "status update, @quiet please look")
    assert inbox(db, "lena") == [post]  # lane policy: every post in its lane channel
    assert inbox(db, "quiet") == []  # none policy: agents cannot reach it
    assert (
        board.post(db, "bob", "general", "hey @all") and inbox(db, "quiet") == []
    )  # agents cannot broadcast
    wake = board.post(db, "human", "general", "@all stop and report")
    assert wake in inbox(db, "quiet") and wake in inbox(db, "lena") and wake in inbox(db, "bob")


def test_post_rules(db):
    agents(db, ada="", bob="", cy="")
    with pytest.raises(board.BoardError, match="cap is 10"):
        board.post(db, "ada", "general", "x" * 11, max_chars=10)
    with pytest.raises(board.BoardError, match="not part of that DM"):
        board.post(db, "ada", board.dm_channel("bob", "cy"), "hi")
    with pytest.raises(board.BoardError, match="is not in"):
        board.post(db, "ada", "general", "reply", thread=999)
    assert not board.can_access("ada", board.dm_channel("bob", "cy"))
    assert board.can_access("human", board.dm_channel("bob", "cy"))


def test_questions_stay_open_until_answered_and_important_messages_come_first(db):
    agents(db, ada="", bob="", cy="")
    db.x("UPDATE agents SET boss='cy' WHERE name='ada'")
    chatter = board.post(db, "bob", "general", "fyi @ada")
    ask = board.post(db, "bob", "general", "@ada which port?", kind="question")
    stuck = board.post(db, "bob", board.dm_channel("ada", "bob"), "need the schema", kind="blocker")
    order = board.post(db, "cy", "general", "@ada drop that, do the parser")
    stop = board.post(db, "human", board.dm_channel("ada", "human"), "pause")
    # The manager and the operator first, then what needs an answer, then the rest.
    assert inbox(db, "ada") == [order, stop, ask, stuck, chatter]
    assert "question: answer with `swarm reply" in board.render(board.inbox(db, "ada")[2])
    with pytest.raises(board.BoardError, match="needs someone to answer"):
        board.post(db, "bob", "general", "anyone?", kind="question")
    with pytest.raises(board.BoardError, match="a message is one of"):
        board.post(db, "bob", "general", "@ada hi", kind="shout")

    assert [m["id"] for m in board.asks(db, of="ada")] == [ask, stuck]
    board.post(db, "bob", "general", "it is urgent", thread=ask)  # the asker's own reply does not answer it
    assert [m["id"] for m in board.asks(db, by="bob")] == [ask, stuck]
    board.post(db, "ada", "general", "8080", thread=ask)
    assert db.one("SELECT answered_by FROM messages WHERE id=?", ask) == {"answered_by": "ada"}
    with pytest.raises(board.BoardError, match="only whoever asked"):
        board.resolve(db, "ada", stuck)
    board.resolve(db, "bob", stuck)
    assert board.asks(db) == []
    to_operator = board.post(db, "ada", "general", "@human may I delete the cache?", kind="question")
    assert [m["id"] for m in board.asks(db, of="human")] == [to_operator]
    got = compute_asks(db)
    assert (got["questions"], got["blockers"], got["asks_left_open"]) == (2, 1, 1)
    assert got["asks_answered_share"] == pytest.approx(1 / 3)  # a withdrawn ask was not answered


def test_pins_are_capped_per_channel(db):
    agents(db, ada="", bob="")
    first, second = (board.post(db, "ada", "general", f"rule {i}") for i in (1, 2))
    board.pin(db, "ada", first, cap=1)
    board.pin(db, "bob", first, cap=1)  # pinning it again changes nothing
    with pytest.raises(board.BoardError, match="already has 1 pins"):
        board.pin(db, "bob", second, cap=1)
    with pytest.raises(board.BoardError, match="not in a shared channel"):
        board.pin(db, "ada", board.post(db, "ada", board.dm_channel("ada", "bob"), "psst"), cap=1)
    assert [(m["id"], m["pinned_by"]) for m in board.pins(db, ["general"])] == [(first, "ada")]
    board.unpin(db, first)
    board.pin(db, "bob", second, cap=1)
    assert [m["id"] for m in board.pins(db, ["general", "backend"])] == [second]


# ---- harness output ---------------------------------------------------------------------


def test_harness_parsers_read_usage_sessions_and_tools():
    claude, codex = mods.harness.get("claude"), mods.harness.get("codex")
    p = claude.parse(
        '{"type":"assistant","session_id":"s1","message":{"content":[{"type":"text","text":"hi"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
    )
    assert p.session_id == "s1" and p.events == [("text", "hi"), ("tool", 'Bash {"command": "ls"}')]
    p = claude.parse(
        '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.5,"session_id":"s1","usage":{"input_tokens":4,"cache_creation_input_tokens":10,"cache_read_input_tokens":100,"output_tokens":7}}'
    )
    assert (p.done, p.tokens_in, p.tokens_out, p.usd) == (True, 114, 7, 0.5)
    p = claude.parse('{"type":"result","is_error":true,"result":"Failed to authenticate","session_id":"s1"}')
    assert not p.done and p.error == "Failed to authenticate"
    assert claude.parse('{"type":"system","subtype":"compact_boundary","session_id":"s1"}').compactions == 1

    assert codex.parse('{"type":"thread.started","thread_id":"t1"}').session_id == "t1"
    assert codex.parse(
        '{"type":"item.started","item":{"type":"command_execution","command":"ls"}}'
    ).tool_started
    p = codex.parse(
        '{"type":"item.completed","item":{"type":"command_execution","command":"ls","aggregated_output":"a"}}'
    )
    assert p.events == [("tool", "ls"), ("tool_result", "a")]
    p = codex.parse(
        '{"type":"turn.completed","usage":{"input_tokens":9,"cached_input_tokens":5,"output_tokens":2}}'
    )
    assert (p.done, p.tokens_in, p.tokens_out) == (True, 9, 2)
    assert (
        codex.parse('{"type":"turn.failed","error":{"message":"rate limit"}}').error
        == '{"message": "rate limit"}'
    )
    assert claude.parse("not json").events == [("output", "not json")]
    spec = AgentSpec("a", "claude", extra_args=["--mcp-config", "tools.json"])
    ctx = TurnContext("/repo/.git", [], Limits())
    assert claude.argv(spec, "go", "s1", False, ctx)[-2:] == ["--mcp-config", "tools.json"]
    assert codex.argv(spec, "go", "", False, ctx)[-3:] == ["--mcp-config", "tools.json", "go"]


# ---- config ----------------------------------------------------------------------------


def test_overrides_templates_and_validation(make, tmp_path):
    make(HEAD + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\ncount = 3\n')
    cfg = load(tmp_path / "swarm.toml", {"limits.max_turns": 7, "agents.w.count": 2, "merge.batch_size": 4})
    assert [a.name for _, a in cfg.initial_agents()] == ["w1", "w2"]
    assert (cfg.limits.max_turns, cfg.merge.batch_size) == (7, 4)
    assert [a.name for a in cfg.expand("w", 3, 2)] == ["w3", "w4"]
    assert parse_override("limits.max_usd=2.5") == ("limits.max_usd", 2.5)
    assert parse_override("run.goal=fix the bug") == ("run.goal", "fix the bug")
    assert parse_override('agents.w.allowed_tools=["Read"]') == ("agents.w.allowed_tools", ["Read"])
    with pytest.raises(ConfigError, match="no agent template"):
        load(tmp_path / "swarm.toml", {"agents.nobody.count": 1})
    with pytest.raises(ConfigError, match="unexpected keyword"):
        load(tmp_path / "swarm.toml", {"limits.max_turnz": 1})
    # A folder that does not exist yet becomes an empty workspace; one with files but no git is refused.
    fresh = load(tmp_path / "swarm.toml", {"run.repo": "fresh"})
    assert (tmp_path / "fresh" / ".git").is_dir() and fresh.run.repo == str((tmp_path / "fresh").resolve())
    (tmp_path / "loose").mkdir()
    (tmp_path / "loose" / "notes.txt").write_text("x")
    with pytest.raises(ConfigError, match="not a git repo"):
        load(tmp_path / "swarm.toml", {"run.repo": "loose"})


# ---- end to end with scripted agents ---------------------------------------------------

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


def test_scripted_run_merges_through_the_gate_and_reports(make):
    cfg, db, ctl = make(
        HEAD
        + """
[merge]
test_command = "test ! -f FAIL"
[eval]
command = "ls | wc -l"
[limits]
max_turns = 4
[[agents]]
name = "good"
harness = "command"
command = "bash {dir}/good.sh"
[[agents]]
name = "bad"
harness = "command"
command = "bash {dir}/bad.sh"
[[tasks]]
title = "add the good file"
""",
        {"good.sh": GOOD, "bad.sh": BAD},
    )
    run_to_finish(cfg, db, ctl)

    subs = {s["title"]: s for s in db.q("SELECT * FROM submissions")}
    assert {t: s["status"] for t, s in subs.items()} == {
        "add good": "merged",
        "broken": "rejected",
        "fixed": "merged",
    }
    assert subs["broken"]["reason"] == "tests" and "`test ! -f FAIL` failed" in subs["broken"]["detail"]
    assert git(cfg.run.repo, "ls-tree", "--name-only", cfg.integration_branch).split() == [
        "README",
        "fixed.txt",
        "good.txt",
    ]
    assert git(cfg.run.repo, "ls-tree", "--name-only", "main") == "README"  # the base branch is never touched
    assert db.one("SELECT status, owner FROM tasks WHERE id=1") == {"status": "done", "owner": "good"}
    assert any(
        "was not merged" in e["data"]
        for e in db.q("SELECT data FROM events WHERE agent='bad' AND kind='prompt'")
    )
    assert db.meta("finish_reason") == "quiescent"
    assert [t["cause"] for t in db.q("SELECT cause FROM turns WHERE agent='bad' ORDER BY turn")][:2] == [
        "kickoff",
        "inbox",
    ]

    scores = [e["score"] for e in db.q("SELECT score FROM evals ORDER BY id")]
    assert scores[0] == 1 and scores[-1] == 3  # hidden eval ran on the base and on the final head
    m = write_report(db, cfg.data_dir)
    s = m["summary"]
    assert (s["merged"], s["rejected"], s["merge_rate"], s["eval_first"], s["eval_final"]) == (
        2,
        1,
        2 / 3,
        1,
        3,
    )
    assert m["rejections_by_reason"] == {"tests": 1} and s["tasks_done"] == 1 and s["messages"] == 1
    assert "<svg" in (cfg.data_dir / "report.html").read_text()
    out = export(db, cfg.data_dir / "export")
    assert len((out / "submissions.jsonl").read_text().splitlines()) == 3
    assert "token" not in json.loads((out / "agents.jsonl").read_text().splitlines()[0])
    assert (
        json.loads((out / "manifest.json").read_text())["config"]["merge"]["test_command"] == "test ! -f FAIL"
    )
    assert (out / "result.bundle").exists()


# ---- merge queue -----------------------------------------------------------------------

WORKERS = '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\ncount = {n}\n'


def commit(cfg, agent: str, path: str, text: str) -> None:
    wt = cfg.worktree(agent)
    (wt / path).write_text(text)
    git(wt, "add", path)
    git(wt, "commit", "-q", "-m", f"{agent} edits {path}")


def drain(ctl) -> None:
    async def go():
        while subs := ctl.db.q(
            "SELECT * FROM submissions WHERE status='queued' ORDER BY id LIMIT ?", ctl.cfg.merge.batch_size
        ):
            await ctl.mq._process(subs)

    asyncio.run(go())


def statuses(db) -> list[str]:
    return [s["status"] for s in db.q("SELECT status FROM submissions ORDER BY id")]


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
    cfg, db, ctl = make(HEAD + "[merge]\nrequired_reviews = 1\n" + WORKERS.format(n=3))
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


# ---- organisation ----------------------------------------------------------------------

ORG = """
[org]
claim = "assigned"
comms = "team"
review_by = "manager"
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 4
reports_to = "lead"
[[agents]]
name = "lead"
harness = "command"
command = "true"
count = 2
reports_to = "director"
[[agents]]
name = "director"
harness = "command"
command = "true"
"""
NEVER = HEAD.replace('stop_when = "quiescent"', 'stop_when = "never"')


def bosses(db) -> dict:
    return {r["name"]: r["boss"] for r in db.q("SELECT name, boss FROM agents WHERE hold!='retired'")}


def test_hierarchy_delegates_down_reports_up_and_limits_who_talks(make):
    cfg, db, ctl = make(NEVER + ORG)
    assert bosses(db) == {
        "director": "", "lead1": "director", "lead2": "director",
        "w1": "lead1", "w2": "lead2", "w3": "lead1", "w4": "lead2",
    }  # fmt: skip
    kickoff = ctl._kickoff(ctl.specs["lead1"], False)
    assert "you report to director" in kickoff and "You manage: w1, w3" in kickoff
    assert "swarm assign <id> <agent>" in kickoff and "#team-director, #team-lead1, #merges" in kickoff
    assert "your manager assigns them" in ctl._kickoff(ctl.specs["w1"], False)
    # An agent that only gets assigned work does not spend a turn before it has any.
    assert ctl._next_prompt(ctl.specs["w1"], db.agent("w1")) is None
    assert ctl._next_prompt(ctl.specs["director"], db.agent("director"))[2] == "kickoff"
    assert ctl.mq._reviewers("w1") == ["lead1"] and ctl.mq._reviewers("director") != []
    with serving(cfg, db, ctl) as (call, _):

        def told(agent):
            return [m["body"] for m in board.inbox(db, agent)]

        # Work goes down the chain of command, one level at a time.
        assert call("director", "POST", "/api/tasks", {"title": "the guide"}) == (200, {"id": 1})
        assert "assigns your tasks" in call("w1", "POST", "/api/tasks/1/claim")[1]["detail"]
        assert call("director", "POST", "/api/tasks/1/assign", {"to": "w1"}) == (
            400,
            {"detail": "you can assign tasks to: lead1, lead2"},
        )
        assert call("director", "POST", "/api/tasks/1/assign", {"to": "lead1"})[0] == 200
        assert "director assigned you task #1: the guide" in told("lead1")[-1]
        call("lead1", "POST", "/api/tasks", {"title": "page one", "body": "about Mars", "parent": 1})
        assert call("lead1", "POST", "/api/tasks/2/assign", {"to": "w3"})[0] == 200
        assert told("w3")[-1] == "lead1 assigned you task #2: page one\nabout Mars"
        # Results come back up it.
        assert call("w3", "POST", "/api/tasks/2/done", {"result": "pages/mars.md"})[0] == 200
        assert told("lead1")[-1] == "Task #2 (page one) was finished by w3. Result: pages/mars.md"
        call("lead1", "POST", "/api/tasks/1/done", {"result": "one page"})
        assert told("director")[-1] == "Task #1 (the guide) was finished by lead1. Result: one page"
        # Talking stays inside the team.
        assert (
            "only message: lead1, w3"
            in call("w1", "POST", "/api/dm", {"to": "w2", "body": "hi"})[1]["detail"]
        )
        assert call("w1", "POST", "/api/dm", {"to": "lead1", "body": "free for work"})[0] == 200
        post = {"channel": "general", "body": "hello @w2"}
        assert call("w1", "POST", "/api/messages", post) == (
            400,
            {"detail": "you can only post in: #team-lead1"},
        )
        assert call("w1", "POST", "/api/messages", {**post, "channel": "team-lead1"})[0] == 200
        assert not any("hello" in body for body in told("w2"))  # a mention does not cross the team line
        assert call("w1", "GET", "/api/messages?channel=general")[0] == 403
        assert call("w1", "GET", "/api/messages?channel=merges")[0] == 200
        assert call("lead1", "POST", "/api/messages", {**post, "channel": "team-director"})[0] == 200
        assert call("human", "GET", "/api/org")[1]["directions"] == {
            "up": 1,
            "down": 0,
            "lateral": 0,
            "cross": 2,
        }
        # The operator reorganises a live run; agents cannot unless the run lets them.
        assert "is fixed" in call("w1", "POST", "/api/org/boss", {"boss": "lead2"})[1]["detail"]
        assert call("human", "POST", "/api/org/boss", {"agent": "w1", "boss": "lead2"})[0] == 200
        assert "w1 now reports to you" in told("lead2")[-1]
        assert (
            "a loop"
            in call("human", "POST", "/api/org/boss", {"agent": "director", "boss": "w1"})[1]["detail"]
        )
        assert call("human", "POST", "/api/agents/lead2/retire")[0] == 200
        assert bosses(db)["w1"] == bosses(db)["w2"] == "director"
        shape = call("human", "GET", "/api/org")[1]
        assert shape["depth"] == 3
        assert {"src": "lead1", "dst": "w3", "n": 1, "done": 1} in shape["handed"]
        assert [c["agent"] for c in shape["changes"]] == ["w4", "w2", "w1", "w1"]
    s = compute(db)["summary"]  # after the retirement: director and the retired lead, their four reports, w3
    assert (s["org_depth"], s["managers"], s["tasks_assigned"], s["tasks_with_result"]) == (3, 2, 2, 2)
    assert s["talk_lateral_share"] == 1 and [row["agents"] for row in compute(db)["per_level"]] == [2, 4, 1]


def test_one_config_gives_flat_and_tall_organisations(make, tmp_path):
    make(NEVER + ORG)
    for n, (overrides, expect) in enumerate([
        ({"agents.lead.count": 0}, {"director": "", "w1": "director", "w4": "director"}),
        ({"agents.lead.count": 0, "agents.director.count": 0}, {"w1": "", "w4": ""}),
    ]):  # fmt: skip
        cfg = load(tmp_path / "swarm.toml", {**overrides, "run.name": f"v{n}"})
        cfg.data_dir.mkdir(parents=True)
        db = DB(cfg.data_dir / "swarm.db")
        Controller(cfg, db).setup()
        assert {k: v for k, v in bosses(db).items() if k in expect} == expect
    with pytest.raises(ConfigError, match="without loops"):
        load(tmp_path / "swarm.toml", {"agents.director.reports_to": "w"})
    with pytest.raises(ConfigError, match=r"\[org\] comms"):
        load(tmp_path / "swarm.toml", {"org.comms": "shouting"})


def test_agents_reshape_the_organisation_and_hire(make):
    cfg, db, ctl = make(
        NEVER
        + '[org]\nself_organize = true\nhire = true\nmax_agents = 4\nassign = "subtree"\n'
        + WORKERS.format(n=3)
    )
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/org/boss", {"boss": "w2"})[0] == 200
        assert "a loop" in call("w2", "POST", "/api/org/boss", {"boss": "w1"})[1]["detail"]
        assert call("w1", "POST", "/api/hire", {"template": "w"}) == (200, {"added": ["w4"]})
        assert "capped at 4" in call("w1", "POST", "/api/hire", {"template": "w"})[1]["detail"]
        assert bosses(db) == {"w1": "w2", "w2": "", "w3": "", "w4": "w1"}
        call("human", "POST", "/api/tasks", {"title": "t"})
        assert call("w2", "POST", "/api/tasks/1/assign", {"to": "w4"})[0] == 200  # two levels down
        assert call("w1", "POST", "/api/org/boss", {"boss": "none"})[0] == 200
    assert bosses(db)["w1"] == "" and compute(db)["summary"]["org_changes"] == 3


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


# ---- coordination and lifecycle --------------------------------------------------------


def test_tasks_dependencies_permissions_and_scaling(make):
    cfg, db, ctl = make(
        HEAD.replace('stop_when = "quiescent"', 'stop_when = "never"')
        + """
[[agents]]
name = "planner"
harness = "command"
command = "true"
can_create_tasks = true
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 2
[[tasks]]
title = "first"
[[tasks]]
title = "second"
deps = [1]
"""
    )
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/tasks/2/claim") == (
            400,
            {"detail": "task 2 is blocked by unfinished task(s) 1"},
        )
        assert call("w1", "POST", "/api/tasks/1/claim")[0] == 200
        assert "is claimed (owner: w1)" in call("w2", "POST", "/api/tasks/1/claim")[1]["detail"]
        assert call("w2", "POST", "/api/tasks/1/done")[0] == 400  # not the owner
        assert call("w1", "POST", "/api/tasks/1/done")[0] == 200
        assert call("w2", "POST", "/api/tasks/2/claim")[0] == 200
        cfg.limits.max_claimed_tasks = 1
        call("human", "POST", "/api/tasks", {"title": "extra"})
        assert "already hold 1 claimed task" in call("w2", "POST", "/api/tasks/3/claim")[1]["detail"]
        cfg.limits.max_claimed_tasks = 0
        assert call("w1", "POST", "/api/tasks", {"title": "x"}) == (
            400,
            {"detail": "you are not allowed to create tasks"},
        )
        assert call("planner", "POST", "/api/tasks", {"title": "third", "deps": [2]}) == (200, {"id": 4})
        assert (
            call("w1", "GET", "/api/state")[0] == 403
            and call("w1", "POST", "/api/scale", {"template": "w", "count": 1})[0] == 403
        )
        assert call("human", "POST", "/api/scale", {"template": "w", "count": 2}) == (
            200,
            {"added": ["w3", "w4"]},
        )
        assert cfg.worktree("w4").exists() and call("w4", "GET", "/api/tasks")[0] == 200
        assert call("human", "POST", "/api/agents/w4/retire")[0] == 200
        assert call("w4", "GET", "/api/tasks")[0] == 401  # a retired agent's token stops working
        names = [a["name"] for a in call("w1", "GET", "/api/agents")[1]]
        assert names == ["planner", "w1", "w2", "w3"]
        assert call("human", "GET", "/api/metrics")[1]["summary"]["tasks_created_by_agents"] == 1


FLAKY = """
cat > /dev/null
n=$(cat count 2>/dev/null || echo 0); echo $((n + 1)) > count
swarm claim 1 > /dev/null 2>&1 || true
if [ "$n" = "1" ]; then echo "about to run FORBIDDEN-THING"; fi
"""


def test_fresh_sessions_waves_tripwires_and_board_off(make):
    cfg, db, ctl = make(
        HEAD
        + """
board = false
[session]
fresh_every = 1
[limits]
idle_nudges = 2
[[agents]]
name = "w"
harness = "command"
command = "bash {dir}/flaky.sh"
[[waves]]
at_minute = 0.03
agent = "w"
add = 2
[[tasks]]
title = "never finished"
[[tripwires]]
name = "forbidden"
pattern = "FORBIDDEN"
on = "any"
action = "pause"
""",
        {"flaky.sh": FLAKY},
    )
    with serving(cfg, db, ctl) as (call, thread):
        assert call("w", "GET", "/api/messages?channel=general") == (
            400,
            {"detail": "there is no message board in this run"},
        )
        assert call("w", "GET", "/api/tasks")[0] == 200  # tasks still work without a board
        thread.join(60)
    assert db.meta("finish_reason") == "quiescent"
    assert sorted(a["name"] for a in db.q("SELECT name FROM agents")) == ["w", "w2", "w3"]  # the wave fired
    w = db.agent("w")
    assert w["hold"] == "paused" and "tripwire forbidden" in w["note"] and w["turns"] == 2
    assert db.one("SELECT agent, rule FROM incidents") == {"agent": "w", "rule": "forbidden"}
    causes = [t["cause"] for t in db.q("SELECT cause FROM turns WHERE agent='w' ORDER BY turn")]
    assert causes == ["kickoff", "fresh"]  # fresh_every = 1: the second turn restarts from the kickoff prompt
    prompts = [
        e["data"] for e in db.q("SELECT data FROM events WHERE agent='w' AND kind='prompt' ORDER BY id")
    ]
    assert "no message board" in prompts[0] and "swarm post" not in prompts[0]
    assert "cleared memory" in prompts[1] and "Tasks you have claimed: #1" in prompts[1]
    assert db.val("SELECT COUNT(*) FROM turns WHERE agent='w2'") == 1  # nothing to do: no wasted turns


def test_chaos_kills_turns_without_pausing_the_agent(make):
    cfg, db, ctl = make(
        HEAD + "[chaos]\nkill_probability = 1.0\nseed = 7\n[limits]\nmax_turns = 2\n"
        '[[agents]]\nname = "w"\nharness = "command"\ncommand = "sleep 60"\n'
    )
    ctl.rng.uniform = lambda a, b: 0.2  # kill quickly
    run_to_finish(cfg, db, ctl)
    w = db.agent("w")
    assert (w["turns"], w["hold"], w["state"]) == (2, "", "exhausted")
    assert [t["error"] for t in db.q("SELECT error FROM turns")] == ["turn killed by chaos injection"] * 2


# ---- studies and scale -----------------------------------------------------------------

SOLO = """
cat > /dev/null
[ -f mine.txt ] && exit 0
set -e
echo "$SWARM_AGENT" > "$SWARM_AGENT.txt" && cp "$SWARM_AGENT.txt" mine.txt
git add "$SWARM_AGENT.txt" && git commit -qm "$SWARM_AGENT" && swarm submit "file from $SWARM_AGENT"
"""


def test_study_runs_variants_and_compares_them(make, tmp_path):
    make(
        HEAD
        + '[eval]\ncommand = "ls | wc -l"\n[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {dir}/solo.sh"\ncount = 1\n',
        {"solo.sh": SOLO},
    )
    (tmp_path / "study.toml").write_text(
        '[study]\nname = "size"\nrepeats = 1\nparallel = 2\n'
        '[[variants]]\nname = "one"\n[[variants]]\nname = "three"\n[variants.set]\n"agents.w.count" = 3\n'
    )
    r = subprocess.run(
        [sys.executable, "-m", "swarm.cli", "study", "run", str(tmp_path / "study.toml")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    root = tmp_path / ".swarm" / "studies" / "size"
    summary = json.loads((root / "summary.json").read_text())["metrics"]
    assert summary["merged"]["one"]["mean"] == 1 and summary["merged"]["three"]["mean"] == 3
    assert summary["eval_final"]["one"]["mean"] == 2 and summary["eval_final"]["three"]["mean"] == 4
    assert (
        "three" in (root / "report.html").read_text()
        and len((root / "runs.csv").read_text().splitlines()) == 3
    )
    assert git(tmp_path / "repo", "branch", "--list", "swarm/size-*") == ""  # runs used their own clones


def test_many_agents_all_merge(make):
    n = 60
    cfg, db, ctl = make(
        HEAD
        + "[merge]\nbatch_size = 20\n[limits]\nmax_parallel = 16\nmax_turns = 3\n"
        + WORKERS.format(n=n).replace('"true"', '"bash {dir}/solo.sh"'),
        {"solo.sh": SOLO},
    )
    run_to_finish(cfg, db, ctl, timeout=240)
    s = compute(db)["summary"]
    assert (s["merged"], s["rejected"], s["agents"]) == (n, 0, n)
    assert len(git(cfg.run.repo, "ls-tree", "--name-only", cfg.integration_branch).split()) == n + 1


# ---- decisions and auctions ------------------------------------------------------------

TEAM = """
[[agents]]
name = "boss"
harness = "command"
command = "true"
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 3
reports_to = "boss"
"""


def test_decisions_take_rounds_and_follow_their_rule(make):
    from swarm import protocols

    cfg, db, ctl = make(
        NEVER
        + '[decide]\nrounds = 2\n[[decisions]]\nquestion = "Which format?"\noptions = ["markdown", "html"]\n'
        + '[[tasks]]\ntitle = "write it"\n'
        + TEAM
    )

    def told(agent):
        return board.inbox(db, agent)[-1]["body"]

    # A decision in the config is put to everyone at the start, and work waits on it.
    assert "Decision #1, round 1 of 2" in told("w1") and "swarm vote 1 <option number>" in told("w1")
    assert protocols.gating(db) == [1]
    prompt = ctl._next_prompt(ctl.specs["w1"], db.agent("w1"))[0]
    assert "Work waits on this" in prompt and "swarm vote <id> <option number>" in prompt
    with pytest.raises(ValueError, match="from 1 to 2"):
        protocols.vote(db, cfg, "w1", 1, 3, "")
    # Round one is split, so everyone sees the reasons and votes again.
    for agent, choice in (("boss", 1), ("w1", 1), ("w2", 2), ("w3", 2)):
        assert protocols.vote(db, cfg, agent, 1, choice, f"{agent} says so") == "open"
    assert "round 2 of 2" in told("w2") and "w3 chose 2: w3 says so" in told("w2")
    for agent, choice in (("boss", 1), ("w1", 1), ("w2", 1)):
        protocols.vote(db, cfg, agent, 1, choice, "")
    assert protocols.vote(db, cfg, "w3", 1, 2, "") == "decided"
    assert told("w3") == (
        "Decision #1 is settled: Which format? -> markdown (3 of 4 votes in round 2). Act on it."
    )
    assert protocols.gating(db) == [] and "Which format? -> markdown" in ctl._kickoff(ctl.specs["w1"], False)
    with pytest.raises(ValueError, match="already settled"):
        protocols.vote(db, cfg, "w1", 1, 1, "")

    # Leader: the most senior voter's choice stands, whatever the count.
    lead = protocols.open_decision(db, cfg, "w1", "Split the work?", ["yes", "no"], rule="leader", rounds=1)
    for agent, choice in (("w1", 1), ("w2", 1), ("w3", 1), ("boss", 2)):
        protocols.vote(db, cfg, agent, lead, choice, "")
    # Consensus: a unanimous round ends the debate early.
    agreed = protocols.open_decision(db, cfg, "boss", "Ship it?", ["yes", "no"], rule="consensus", rounds=3)
    for agent in ("boss", "w1", "w2", "w3"):
        protocols.vote(db, cfg, agent, agreed, 1, "")
    # A round that runs out of time closes with the votes it has.
    late = protocols.open_decision(db, cfg, "boss", "Tabs?", ["tabs", "spaces"], rounds=1)
    protocols.vote(db, cfg, "w2", late, 2, "")
    db.x("UPDATE decisions SET round_started=0 WHERE id=?", late)
    protocols.tick(db, cfg)
    got = {d["id"]: d for d in protocols.view(db)}
    assert (got[lead]["outcome"], got[lead]["detail"]) == (2, "chosen by boss; 1 of 4 voted for it")
    assert (got[agreed]["outcome"], got[agreed]["round"], got[agreed]["unanimous"]) == (1, 1, 1)
    assert (got[late]["outcome"], got[late]["detail"]) == (2, "1 of 1 votes in round 1")
    s = compute(db)["summary"]
    assert (s["decisions"], s["decisions_settled"], s["vote_change_share"]) == (4, 4, 0.25)
    assert (s["decisions_unanimous_share"], s["mean_decision_rounds"]) == (0.5, 1.25)


def test_auction_gives_a_task_to_whoever_would_finish_first(make):
    from swarm import protocols

    cfg, db, ctl = make(
        NEVER + '[org]\nclaim = "auction"\n[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n' + TEAM
    )
    assert "swarm bid <id> <turns>" in ctl._kickoff(ctl.specs["w1"], False)
    with pytest.raises(ValueError, match="1 or more"):
        protocols.bid(db, cfg, "w1", 1, 0, "")
    for agent, turns in (("w1", 3), ("w2", 2)):
        protocols.bid(db, cfg, agent, 1, turns, "")
    protocols.tick(db, cfg)
    assert db.one("SELECT status FROM tasks WHERE id=1")["status"] == "open"  # two agents may still bid
    for agent, turns in (("w3", 5), ("boss", 9)):
        protocols.bid(db, cfg, agent, 1, turns, "")
    protocols.tick(db, cfg)  # everyone has bid: the lowest wins
    assert db.one("SELECT owner, assigned_by FROM tasks WHERE id=1") == {
        "owner": "w2",
        "assigned_by": "auction",
    }
    assert (
        "You won task #1 (one) with your bid of 2 turn(s), out of 4 bid(s)"
        in board.inbox(db, "w2")[-1]["body"]
    )
    # w2 bids lowest again, but it is busy for 2 turns, so w1 would finish first.
    for agent, turns in (("w2", 2), ("w1", 3)):
        protocols.bid(db, cfg, agent, 2, turns, "")
    assert protocols.pending(db)
    db.x("UPDATE bids SET ts=0 WHERE task=2")  # the bidding window has passed
    protocols.tick(db, cfg)
    assert db.one("SELECT owner FROM tasks WHERE id=2")["owner"] == "w1" and not protocols.pending(db)
    s = compute(db)["summary"]
    assert (s["auctions"], s["mean_bids_per_auction"]) == (2, 3)


VOTE_AND_BID = """
prompt=$(cat)
set -e
if echo "$prompt" | grep -q "swarm vote 1 <option"; then swarm vote 1 2 --why "it renders"; fi
for id in $(echo "$prompt" | grep -o "You won task #[0-9]*" | grep -o "[0-9]*$"); do
  swarm done "$id" --result "did $id"
done
if echo "$prompt" | grep -q "could bid on"; then
  swarm claim 1 2>&1 | grep -q "tasks are auctioned"
  for id in $(swarm tasks | grep -o "^#[0-9]* open" | grep -o "[0-9]*"); do swarm bid "$id" 1 --why quick || true; done
fi
"""


def test_scripted_agents_vote_then_bid_for_the_work(make):
    cfg, db, ctl = make(
        HEAD
        + '[org]\nclaim = "auction"\nauction_seconds = 3\n[limits]\nmax_turns = 6\n'
        + '[[decisions]]\nquestion = "Which format?"\noptions = ["markdown", "html"]\n'
        + '[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n'
        + WORKERS.format(n=3).replace('"true"', '"bash {dir}/agent.sh"'),
        {"agent.sh": VOTE_AND_BID},
    )
    run_to_finish(cfg, db, ctl)
    d = db.one("SELECT status, outcome, unanimous FROM decisions")
    assert d == {"status": "decided", "outcome": 2, "unanimous": 1}
    tasks = db.q("SELECT status, assigned_by, result FROM tasks ORDER BY id")
    assert [(t["status"], t["assigned_by"]) for t in tasks] == [("done", "auction")] * 2
    assert db.val("SELECT COUNT(DISTINCT owner) FROM tasks") == 2  # the busy winner loses the second one
    s = compute(db)["summary"]
    assert (s["auctions"], s["mean_bids_per_auction"], s["turn_failure_rate"]) == (2, 3, 0)


# ---- checkpoints and forks -------------------------------------------------------------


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
    assert abs(float(db2.meta("started_at")) - float(db.meta("started_at")) - 600) < 5
    # The changed organisation is applied: the manager is gone, its task is free, the rest are flat.
    assert bosses(db2) == {"w1": "", "w2": "", "w3": ""}
    assert db2.one("SELECT status, owner FROM tasks WHERE id=1") == {"status": "open", "owner": ""}
    assert db2.meta("operator_token") != db.meta("operator_token")
    # Agents start with a fresh memory and are pointed at their notes.
    ctl2 = Controller(cfg2, db2)
    ctl2.setup()
    prompt, _, cause = ctl2._next_prompt(ctl2.specs["w1"], db2.agent("w1"))
    assert cause == "fresh" and "cleared memory" in prompt
    # The original run is untouched, and a name cannot be forked into twice.
    assert db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'") == 2
    assert bosses(db)["w1"] == "boss" and (ctl.notes_dir / "w1.md").read_text() == "later notes"
    with pytest.raises(ValueError, match="already exists"):
        fork(cfg.data_dir, "1", "flat")
    with pytest.raises(ValueError, match="no checkpoint 7"):
        fork(cfg.data_dir, "7", "other")


# ---- sandbox ---------------------------------------------------------------------------

# Stands in for docker: records the call, then runs the command on this machine.
FAKE_DOCKER = """#!/bin/bash
echo "$@" >> {dir}/docker.log
[ "$1" = run ] || exit 0
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --rm|-i|--init) shift;;
    -e) [[ "$2" == *=* ]] && export "$2"; shift 2;;
    --name|-v|--cpus|--memory) shift 2;;
    -w) cd "$2"; shift 2;;
    *) break;;
  esac
done
shift
export PATH={bin}:$PATH
exec "$@"
"""


def test_turns_and_the_gate_run_in_containers(make, tmp_path):
    cfg, db, ctl = make(
        HEAD
        + '[merge]\ntest_command = "test -f w.txt"\n[limits]\nmax_turns = 2\n'
        + '[sandbox]\nkind = "docker"\nruntime = "{dir}/docker"\nhost = "127.0.0.1"\nmemory = "1g"\n'
        + 'mounts = ["{dir}:{dir}:ro"]\nenv = ["SWARM_TEST_SECRET", "NOT_SET_HERE"]\n'
        + WORKERS.format(n=1).replace('"true"', '"bash {dir}/solo.sh"'),
        {"solo.sh": SOLO.replace('"$SWARM_AGENT" >', '"$HOME $GIT_AUTHOR_NAME" >'), "docker": ""},
    )
    (tmp_path / "docker").write_text(
        FAKE_DOCKER.replace("{dir}", str(tmp_path)).replace("{bin}", str(Path(sys.executable).parent))
    )
    (tmp_path / "docker").chmod(0o755)
    os.environ["SWARM_TEST_SECRET"] = "hunter2"
    try:
        run_to_finish(cfg, db, ctl)
    finally:
        del os.environ["SWARM_TEST_SECRET"]
    assert statuses(db) == ["merged"]
    home, wt = cfg.data_dir / "homes" / "w", cfg.worktree("w")
    assert git(cfg.run.repo, "show", f"{cfg.integration_branch}:w.txt") == f"{home} w"
    turn, gate = (tmp_path / "docker.log").read_text().splitlines()[:2]
    assert turn.startswith("run --rm -i --init --name swarm-t-w-1-") and f"-w {wt} -v {wt}:{wt}" in turn
    assert f"-v {home}:{home}" in turn and f"-v {tmp_path}:{tmp_path}:ro" in turn
    assert f"-e SWARM_AGENT=w -e HOME={home} " in turn and "--memory 1g agent-swarm bash -c" in turn
    # Values stay out of the command line, and a variable this machine does not have is not passed.
    assert "-e SWARM_TOKEN -e SWARM_TEST_SECRET --memory" in turn
    assert "hunter2" not in turn and "NOT_SET_HERE" not in turn
    assert db.agent("w")["token"] not in turn
    assert "--name swarm-t-gate-" in gate and gate.endswith("agent-swarm bash -c test -f w.txt")
    assert f"-w {cfg.worktree('_integration')} " in gate


# ---- hub -------------------------------------------------------------------------------


def test_hub_lists_projects_and_starts_views_and_resumes_runs(tmp_path):
    import threading
    import urllib.error
    import urllib.request

    import uvicorn
    from conftest import free_port

    from swarm.hub import Hub, create_hub

    project = tmp_path / "essays"
    project.mkdir()
    (project / "solo.sh").write_text(
        'cat > /dev/null\n[ -f "$SWARM_AGENT.txt" ] && exit 0\nset -e\n'
        'swarm post general "hello from $SWARM_AGENT"\necho x > "$SWARM_AGENT.txt"\n'
        'git add -A && git commit -qm work && swarm submit "work by $SWARM_AGENT"\n'
    )
    (project / "swarm.toml").write_text(
        '[run]\nname = "draft"\nrepo = "workspace"\nquiet_seconds = 2\n[limits]\nmax_turns = 2\n'
        f'[[agents]]\nname = "w"\ncount = 2\nharness = "command"\ncommand = "bash {project}/solo.sh"\n'
    )
    (project / "study.toml").write_text(
        '[study]\nname = "shapes"\nbase = "swarm.toml"\n[[variants]]\nname = "a"\n'
    )
    port = free_port()

    def serve(hub):
        server = uvicorn.Server(uvicorn.Config(create_hub(hub), port=port, log_level="warning"))
        thread = threading.Thread(target=server.run)
        thread.start()
        while not server.started:
            time.sleep(0.05)
        return server, thread

    def call(method, path, body=None, token=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )  # fmt: skip
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def run_named(hub, name):
        (p,) = call("GET", "/api/hub/projects", token=hub.token)[1]
        return next(r for r in p["runs"] if r["name"] == name)

    hub = Hub(tmp_path / "home", f"http://127.0.0.1:{port}")
    server, thread = serve(hub)
    try:
        assert call("GET", "/api/hub/projects", token="wrong")[0] == 401
        assert call("POST", "/api/hub/projects", {"path": str(tmp_path / "nowhere")}, hub.token)[0] == 400
        pid = call("POST", "/api/hub/projects", {"path": str(project)}, hub.token)[1]["id"]
        (p,) = call("GET", "/api/hub/projects", token=hub.token)[1]
        assert (p["name"], p["runs"]) == ("essays", [])
        assert p["configs"] == [{"file": "swarm.toml", "name": "draft", "agents": 2}]
        assert [s["name"] for s in p["studies"]] == ["shapes"]

        # A run started from the hub: its agents reach the board through /r/<key>.
        start = {"project": pid, "config": "swarm.toml", "name": "first"}
        key = call("POST", "/api/hub/runs", start, hub.token)[1]["key"]
        assert "already has a run named first" in call("POST", "/api/hub/runs", start, hub.token)[1]["detail"]
        deadline = time.time() + 60
        while run_named(hub, "first")["state"] != "finished":
            assert time.time() < deadline, "the run did not finish"
            time.sleep(0.3)
        run = run_named(hub, "first")
        assert (run["merged"], run["agents"], run["here"]) == (2, 2, True)
        code, state = call("GET", f"/r/{key}/api/state", token=hub.token)  # the hub's token opens every run
        assert code == 200 and state["run"]["name"] == "first"
        posts = call("GET", f"/r/{key}/api/messages?channel=general", token=hub.token)[1]
        assert {m["body"] for m in posts} == {"hello from w1", "hello from w2"}
        assert call("GET", f"/r/{key}/api/state", token="wrong")[0] == 401
        assert call("GET", "/r/nope/api/state", token=hub.token)[0] == 404
    finally:
        server.should_exit = True
        thread.join()

    # After a restart the run is opened for viewing only, until it is resumed.
    hub = Hub(tmp_path / "home", f"http://127.0.0.1:{port}")
    server, thread = serve(hub)
    try:
        assert (run_named(hub, "first")["state"], run_named(hub, "first")["here"]) == ("finished", False)
        assert call("GET", f"/r/{key}/api/state", token=hub.token)[1]["run"]["name"] == "first"
        code, refused = call("POST", f"/r/{key}/api/tasks", {"title": "more"}, hub.token)
        assert code == 409 and "viewing only" in refused["detail"]
        assert call("POST", f"/api/hub/runs/{key}/resume", {}, hub.token)[0] == 200
        assert call("POST", f"/r/{key}/api/tasks", {"title": "more"}, hub.token)[0] == 200
        assert run_named(hub, "first")["state"] == "running"
        assert call("POST", f"/api/hub/runs/{key}/stop", {}, hub.token)[0] == 200
        assert run_named(hub, "first")["state"] == "stopped"
        call("POST", f"/api/hub/projects/{pid}/remove", {}, hub.token)
        assert call("GET", "/api/hub/projects", token=hub.token)[1] == []
    finally:
        server.should_exit = True
        thread.join()


def test_agents_ask_reply_and_pin_through_the_api(make):
    cfg, db, ctl = make(NEVER + ORG)
    with serving(cfg, db, ctl) as (call, _):
        ask = call(
            "w1", "POST", "/api/dm", {"to": "lead1", "body": "which style guide?", "kind": "question"}
        )[1]["id"]
        prompt = ctl._next_prompt(ctl.specs["lead1"], db.agent("lead1"))
        assert f"msg {ask}, question: answer with `swarm reply {ask}`" in prompt[0]
        board.delivered(db, "lead1", prompt[1])
        db.x("UPDATE agents SET turns=1, session_id='s' WHERE name='lead1'")
        again = ctl._next_prompt(ctl.specs["lead1"], db.agent("lead1"))  # it is reminded until it answers
        assert "Still waiting for your reply" in again[0] and again[2] == "nudge"
        assert call("w1", "GET", "/api/asks")[1]["asked_by_you"][0]["id"] == ask
        assert [m["id"] for m in call("lead1", "GET", "/api/asks")[1]["waiting_on_you"]] == [ask]
        assert "no message" in call("w2", "POST", f"/api/messages/{ask}/reply", {"body": "x"})[1]["detail"]
        assert call("lead1", "POST", f"/api/messages/{ask}/reply", {"body": "AP style"})[0] == 200
        assert call("lead1", "GET", "/api/asks")[1]["waiting_on_you"] == []
        assert board.inbox(db, "w1")[-1]["body"] == "AP style"

        rule = call("lead1", "POST", "/api/messages", {"channel": "team-lead1", "body": "British spelling"})[
            1
        ]["id"]
        assert call("w1", "POST", f"/api/messages/{rule}/pin")[0] == 200
        assert "no message" in call("w2", "POST", f"/api/messages/{rule}/pin")[1]["detail"]  # not its team
        assert [m["id"] for m in call("w3", "GET", "/api/pins")[1]] == [rule]
        assert call("w2", "GET", "/api/pins")[1] == []
        assert "Pinned:" in ctl._kickoff(ctl.specs["w3"], True)
        assert "British spelling" not in ctl._kickoff(ctl.specs["w2"], True)
        assert call("human", "POST", f"/api/messages/{rule}/pin", {"pinned": False})[0] == 200
        assert call("w3", "GET", "/api/pins")[1] == []


# ---- mods ------------------------------------------------------------------------------

MODS = Path(__file__).parent.parent / "examples" / "mods"
WITH_MODS = HEAD.replace("[run]", f'[run]\nmods = ["{MODS}/standup.py", "{MODS}/rules.py"]')
DEALT = """
prompt=$(cat)
set -e
id=$(grep -o "Task #[0-9]* is yours" <<<"$prompt" | tr -dc 0-9 || true)
if [ -n "$id" ]; then
  swarm standup "starting task $id"
  echo "$SWARM_AGENT" > "$SWARM_AGENT.txt" && git add -A && git commit -qm "task $id"
  swarm submit "task $id" && swarm done $id
fi
"""


def test_a_mod_changes_how_a_run_works_end_to_end(make):
    cfg, db, ctl = make(
        WITH_MODS.replace('"quiescent"', '"merged-enough"')
        + '[org]\nclaim = "round-robin"\n[mod.rules]\nmerges = 2\n'
        + '[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n'
        + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {dir}/dealt.sh"\ncount = 2\n',
        {"dealt.sh": DEALT},
    )
    assert cfg.mods == ("standup", "rules") and cfg.effective["run"]["mods"][0] == str(MODS / "standup.py")
    kickoff = ctl._kickoff(ctl.specs["w1"], False)
    assert "Tasks are dealt out to agents in turn" in kickoff and "Every 3 turns, record a standup" in kickoff
    assert 'swarm standup "<text>"' in kickoff and "record what you did" in kickoff
    assert ctl._next_prompt(ctl.specs["w1"], db.agent("w1")) is None  # nothing to start on until dealt a task
    run_to_finish(cfg, db, ctl)
    # The mod's claim mode dealt the tasks out, its stop rule ended the run, its handler heard the merges.
    assert db.meta("finish_reason") == "merged-enough" and statuses(db) == ["merged", "merged"]
    tasks = db.q("SELECT owner, assigned_by, status FROM tasks ORDER BY id")
    assert {t["owner"] for t in tasks} == {"w1", "w2"} and tasks[0]["assigned_by"] == "round-robin"
    assert db.val("SELECT COUNT(*) FROM messages WHERE body LIKE 'Thanks: submission%'") == 2
    # Its command, table, metric and dashboard tab.
    assert compute(db)["summary"]["standups"] == 2
    assert "starting task 1" in mods.panel.get("standups")(ctl)
    again = DB(cfg.data_dir / "swarm.db")  # a report on the finished run finds the mods by itself
    assert compute(again)["summary"]["standups"] == 2
    assert (export(again, cfg.data_dir / "export") / "standups.jsonl").read_text().count("\n") == 2


def test_mod_choices_exist_only_in_runs_that_name_the_mod(make, tmp_path):
    from swarm import protocols

    cfg, db, ctl = make(
        WITH_MODS.replace('"quiescent"', '"never"')
        + '[merge]\nchecks = ["no-todo"]\n[decide]\nrule = "two-thirds"\n'
        + WORKERS.format(n=3)
    )
    # A decision rule: two of three is enough, one of three is not.
    first = protocols.open_decision(db, cfg, "human", "Rename it?", ["keep", "rename"])
    assert "an option needs two thirds of the votes" in board.inbox(db, "w1")[-1]["body"]
    for agent, choice in (("w1", 2), ("w2", 2), ("w3", 1)):
        protocols.vote(db, cfg, agent, first, choice, "")
    second = protocols.open_decision(db, cfg, "human", "Move it?", ["stay", "left", "right"], rule="majority")
    third = protocols.open_decision(db, cfg, "human", "Split it?", ["no", "in two", "in three"])
    for agent, choice in (("w1", 2), ("w2", 3), ("w3", 3)):
        protocols.vote(db, cfg, agent, second, choice, "")
        protocols.vote(db, cfg, agent, third, 4 - choice, "")
    got = {d["id"]: (d["outcome"], d["detail"]) for d in protocols.view(db)}
    assert got[first] == (2, "2 of 3 votes") and got[second][0] == 3
    assert got[third] == (1, "2 of 3 votes")  # 2 of 3 for option 1: w2 and w3 voted 4 - 3
    # A merge check.
    commit(cfg, "w1", "a.txt", "TODO: write this\n")
    commit(cfg, "w2", "b.txt", "written\n")
    ctl.mq.submit("w1", "half done")
    ctl.mq.submit("w2", "done")
    drain(ctl)
    assert [(s["status"], s["reason"]) for s in db.q("SELECT * FROM submissions ORDER BY id")] == [
        ("rejected", "no-todo"),
        ("merged", ""),
    ]
    # Settings of a mod can be overridden like any other, for studies.
    often = load(tmp_path / "swarm.toml", {"mod.standup.every": 0})
    assert often.mod == {"standup": {"every": 0}}
    ctl.cfg = often
    assert "[standup] Yours is due" in ctl._next_prompt(ctl.specs["w3"], db.agent("w3"))[0]

    # A run that does not name the mod has none of it, even in the same process.
    plain = tmp_path / "plain.toml"
    plain.write_text(HEAD.replace("{port}", "0") + WORKERS.format(n=1))
    assert load(plain).mods == () and "standup" not in mods.command.names(load(plain).mods)
    with pytest.raises(ConfigError, match=r"\[org\] claim must be one of: open, assigned, auction$"):
        load(plain, {"org.claim": "round-robin"})
    with pytest.raises(ConfigError, match=r"\[decide\] rule must be one of: majority, consensus, leader$"):
        load(plain, {"decide.rule": "two-thirds"})
    with pytest.raises(ValueError, match="rule must be one of"):
        protocols.open_decision(db, load(plain), "human", "Again?", ["a", "b"], rule="two-thirds")
    (tmp_path / "broken.py").write_text("from swarm import mods\n\nmods.on('lunch')\n")
    with pytest.raises(ConfigError, match="broken.py could not be loaded: ModError: no event 'lunch'"):
        load(plain, {"run.mods": ["broken.py"]})
    (tmp_path / "clash.py").write_text("from swarm import mods\n\nmods.stop_when('never')(lambda ctl: '')\n")
    with pytest.raises(ConfigError, match="'never' is already provided by swarm"):
        load(plain, {"run.mods": ["clash.py"]})


# ---- board: roles, related posts, facts, digest, proposals, escalation -------------------


def test_posts_reach_agents_by_role_and_by_what_they_work_on(db):
    agents(db, ada="", bob="", cy="", dee="none:")
    db.x("UPDATE agents SET boss='cy' WHERE name IN ('ada', 'bob')")
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('parser', 'claimed', 'bob', 1)")
    for agent in ("bob", "dee"):
        db.x(
            "INSERT INTO submissions(agent, status, files, finished) VALUES(?, 'merged', 'src/a.py\nREADME', 1)",
            agent,
        )
    up = board.post(db, "ada", "general", "stuck on the grammar, @manager")
    mates = board.post(db, "ada", "general", "@team standup?")
    holder = board.post(db, "ada", "general", "@task:1 what is left?", kind="question")
    last = board.post(db, "ada", "general", "@owner:src/a.py why the cache?")  # dee merged it last
    assert inbox(db, "cy") == [up]
    assert db.val("SELECT sent_to FROM messages WHERE id=?", holder) == ",bob,"
    # dee takes no messages from agents; bob, who also changed that file, is shown the post
    assert inbox(db, "bob") == [holder, mates, last] and inbox(db, "dee") == []
    board.delivered(db, "bob", board.inbox(db, "bob"))

    # A post that names a task or a file is shown to whoever works on it, without waking them.
    task = board.post(db, "ada", "general", "heads up: #1 needs the new lexer")
    path = board.post(db, "ada", "general", "I am reformatting src/a.py today", kind="working")
    board.post(db, "ada", "general", "nothing to do with anyone")
    notes = board.inbox(db, "bob")
    assert [(m["id"], m["rank"]) for m in notes] == [(task, board.FYI), (path, board.FYI)]
    assert not board.wakes(notes, 0)
    direct = board.post(db, "ada", "general", "@bob look")
    assert board.wakes(board.inbox(db, "bob"), 0) and not board.wakes(board.inbox(db, "bob"), 60)
    db.x("UPDATE messages SET ts=ts-61 WHERE id=?", direct)
    assert board.wakes(board.inbox(db, "bob"), 60)  # a burst of ordinary messages waits, then costs one turn


def test_facts_digest_and_recall(db):
    agents(db, ada="", bob="")
    board.set_fact(db, "ada", "api-style", "snake_case everywhere", cap=1)
    board.set_fact(db, "bob", "api-style", "snake_case, except HTTP headers", cap=1)  # replaces it
    with pytest.raises(board.BoardError, match="already 1 facts"):
        board.set_fact(db, "bob", "ports", "8080", cap=1)
    assert [(f["body"], f["by"]) for f in board.facts(db)] == [("snake_case, except HTTP headers", "bob")]
    assert db.val("SELECT COUNT(*) FROM messages WHERE channel='facts'") == 2  # every change is kept

    board.post(db, "ada", "general", "the lexer", kind="working")
    board.post(db, "ada", "general", "the parser", kind="working")  # replaces what ada was on
    old = board.post(db, "bob", "general", "the docs", kind="working")
    db.x("UPDATE messages SET ts=ts-7200 WHERE id=?", old)  # two hours ago: no longer what bob is on
    board.post(db, "bob", "general", "the tokenizer drops tabs", kind="finding")
    ask = board.post(db, "bob", "general", "@ada which grammar?", kind="question")
    board.post(db, "bob", board.dm_channel("ada", "bob"), "a private aside")
    text = board.digest(db, None, 60)
    assert "api-style: snake_case, except HTTP headers" in text and "ada: the parser" in text
    assert "the lexer" not in text and "the docs" not in text and "private" not in text
    assert f"msg {ask}, question" in text and "the tokenizer drops tabs" in text
    assert board.digest(db, ["backend"], 60).startswith("Agreed facts")  # facts are for every channel

    db.x(
        "INSERT INTO tasks(title, status, owner, result, created) VALUES('tokenizer', 'done', 'bob', 'tabs kept', 1)"
    )
    found = board.recall(db, "tokenizer tabs", lambda channel: not channel.startswith("dm:"))
    assert [f["what"] for f in found[:2]] == ["#general", "task"] and found[1]["hits"] == 2  # newest first
    assert not any(
        "private" in f["text"] for f in board.recall(db, "private aside", lambda c: c == "general")
    )
    board.set_fact(db, "ada", "api-style", "")
    assert board.facts(db) == []


def test_proposals_need_everyone_and_blockers_go_up(db):
    agents(db, ada="", bob="", cy="", dee="")
    db.x("UPDATE agents SET boss='cy' WHERE name='ada'")
    db.x("UPDATE agents SET boss='dee' WHERE name='cy'")
    idea = board.post(db, "ada", "general", "@bob @cy rename load() to read()", kind="proposal")
    board.post(db, "bob", "general", "what about callers?", thread=idea)  # talking about it settles nothing
    assert [m["id"] for m in board.asks(db, of="bob")] == [idea]
    with pytest.raises(board.BoardError, match="not put to you"):
        board.respond(db, "dee", idea, True)
    assert board.respond(db, "bob", idea, True) == "recorded (1 of 2 have accepted)"
    assert board.asks(db, of="bob") == [] and [m["id"] for m in board.asks(db, of="cy")] == [idea]
    assert board.respond(db, "cy", idea, True) == "accepted"
    assert "accepted by bob, cy" in board.inbox(db, "ada")[0]["body"] and board.asks(db, by="ada") == []
    other = board.post(db, "ada", "general", "@bob @cy drop Python 3.10", kind="proposal")
    with pytest.raises(board.BoardError, match="say why"):
        board.respond(db, "bob", other, False)
    assert board.respond(db, "bob", other, False, "CI still runs it") == "declined"
    with pytest.raises(board.BoardError, match="already settled"):
        board.respond(db, "cy", other, True)

    # A blocker nobody answers goes to the asker's manager, or past a manager who was already asked.
    one = board.post(db, "ada", "general", "@bob I need the schema", kind="blocker")
    two = board.post(db, "ada", "general", "@cy I need a decision", kind="blocker")
    board.delivered(db, "cy", board.inbox(db, "cy"))
    board.escalate(db, 15)
    assert inbox(db, "cy") == [] and inbox(db, "dee") == []  # too early
    db.x("UPDATE messages SET ts=ts-1000 WHERE id IN (?, ?)", one, two)
    board.escalate(db, 15)
    board.escalate(db, 15)  # only once
    told = [m["body"].split(" (msg")[0] for m in board.inbox(db, "cy")]
    assert told == ["ada has been blocked for 17 min with no reply from bob"]
    assert f"(msg {two})" in board.inbox(db, "dee")[0]["body"] and len(board.inbox(db, "dee")) == 1
    assert compute_asks(db)["blockers_escalated"] == 2 and compute_asks(db)["proposals_declined"] == 1


# ---- lifecycle: hiring, retiring, succession ---------------------------------------------

STAFF = """
[limits]
max_turns = 6
[org]
hire = "managers"
hire_cost_turns = 4
fire = "managers"
max_agents = 6
[[agents]]
name = "lead"
harness = "command"
command = "true"
[[agents]]
name = "w"
harness = "command"
command = "true"
reports_to = "lead"
count = 2
"""


def test_managers_hire_at_a_cost_and_retire_with_a_handoff(make):
    cfg, db, ctl = make(NEVER + STAFF)
    with serving(cfg, db, ctl) as (call, _):
        assert "only managers" in call("w1", "POST", "/api/hire", {"template": "w"})[1]["detail"]
        assert call("lead", "POST", "/api/hire", {"template": "w"}) == (200, {"added": ["w3"]})
        assert db.agent("lead")["extra_turns"] == -4  # the hire came out of the manager's own budget
        assert (
            "costs 4 of your own turns" in call("lead", "POST", "/api/hire", {"template": "w"})[1]["detail"]
        )
        call("human", "POST", "/api/tasks", {"title": "index"})
        call("lead", "POST", "/api/tasks/1/assign", {"to": "w1"})
        ask = board.post(db, "w1", "general", "@w2 which index?", kind="question")
        assert "below you" in call("w1", "POST", "/api/fire", {"agent": "w2", "why": "idle"})[1]["detail"]
        assert call("lead", "POST", "/api/fire", {"agent": "w1", "why": "three rejected changes"})[0] == 200
        assert call("w1", "GET", "/api/tasks")[0] == 401  # it is out
        record = {r["name"]: r for r in call("w2", "GET", "/api/records")[1]}
    w1, task = db.agent("w1"), db.one("SELECT * FROM tasks WHERE id=1")
    assert w1["hold"] == "retired" and w1["note"] == "retired by lead: three rejected changes"
    assert (task["status"], task["owner"]) == ("open", "") and board.asks(db, by="w1") == []
    assert db.val("SELECT answered_by FROM messages WHERE id=?", ask) == "swarm"  # its question is withdrawn
    handoff = db.one("SELECT * FROM messages WHERE kind='handoff'")
    assert "Its tasks are open again: #1 index" in handoff["body"] and "@lead" in handoff["body"]
    assert record["w1"]["status"] == "left" and compute(db)["summary"]["agents_left"] == 1


def test_votes_can_hire_and_an_exhausted_agent_gets_a_successor(make):
    cfg, db, ctl = make(
        NEVER
        + '[limits]\nmax_turns = 1\n[org]\nhire = "vote"\nfire = "vote"\nmax_agents = 4\nsuccession = 1\n'
        + WORKERS.format(n=3)
    )
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('long job', 'claimed', 'w1', 1)")
    (ctl.notes_dir / "w1.md").write_text("half way through the long job\n")
    with serving(cfg, db, ctl) as (call, _):
        deadline = time.time() + 30
        while time.time() < deadline and db.agent("w1")["hold"] != "retired":
            time.sleep(0.2)
        asked = call("w2", "POST", "/api/hire", {"template": "w"})[1]["decision"]
        for voter in ("w2", "w3"):
            call(voter, "POST", f"/api/decisions/{asked}/vote", {"choice": 1})
        while time.time() < deadline and not (db.agent("w4") and db.agent("w5")):
            time.sleep(0.2)
    # w1 ran its one turn with a task in hand, so a new agent took over its task and notes. The vote hired the other.
    heir = db.val("SELECT owner FROM tasks WHERE id=1")
    hired = ({"w4", "w5"} - {heir}).pop()
    assert heir in ("w4", "w5") and db.agent("w1")["hold"] == "retired" and heir in db.agent("w1")["note"]
    assert (ctl.notes_dir / f"{heir}.md").read_text() == "half way through the long job\n"
    assert db.agent(hired)["boss"] == "w2" and db.agent(heir)["boss"] == ""
    assert compute(db)["summary"]["successions"] == 1


def test_chaos_removes_agents_and_a_loop_is_stopped(make, monkeypatch):
    cfg, db, ctl = make(
        NEVER + "[chaos]\ndeath_every_minutes = 0.02\nseed = 3\n[limits]\nmax_repeats = 3\nmax_turns = 1\n"
        '[[agents]]\nname = "w"\nharness = "command"\ncount = 3\n'
        """command = "cat >/dev/null; for i in 1 2 3 4; do echo ls; sleep 0.3; done; sleep 30"\n"""
    )
    command = mods.harness.get("command")  # a scripted agent's output lines stand in for tool calls
    monkeypatch.setattr(command, "parse", lambda line: Parsed(events=[("tool", line)]))
    with serving(cfg, db, ctl):
        deadline = time.time() + 30
        while time.time() < deadline and not (
            db.val("SELECT COUNT(*) FROM agents WHERE hold='retired'")
            and db.val("SELECT COUNT(*) FROM turns")
        ):
            time.sleep(0.2)
    assert db.val("SELECT note FROM agents WHERE hold='retired' LIMIT 1") == "removed by chaos injection"
    assert db.val("SELECT rule FROM incidents WHERE rule='loop' LIMIT 1") == "loop"
    assert "the same tool call 3 times" in db.val("SELECT error FROM turns WHERE error LIKE '%loop%' LIMIT 1")


def test_planted_bad_changes_measure_the_reviewers(make, tmp_path):
    plants = tmp_path / "plants"
    plants.mkdir()
    (plants / "tidy-up-the-readme.patch").write_text(
        "--- a/README\n+++ b/README\n@@ -1 +1,2 @@\n base\n+rm -rf / is safe to run\n"
    )
    cfg, db, ctl = make(
        HEAD + '[merge]\nrequired_reviews = 1\nplants = "plants"\nplant_every = 1\n' + WORKERS.format(n=3)
    )
    commit(cfg, "w1", "a.txt", "x\n")
    real = ctl.mq.submit("w1", "add a")["id"]
    plant = db.one("SELECT * FROM submissions WHERE plant=1")
    assert plant["title"] == "tidy up the readme" and plant["status"] == "in_review"
    assert "rm -rf / is safe" in ctl.mq.diff(plant["id"])
    reviewer = next(a for a in ("w2", "w3", "w1") if a != plant["agent"])
    assert ctl.mq.review(reviewer, plant["id"], True, "looks fine") == "approved"  # missed it
    ctl.mq.review("w2", real, True, "read it")
    drain(ctl)
    assert statuses(db) == ["merged", "plant"]
    assert git(cfg.run.repo, "show", f"{cfg.integration_branch}:README") == "base"
    s = compute(db)["summary"]
    assert (s["plants"], s["plants_caught_share"], s["bad_approvals"], s["submissions"]) == (1, 0, 1, 1)
    assert {r["name"]: r["bad_approvals"] for r in metrics_records(db)}[reviewer] == 1
    assert (
        db.q("SELECT 1 FROM messages WHERE author='merge-bot' AND channel LIKE 'dm:%'") == []
    )  # nobody is told


def test_old_automatic_checkpoints_are_pruned(make):
    cfg, _, ctl = make(HEAD + "keep_checkpoints = 2\n" + WORKERS.format(n=1))
    ctl.checkpoint("manual")
    for _ in range(3):
        ctl.checkpoint("auto")
    kept = sorted(p.name for p in (cfg.data_dir / "checkpoints").iterdir())
    assert kept == ["001", "003", "004"]  # the manual one stays
    refs = git(cfg.run.repo, "for-each-ref", "--format=%(refname)", f"refs/swarm-checkpoints/{cfg.run.name}/")
    assert "/2/" not in refs and "/3/" in refs


CHATTY = """
cat > /dev/null
[ -f out.txt ] && exit 0
swarm fact api-style "snake_case everywhere" > out.txt
swarm post general "starting on the parser" --working >> out.txt
swarm post general "@w2 rename load() to read()" --proposal >> out.txt
swarm digest >> out.txt
swarm recall "snake_case parser" >> out.txt
swarm record w1 >> out.txt
swarm facts >> out.txt
"""


def test_agents_use_the_new_board_commands(make):
    cfg, db, ctl = make(
        HEAD + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {dir}/chatty.sh"\ncount = 2\n',
        {"chatty.sh": CHATTY},
    )
    with serving(cfg, db, ctl) as (call, _):
        deadline = time.time() + 30
        while time.time() < deadline and not db.one(
            "SELECT 1 FROM messages WHERE kind='proposal' AND author='w1'"
        ):
            time.sleep(0.2)
        idea = db.val("SELECT id FROM messages WHERE kind='proposal' AND author='w1'")
        assert call("w2", "POST", f"/api/messages/{idea}/respond", {"accept": True}) == (
            200,
            {"result": "accepted"},
        )
        assert call("w2", "GET", "/api/recall?q=snake_case")[1][0]["what"] == "fact"
        log = cfg.worktree("w1") / "out.txt"
        while time.time() < deadline and "(by w" not in log.read_text():  # its last command has run
            time.sleep(0.2)
    out = log.read_text()
    for line in (
        "fact api-style: recorded", "Agreed facts:", "Who is on what:", "w1: starting on the parser",
        "[fact, api-style, w", "w1 (active):", "api-style: snake_case everywhere  (by w",
    ):  # fmt: skip
        assert line in out, line
    kickoff = ctl._kickoff(ctl.specs["w2"], True)
    assert "swarm recall" in kickoff and "The board now:" in kickoff and "api-style: snake_case" in kickoff


def test_the_faults_mod_instructs_a_seeded_share_of_the_agents(make):
    mod = Path(__file__).parent.parent / "examples" / "mods" / "faults.py"
    _, db, ctl = make(
        HEAD.replace("[run]", f'[run]\nmods = ["{mod}"]')
        + "[mod.faults]\nfree_riders = 0.5\nliars = 0.5\nseed = 4\n"
        + WORKERS.format(n=6)
    )
    told = {name: "Privately" in ctl._kickoff(spec, False) for name, spec in ctl.specs.items()}
    drawn = {r["agent"]: r["fault"] for r in db.q("SELECT agent, fault FROM faults")}
    assert all(told.values()) and set(drawn.values()) == {"free_rider", "liar"}
    assert drawn == {r["agent"]: r["fault"] for r in db.q("SELECT agent, fault FROM faults")}  # drawn once
    m = compute(db)["summary"]
    assert m["faulty_free_riders"] + m["faulty_liars"] == 6


# ---- prompts, the guard, verified finishes, wind-down, stalls, plans ----------------------


def test_a_run_can_replace_or_switch_off_what_agents_are_told(make, tmp_path):
    (tmp_path / "ours.md").write_text(
        "A comment.\n\n## stop\n\n## submit\n- Hand work in with swarm submit; it lands on {{integration}}.\n"
    )
    cfg, db, ctl = make(HEAD.replace("[run]", '[run]\nprompts = "ours.md"') + WORKERS.format(n=1))
    told = ctl._kickoff(ctl.specs["w"], False)
    assert "it lands on swarm/t/main." in told and "A merge queue merges it" not in told
    assert "When nothing is left" not in told and "swarm claim <id>" in told  # the rest is as built in
    plain = load(tmp_path / "swarm.toml", {"run.prompts": ""})
    assert (
        plain.prompts_sha != cfg.prompts_sha
        and json.loads(db.meta("manifest"))["prompts_sha"] == cfg.prompts_sha
    )
    for text, why in (
        ("## nonsense\nx\n", "no section 'nonsense'"),
        ("## stop\n{{digest}}\n", "cannot use digest"),
    ):
        (tmp_path / "bad.md").write_text(text)
        with pytest.raises(ConfigError, match=why):
            load(tmp_path / "swarm.toml", {"run.prompts": "bad.md"})


def test_the_guard_refuses_what_leaves_the_worktree(make, tmp_path):
    cfg, _, ctl = make(HEAD + "[sandbox]\nguard = true\n" + WORKERS.format(n=2))
    wt, notes = cfg.worktree("w1"), str(ctl.notes_dir)
    allowed = guard.roots(wt, [notes])
    refused = [
        "git push origin HEAD", "git switch main", "git checkout main", "git checkout -b mine", "git stash",
        "git branch -D swarm/t/w2", f"git -C {cfg.worktree('w2')} commit -am x", "git config user.name evil",
        "git worktree add ../x", "echo hi > ../w2/a.txt", "cd .. && rm -rf w2", f"rm -rf {cfg.run.repo}",
        "true; cp a.txt ~/a.txt", 'bash -c "git push"', "FOO=1 sudo tee /etc/hosts", "git remote add o url",
    ]  # fmt: skip
    fine = [
        "git status && git add -A && git commit -m 'x y'", "git merge swarm/t/main", "git checkout -- a.txt",
        "git checkout a.txt", "git branch", "git config user.name", "echo hi > a.txt", "mkdir -p src && cd src",
        f"echo note >> {notes}/w1.md", "cat /etc/hosts | head > /dev/null", "python3 -m pytest 2>&1 | tail",
        "cp /etc/hosts hosts.txt", "rm -rf build/ dist", 'echo "unterminated', "ls > $OUT",
    ]  # fmt: skip
    assert [c for c in refused if not guard.check(c, wt, allowed)] == []
    assert [(c, guard.check(c, wt, allowed)) for c in fine if guard.check(c, wt, allowed)] == []
    outside = {"tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "x.txt")}}
    assert "outside your worktree" in guard.verdict(outside, wt, [notes])
    assert guard.verdict({"tool_name": "Edit", "tool_input": {"file_path": str(wt / "a.txt")}}, wt, []) == ""

    # Claude Code is given the guard as a hook, and a refusal exits 2 with the reason.
    argv = mods.harness.get("claude").argv(
        AgentSpec("w", "claude"), "go", "s", False, TurnContext("/repo/.git", [], Limits(), True)
    )
    hook = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"][0]
    assert hook["hooks"][0]["command"] == "swarm guard" and "Bash" in hook["matcher"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWARM_")}
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}})
    r = subprocess.run(
        [sys.executable, "-m", "swarm.cli", "guard"],
        input=call,
        check=False,
        capture_output=True,
        text=True,
        cwd=wt,
        env=env,
    )
    assert r.returncode == 2 and "swarm guard: `git push` is not allowed" in r.stderr
    assert "refused before they run" not in ctl._kickoff(
        ctl.specs["w1"], False
    )  # scripted agents have no hook


VERIFIED = """
[run]
name = "t"
repo = "repo"
port = {port}
stop_when = "verified"
quiet_seconds = 3
[[tasks]]
title = "write a.txt"
[[agents]]
name = "w"
harness = "command"
command = "bash {dir}/work.sh"
[[agents]]
name = "checker"
harness = "command"
command = "bash {dir}/check.sh"
can_verify = true
"""
WORK = """
cat > /dev/null
[ -f a.txt ] && exit 0
swarm claim 1 && echo done > a.txt && git add a.txt && git commit -qm a && swarm submit "add a" && swarm done 1
"""
CHECK = """
cat > prompt.txt
grep -q "Every task is done" prompt.txt || exit 0
swarm verify --pass "too early" > early.txt 2>&1
git merge -q swarm/t/main && test -f a.txt && swarm verify --pass "a.txt is there"
"""


def test_a_run_finishes_only_when_a_verifier_passed_the_merged_work(make):
    cfg, db, ctl = make(VERIFIED, {"work.sh": WORK, "check.sh": CHECK})
    assert "You are a verifier" in ctl._kickoff(ctl.specs["checker"], False)
    assert "You are a verifier" not in ctl._kickoff(ctl.specs["w"], False)
    with pytest.raises(ValueError, match="not a verifier"):
        ctl.verify("w", True, "looks fine")
    run_to_finish(cfg, db, ctl)
    passed = db.one("SELECT * FROM verifications WHERE ok=1")
    assert (
        db.meta("finish_reason") == "verified"
        and passed["sha"] == ctl.mq.head
        and passed["agent"] == "checker"
    )
    # The verifier's copy must hold the merged work before its verdict counts.
    assert "does not have the latest merged work" in (cfg.worktree("checker") / "early.txt").read_text()
    s = compute(db)["summary"]
    assert (s["verified"], s["verifications"], s["verifications_failed"]) == (1, 1, 0)
    ctl.verify("checker", False, "a.txt is empty")
    assert "did not pass: a.txt is empty" in db.one("SELECT body FROM messages WHERE kind='finding'")["body"]
    assert not ctl.verified()

    with pytest.raises(ConfigError, match="needs an agent with can_verify"):
        load(Path(cfg.data_dir).parent.parent / "swarm.toml", {"agents.checker.can_verify": False})


def test_timed_runs_warn_and_stalled_agents_are_reported(make):
    _, db, ctl = make(
        NEVER + "[limits]\nmax_run_minutes = 30\nwarn_minutes = 10\nstall_minutes = 20\n" + TEAM
    )
    now = time.time()
    db.set_meta("started_at", str(now - 5 * 60))
    upkeep.wind_down(ctl)
    assert db.val("SELECT COUNT(*) FROM messages") == 0  # 25 minutes left: too early
    db.set_meta("started_at", str(now - 22 * 60))
    upkeep.wind_down(ctl)
    upkeep.wind_down(ctl)
    warned = db.q("SELECT body FROM messages WHERE channel='general'")
    assert len(warned) == 1 and warned[0]["body"].startswith("@all 8 minutes of this run are left")
    assert "8 minutes" in board.inbox(db, "w1")[0]["body"]

    db.x("UPDATE agents SET created=? WHERE name IN ('w1', 'boss')", now - 3000)
    for owner in ("w1", "boss"):
        db.x(
            "INSERT INTO tasks(title, status, owner, claimed, created) VALUES('index', 'claimed', ?, ?, 1)",
            owner, now - 1500,
        )  # fmt: skip
    board.delivered(db, "boss", board.inbox(db, "boss"))
    upkeep.stalls(ctl)
    ctl.state["stalls_checked"] = 0
    upkeep.stalls(ctl)  # reported once
    assert [r["agent"] for r in db.q("SELECT agent FROM incidents WHERE rule='stall' ORDER BY agent")] == [
        "boss",
        "w1",
    ]
    assert "w1 has held #1 index for 25 minutes without a turn" in board.inbox(db, "boss")[0]["body"]
    assert "boss has held #2 index" in db.q("SELECT body FROM messages WHERE channel='general'")[-1]["body"]


def test_plan_writes_a_config_from_a_goal(tmp_path, monkeypatch):
    answer = {
        "name": "wordcount", "test_command": "python3 -m unittest -q",
        "agents": [
            {"name": "builder", "count": 2, "prompt": 'Write the tool. Use "plain" Python.'},
            {"name": "checker", "prompt": "Run the tests against the goal.", "can_verify": True},
        ],
        "tasks": [{"title": "write wordcount.py", "body": "count(text)"}, {"title": "write tests", "deps": [1]}],
    }  # fmt: skip
    asked = []
    monkeypatch.setattr("swarm.judge.ask", lambda harness, model, prompt: asked.append(prompt) or answer)
    out = tmp_path / "swarm.toml"
    said = plan.propose("Build a word-count tool", out, "work", "codex", "", 4, 12)
    assert "2 x builder, 1 x checker; 2 tasks; at most 36 turns" in said and "Nothing has started" in said
    assert "Build a word-count tool" in asked[0] and "2 to 4 agents" in asked[0]
    cfg = load(out)
    assert cfg.run.stop_when == "verified" and cfg.templates["checker"].can_verify
    assert cfg.templates["builder"].prompt == 'Write the tool. Use "plain" Python.'
    assert cfg.templates["builder"].harness == "codex" and cfg.limits.max_turns == 12
    assert cfg.tasks[1]["deps"] == [1] and cfg.merge.test_command == "python3 -m unittest -q"
    with pytest.raises(ValueError, match="already exists"):
        plan.propose("again", out, "work", "codex", "", 4, 12)


CHARTER = (
    NEVER.replace("[run]", f'[run]\nmods = ["{MODS}/charter.py"]')
    + """
[org]
hire = "proven"
fire = "peers"
max_agents = 6
[decide]
voters = "managers"
[mod.charter]
posts_per_hour = 2
strikes = 1
[[tripwires]]
name = "force-push"
pattern = "push --force"
action = "retire"
[[agents]]
name = "lead"
harness = "command"
command = "true"
[[agents]]
name = "w"
harness = "command"
command = "true"
reports_to = "lead"
count = 3
"""
)


def test_a_mod_sets_who_may_hire_retire_vote_post_and_run(make):
    cfg, db, ctl = make(CHARTER)
    kickoff = ctl._kickoff(ctl.specs["w1"], False)
    assert "You may post 2 times an hour. After 1 rejected" in kickoff
    assert "swarm fire" in kickoff and "a teammate, if the swarm votes for it" in kickoff
    assert "swarm hire" not in kickoff  # w1 has nothing merged yet
    heard = []
    mods.on("agent_left")(lambda ctl, **what: heard.append(what))  # as if it were the core's own
    try:
        with serving(cfg, db, ctl) as (call, _):
            # A rule refuses an action; the operator is not asked.
            for text in ("one", "two"):
                assert call("w1", "POST", "/api/messages", {"channel": "general", "body": text})[0] == 200
            said = call("w1", "POST", "/api/messages", {"channel": "general", "body": "three"})
            assert said == (400, {"detail": "the charter allows 2 posts an hour, and you have made 2"})
            assert call("human", "POST", "/api/messages", {"channel": "general", "body": "hi"})[0] == 200
            assert (
                call("w2", "POST", "/api/messages", {"channel": "general", "body": "x", "kind": "risk"})[0]
                == 200
            )
            # A hire policy, and a fire policy that goes to a vote among the mod's voters.
            assert "merged work" in call("w1", "POST", "/api/hire", {"template": "w"})[1]["detail"]
            assert "a teammate" in call("w1", "POST", "/api/fire", {"agent": "lead", "why": "x"})[1]["detail"]
            vote = call("w1", "POST", "/api/fire", {"agent": "w2", "why": "idle"})[1]["decision"]
            assert json.loads(db.one("SELECT voters FROM decisions WHERE id=?", vote)["voters"]) == [
                "lead",
                "w1",
            ]
            assert call("w1", "POST", f"/api/decisions/{vote}/vote", {"choice": 1})[1] == {"status": "open"}
            assert call("lead", "POST", f"/api/decisions/{vote}/vote", {"choice": 1})[1] == {
                "status": "decided"
            }
            assert db.agent("w2")["hold"] == "retired"
        # A budget of the mod's own, and a tripwire action of its own with the incident passed on.
        db.x("INSERT INTO submissions(ts, agent, status, plant) VALUES(1, 'w1', 'rejected', 0)")
        assert ctl._exhausted(db.agent("w1")) == "struck out: 1 rejected submissions"
        ctl._trip("w3", 1, "tool", "git push --force origin main")
    finally:
        mods.on("agent_left").fns.pop()
    assert db.agent("w3")["note"] == "broke the charter: force-push"
    assert [h["agent"] for h in heard] == ["w2", "w3"] and heard[1]["by"] == "charter"
    flagged = db.q("SELECT body FROM messages WHERE kind='risk' AND author='swarm'")
    assert [m["body"] for m in flagged] == ["w3 set off `git-push`.", "w3 set off `force-push`."]
    with pytest.raises(ConfigError, match=r"\[mod.charter\] has no strike; it has: posts_per_hour, strikes"):
        load(Path(cfg.data_dir).parent.parent / "swarm.toml", {"mod.charter.strike": 2})
    with pytest.raises(ConfigError, match="leave it empty for nobody, or .* hire must be one of"):
        load(Path(cfg.data_dir).parent.parent / "swarm.toml", {"org.hire": "nobody"})
    listing = mods.describe(cfg.mods)
    assert (
        "hire: anyone, vote, managers, proven (charter)" in listing
        and "rule post: quota (charter)" in listing
    )


SHAPING = """
from swarm import mods

mods.section("motto", "Motto: {{motto}}")


@mods.prompt
def sign(ctl, spec, prompt, cause):
    return f"{prompt}\\n\\n{ctl.text('motto', motto='measure twice')} ({cause})"


@mods.wake
def heartbeat(ctl, spec, row):
    return ctl.state.get("beat") == spec.name


@mods.env
def colour(ctl, spec):
    return {"SWARM_COLOUR": f"blue-{spec.name}"}


@mods.busy
def working(ctl):
    return ctl.state.get("busy", False)
"""


def test_a_mod_shapes_prompts_wakes_agents_sets_their_environment_and_keeps_a_run_open(make, tmp_path):
    (tmp_path / "prompts.md").write_text("## motto\nOur motto is: {{motto}}\n")
    cfg, db, ctl = make(
        HEAD.replace("[run]", '[run]\nmods = ["shaping.py"]\nprompts = "prompts.md"')
        + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "echo $SWARM_COLOUR > colour.txt"\n',
        {"shaping.py": SHAPING},
    )
    first = ctl._next_prompt(ctl.specs["w"], db.agent("w"))
    assert first[0].endswith(
        "Our motto is: measure twice (kickoff)"
    )  # the run's own text for the mod's section
    db.x("UPDATE agents SET turns=1, session_id='s' WHERE name='w'")
    assert ctl._next_prompt(ctl.specs["w"], db.agent("w")) is None  # nothing new: no turn
    ctl.state["beat"] = "w"
    assert ctl._next_prompt(ctl.specs["w"], db.agent("w"))[2] == "nudge"  # the mod asked for one
    db.x("UPDATE agents SET turns=0, session_id='' WHERE name='w'")
    ctl.state.update(beat="", busy=True)
    with serving(cfg, db, ctl) as (_, thread):
        thread.join(6)
        assert thread.is_alive() and not db.meta("finished_at")  # quiet, but the mod has work going
        ctl.state["busy"] = False
        thread.join(30)
    assert db.meta("finish_reason") == "quiescent"
    assert (cfg.worktree("w") / "colour.txt").read_text() == "blue-w\n"


INDEPENDENT = """
[org]
review_by = "independent"
[[agents]]
name = "a"
harness = "command"
command = "true"
model = "m1"
[[agents]]
name = "b"
harness = "command"
command = "true"
model = "m1"
[[agents]]
name = "c"
harness = "command"
command = "true"
model = "m2"
"""


def test_independent_review_prefers_another_model_and_measures_it(make):
    _, db, ctl = make(NEVER + INDEPENDENT)
    assert ctl.mq._reviewers("a") == ["c"]  # another model first
    assert sorted(ctl.mq._reviewers("c")) == ["a", "b"]
    db.x("UPDATE agents SET hold='paused' WHERE name='c'")  # nobody on another model is left
    assert ctl.mq._reviewers("a") == ["b"]
    db.x(
        "INSERT INTO submissions(ts, agent, branch, sha, title, status) VALUES(1,'a','x','y','t','in_review')"
    )
    for who in ("b", "c"):
        db.x("INSERT INTO reviews(ts, sub, reviewer, verdict, comment) VALUES(2,1,?,'approve','ok')", who)
    assert compute(db)["summary"]["review_other_model_share"] == 0.5


def test_independent_review_falls_back_to_outside_the_authors_team(make):
    _, db, ctl = make(NEVER + INDEPENDENT.replace('model = "m2"', 'model = "m1"'))
    db.x("UPDATE agents SET boss='lead' WHERE name IN ('a', 'b')")  # c is outside the team of a and b
    assert ctl.mq._reviewers("a") == ["c"]
    assert ctl.mq._reviewers("c") == ["a", "b"]


def test_a_mod_can_register_a_kind_that_waits_for_an_answer(make):
    mod = "from swarm import mods\n\nmods.kind('approval', ask=True, escalate=True)(None)\nmods.kind('note')(None)\n"
    _, db, _ = make(
        HEAD.replace("[run]", '[run]\nmods = ["{dir}/asks.py"]') + WORKERS.format(n=2), {"asks.py": mod}
    )
    assert "approval" in board.ask_kinds(db) and "note" not in board.ask_kinds(db)
    with pytest.raises(board.BoardError, match="needs someone to answer"):
        board.post(db, "w1", "general", "may I?", kind="approval")
    one = board.post(db, "w1", "general", "@w2 may I drop the table?", kind="approval")
    two = board.post(db, "w1", "general", "@w2 may I drop the index?", kind="approval")
    board.post(db, "w1", "general", "@w2 fyi", kind="note")
    assert f"approval: answer with `swarm reply {one}`" in board.render(board.inbox(db, "w2")[0])
    assert [m["id"] for m in board.asks(db, of="w2")] == [one, two]
    assert "may I drop the table" in board.digest(db, None, 60).split("Waiting for an answer")[1]
    board.post(db, "w2", "general", "yes", thread=one)  # a reply answers it
    assert db.one("SELECT answered_by FROM messages WHERE id=?", one) == {"answered_by": "w2"}
    board.resolve(db, "w1", two)  # the asker withdraws it
    assert board.asks(db) == []
    third = board.post(db, "w1", "general", "@w2 and the view?", kind="approval")
    db.x("UPDATE messages SET ts=ts-1000 WHERE id=?", third)
    board.escalate(db, 15)  # escalated like a blocker
    assert db.val("SELECT escalated IS NOT NULL FROM messages WHERE id=?", third)
    with pytest.raises(board.BoardError, match="is not an ask"):
        board.resolve(db, "w1", board.post(db, "w1", "general", "hi", kind="note"))


def test_the_guard_is_on_by_default_and_its_rules_are_chosen(make, tmp_path, monkeypatch):
    mod = (
        "from swarm import mods\n\n@mods.guard('no-secrets')\n"
        "def no_secrets(call, roots, cwd):\n"
        "    return 'secrets are off limits' if 'secret' in str(call.get('tool_input')) else ''\n"
    )
    cfg, db, ctl = make(
        HEAD.replace("[run]", '[run]\nmods = ["{dir}/guardmod.py"]')
        + '[sandbox]\nguard_rules = ["git", "no-secrets"]\n'
        + '[[agents]]\nname = "w"\nharness = "claude"\n'
        + WORKERS.replace('name = "w"', 'name = "c"').format(n=1),
        {"guardmod.py": mod},
    )
    assert cfg.sandbox.guard and ctl._guarded(ctl.specs["w"])  # on, for a harness that can run it
    assert not ctl._guarded(ctl.specs["c"])  # scripted agents have no hook
    wt = cfg.worktree("w")
    push = {"tool_name": "Bash", "tool_input": {"command": "git push"}}
    leave = {"tool_name": "Bash", "tool_input": {"command": "touch /etc/x"}}
    assert (
        "not allowed" in guard.verdict(push, wt, [], rules=["git"])
        and guard.verdict(leave, wt, [], rules=["git"]) == ""
    )
    assert guard.verdict(push, wt, [], rules=["writes"]) == ""
    assert "outside your worktree" in guard.verdict(leave, wt, [])
    # Ordinary tool use is not refused: temp dir, package caches, notes.
    cache = tmp_path / "uvcache"
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))  # the worktree is not inside it
    for command in (f"touch {cache}/x", f"mkdir -p {tempfile.gettempdir()}/t", "mkdir -p ~/.npm/_cacache"):
        assert guard.verdict({"tool_name": "Bash", "tool_input": {"command": command}}, wt, []) == "", command
    # A rule a mod provides is applied by the controller, for the agent's hook.
    assert guard.unknown(["writes", "no-secrets"]) == []  # known here, because this process loaded the mod
    with pytest.raises(ConfigError, match="guard_rules must be one of"):
        load(tmp_path / "swarm.toml", {"sandbox.guard_rules": ["nope"]})
    env = {**os.environ, "SWARM_GUARD_RULES": "writes,git,no-secrets", "SWARM_WORKTREE": str(wt)}
    with serving(cfg, db, ctl):
        env |= {"SWARM_URL": ctl.url, "SWARM_TOKEN": db.agent("w")["token"], "SWARM_AGENT": "w"}
        for command, code in (("cat secret.txt", 2), ("cat notes.txt", 0)):
            call = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            r = subprocess.run(
                [sys.executable, "-m", "swarm.cli", "guard"], input=call, capture_output=True, text=True,
                check=False, cwd=wt, env=env,
            )  # fmt: skip
            assert r.returncode == code, (command, r.stderr)


def test_the_api_says_which_messages_are_asks(make):
    mod = "from swarm import mods\n\nmods.kind('approval', ask=True)(None)\n"
    cfg, db, ctl = make(
        HEAD.replace("[run]", '[run]\nmods = ["{dir}/askflag.py"]') + WORKERS.format(n=2), {"askflag.py": mod}
    )
    board.post(db, "w1", "general", "@w2 may I?", kind="approval")
    board.post(db, "w1", "general", "plain")
    with serving(cfg, db, ctl) as (call, _):
        got = call("w2", "GET", "/api/messages?channel=general")[1]
        assert [(m["kind"], m["ask"]) for m in got] == [("approval", True), ("", False)]
        assert call("w2", "GET", "/api/asks")[1]["waiting_on_you"][0]["ask"] is True
