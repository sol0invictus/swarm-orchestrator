"""Runs that change how the next one is set up, and the waste that taught them to. No model is called."""

import json
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from conftest import HEAD, WORKERS, agents, commit, drain, run_to_finish, serving, swarm

from swarm import board, etiquette, learn, tuning
from swarm import closing as closing_rule
from swarm.config import load
from swarm.controller import Controller
from swarm.db import DB

TEAM = HEAD + '[learn]\nmode = "apply"\n' + WORKERS.format(n=4)


def outcome(ts: float, **more) -> dict:
    signals = {
        "idle": {"w": 2},
        "posts": 0,
        "courtesies": 0,
        "refused": 0,
        "submissions": 4,
        **more.pop("signals", {}),
    }
    return {"ok": True, "work": 4, "minutes": 4.0, "tokens": 4000, "usd": 0.4, "score": 1.0, "team": {"w": 4},
            "turns": 8, "changes": [], "signals": signals, **more}  # fmt: skip


def remember(cfg, *runs: dict) -> None:
    with closing(learn.store(cfg.project_dir)) as conn, conn:
        have = len(learn.outcomes(conn))
        for i, r in enumerate(runs):
            at = time.time() + i / 1000
            conn.execute("INSERT INTO outcomes VALUES(?,?,?)", (f"r{have + i}", at, json.dumps(r)))
        learn.settle(conn, cfg.learn)


def known(cfg) -> list[dict]:
    with closing(learn.store(cfg.project_dir)) as conn:
        return learn.changes(conn)


def start(tmp_path, n: int, **over):
    """A new run of the project: its config as the run uses it, and its database."""
    cfg = load(tmp_path / "swarm.toml", {"run.name": f"next{n}", **over})
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    ctl = Controller(cfg, DB(cfg.data_dir / "swarm.db"))
    ctl.setup()
    ctl.release()
    return cfg, ctl


def team(ctl) -> int:
    return ctl.db.val("SELECT COUNT(*) FROM agents")


def test_a_team_with_idle_agents_shrinks_on_trial_and_the_change_is_kept_if_no_worse(make, tmp_path):
    cfg, _, ctl = make(TEAM)
    ctl.release()
    remember(cfg, outcome(1))
    assert team(start(tmp_path, 1)[1]) == 4  # one run is no pattern
    remember(cfg, outcome(2))
    _, small = start(tmp_path, 2)
    (change,) = known(cfg)
    assert team(small) == 2 and (change["key"], change["now"], change["state"]) == (
        "agents.w.count",
        2,
        "trial",
    )
    assert "2 of 4 w agents" in change["why"]
    better = outcome(3, team={"w": 2}, changes=[change["id"]], usd=0.2, signals={"idle": {}})
    remember(cfg, better)
    assert known(cfg)[0]["state"] == "trial"  # one run of two
    remember(cfg, better)
    assert known(cfg)[0]["state"] == "kept" and "usd per task 0.1 -> 0.05" in known(cfg)[0]["note"]
    assert team(start(tmp_path, 3)[1]) == 2 and len(known(cfg)) == 1


@pytest.mark.parametrize(
    ("worse", "why"),
    [
        ({"ok": False}, "did not reach its goal"),
        ({"score": 0.5}, "eval score fell"),
        ({"usd": 0.8}, "usd per task 0.1 -> 0.2"),
        ({"minutes": 9.0}, "minutes per task 1 -> 2.2"),
    ],
)
def test_a_change_that_made_runs_worse_is_taken_back_and_not_tried_again(make, tmp_path, worse, why):
    cfg, _, ctl = make(TEAM)
    ctl.release()
    remember(cfg, outcome(1), outcome(2))
    start(tmp_path, 1)
    bad = outcome(3, team={"w": 2}, changes=[1], **worse)
    remember(cfg, bad, bad)
    assert known(cfg)[0]["state"] == "reverted" and why in known(cfg)[0]["note"]
    assert team(start(tmp_path, 2)[1]) == 4 and len(known(cfg)) == 1


def test_what_the_operator_wrote_wins_and_advise_changes_nothing(make, tmp_path):
    cfg, _, ctl = make(TEAM)
    ctl.release()
    hoard = {"idle": {}, "top_share": 0.9}
    remember(cfg, outcome(1, signals=hoard), outcome(2, signals=hoard))
    given, _ = start(tmp_path, 1, **{"limits.max_claimed_tasks": 0})
    assert given.limits.max_claimed_tasks == 0 and not known(cfg)
    advised, _ = start(tmp_path, 2, **{"learn.mode": "advise"})
    assert advised.limits.max_claimed_tasks == 0 and not known(cfg)
    tuned, ctl = start(tmp_path, 3)
    assert tuned.limits.max_claimed_tasks == 1 and known(cfg)[0]["key"] == "limits.max_claimed_tasks"
    again = Controller(load(tmp_path / "swarm.toml", {"run.name": "next3"}), ctl.db)  # a restart
    again.setup()
    again.release()
    assert again.cfg.limits.max_claimed_tasks == 1 and len(known(cfg)) == 1


def test_a_team_keeps_its_managers_verifiers_and_enough_reviewers(make):
    cfg, _, ctl = make(HEAD + "[merge]\nrequired_reviews = 2\n" + WORKERS.format(n=4))
    ctl.release()
    idle = outcome(1, signals={"idle": {"w": 3}})
    assert tuning.propose(cfg, [idle, idle], set())["now"] == 3  # an author and two reviewers
    assert tuning.propose(cfg, [idle, {**idle, "ok": False}], set()) is None
    cfg.templates["w"].can_verify = True
    assert tuning.propose(cfg, [idle, idle], set()) is None


DO = """
swarm claim $1 || exit 0
echo x > f$1.txt && git add -A && git commit -qm "f$1" && swarm submit "f$1"
"""


def test_a_real_run_is_measured_and_the_next_one_is_told(make, tmp_path):
    toml = TEAM.replace("quiet_seconds = 3", "quiet_seconds = 2").replace('"quiescent"', '"tasks_done"')
    toml = toml.split("[[agents]]")[0] + (
        '[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {dir}/do.sh 1"\ncount = 2\n[[tasks]]\ntitle = "one"\n'
    )
    cfg, db, ctl = make(toml, {"do.sh": DO})
    for n in range(3):
        board.post(db, "w1", "general", f"thanks, noted {n}")
    run_to_finish(cfg, db, ctl)
    with closing(learn.store(cfg.project_dir)) as conn:
        (got,) = learn.outcomes(conn)
    assert got["ok"] and got["work"] == 1 and got["team"] == {"w": 2} and got["signals"]["courtesies"] == 3
    assert got["signals"]["idle"] == {"w": 1}
    _, nxt = start(tmp_path, 1)
    assert "3 of 3 posts only said thanks" in nxt._kickoff(nxt.specs["w1"], False)
    shown = swarm("learn", "show", tmp_path / "swarm.toml")
    assert "reached its goal, 2 agents, 1 tasks" in shown.stdout and "only said thanks" in shown.stdout
    assert "forgotten" in swarm("learn", "reset", "--project", tmp_path).stdout
    assert "recorded t:" in swarm("learn", "record", cfg.data_dir).stdout


# ---- the waste itself -----------------------------------------------------------------------------


def test_a_task_is_not_done_while_its_commits_are_not_merged(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=2))
    db.x("INSERT INTO tasks(title, status, owner, claimed) VALUES('t', 'claimed', 'w1', ?)", time.time())
    db.x("INSERT INTO tasks(title, deps) VALUES('next', '1')")
    with serving(cfg, db, ctl) as (call, _):
        commit(cfg, "w1", "a.txt", "x\n")
        status, said = call("w1", "POST", "/api/tasks/1/done", {"result": "ok"})
        assert (
            status >= 400
            and "1 commit(s) of yours that are not merged" in str(said)
            and "--task 1" in str(said)
        )
        assert call("w1", "POST", "/api/submit", {"title": "a", "task": 0, "ref": ""})[0] == 200
        deadline = time.time() + 60
        while db.val("SELECT status FROM tasks WHERE id=1") != "done" and time.time() < deadline:
            time.sleep(0.1)
    assert db.val("SELECT task FROM submissions") == 1  # the one task it holds, though it named none
    assert db.val("SELECT status FROM tasks WHERE id=1") == "done"


def test_a_task_without_commits_or_with_the_rule_off_closes_on_its_owners_word(make):
    cfg, _db, ctl = make(HEAD + WORKERS.format(n=2))
    commit(cfg, "w1", "a.txt", "x\n")  # before the claim: not for this task
    task = {"id": 1, "owner": "w1", "claimed": time.time() + 5}
    assert closing_rule.unmerged(ctl.mq, task) == ""
    assert "not merged" in closing_rule.unmerged(ctl.mq, {**task, "claimed": 1})
    cfg.merge.done_when_merged = False
    assert closing_rule.unmerged(ctl.mq, {**task, "claimed": 1}) == ""
    drain(ctl)


def test_an_agent_is_not_nudged_about_a_task_that_waits_in_the_merge_queue(make):
    _cfg, db, ctl = make(HEAD + "[merge]\nrequire_approval = true\n" + WORKERS.format(n=1))
    db.x("INSERT INTO tasks(title, status, owner, claimed) VALUES('t', 'claimed', 'w', 1)")
    db.x("UPDATE agents SET turns=1, session_id='s'")
    row = db.one("SELECT * FROM agents")
    ctl.runtime[row["name"]] = SimpleNamespace(nudges=0, offered=frozenset())
    db.x("UPDATE tasks SET owner=?", row["name"])
    spec = ctl.specs[row["name"]]
    assert ctl._next_prompt(spec, row)
    db.x(
        "INSERT INTO submissions(agent, status, task, files) VALUES(?, 'awaiting_approval', 1, '')",
        row["name"],
    )
    assert ctl._next_prompt(spec, row) is None


def test_thanks_wake_nobody_but_answers_do(db):
    agents(db, w1="", w2="")
    first = board.post(db, "w1", "general", "parser is merged")
    board.post(db, "w2", "general", "w2: thanks, noted.", thread=first)
    assert [m["rank"] for m in board.inbox(db, "w1")] == [board.FYI]
    board.post(db, "w2", "general", "ok, but it breaks the lexer", thread=first)
    assert board.inbox(db, "w1")[0]["rank"] == 2
    asked = board.post(db, "w1", "general", "@w2 may I rename it?", kind="question")
    reply = board.post(db, "w2", "general", "ok", thread=asked)
    assert {m["id"]: m["rank"] for m in board.inbox(db, "w1")}[reply] == 2
    with pytest.raises(board.BoardError, match="reads no replies"):
        board.post(db, "w1", "dm:merge-bot:w1", "thanks")


@pytest.mark.parametrize(
    ("text", "empty"),
    [("dev1: thanks, noted.", True), ("Got it", True), ("ok, but use spaces", False), ("thanks! can you review 3?", False),
     ("noted. @dev2 take #4", False), ("the lexer is in lex.py", False)],
)  # fmt: skip
def test_courtesy(text, empty):
    assert etiquette.courtesy(text) is empty
