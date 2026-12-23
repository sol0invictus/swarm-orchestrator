import json
from pathlib import Path

import pytest
from conftest import HEAD, MODS, NEVER, WITH_MODS, WORKERS, commit, drain, run_to_finish, serving, statuses

from swarm import board, mods
from swarm.config import ConfigError, load
from swarm.db import DB
from swarm.metrics import compute, export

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


def test_a_mod_changes_how_a_run_works_end_to_end(make):
    cfg, db, ctl = make(
        WITH_MODS.replace('"quiescent"', '"merged-enough"')
        + '[org]\nclaim = "round-robin"\n[mod.rules]\nmerges = 2\n'
        + '[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n'
        + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {dir}/dealt.sh"\ncount = 2\n',
        {"dealt.sh": DEALT},
    )
    assert (
        cfg.mods == (str(MODS / "standup.py"), str(MODS / "rules.py")) == tuple(cfg.effective["run"]["mods"])
    )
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
    with pytest.raises(
        ConfigError, match=r"\[org\] claim must be one of open, assigned, auction, not 'round-robin'$"
    ):
        load(plain, {"org.claim": "round-robin"})
    with pytest.raises(
        ConfigError, match=r"\[decide\] rule must be one of majority, consensus, leader, not 'two-thirds'$"
    ):
        load(plain, {"decide.rule": "two-thirds"})
    with pytest.raises(ValueError, match="rule must be one of"):
        protocols.open_decision(db, load(plain), "human", "Again?", ["a", "b"], rule="two-thirds")
    (tmp_path / "broken.py").write_text("from swarm import mods\n\nmods.on('lunch')\n")
    with pytest.raises(ConfigError, match="broken.py could not be loaded: ModError: no event 'lunch'"):
        load(plain, {"run.mods": ["broken.py"]})
    (tmp_path / "clash.py").write_text("from swarm import mods\n\nmods.stop_when('never')(lambda ctl: '')\n")
    with pytest.raises(ConfigError, match="'never' is already provided by swarm"):
        load(plain, {"run.mods": ["clash.py"]})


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
    with pytest.raises(ConfigError, match=r"\[org\] hire must be one of .*, or empty for none, not 'nobody'"):
        load(Path(cfg.data_dir).parent.parent / "swarm.toml", {"org.hire": "nobody"})
    listing = mods.describe(cfg.mods)
    assert (
        "hire: anyone, vote, managers, record, proven (charter)" in listing
        and "rule post: quota (charter)" in listing
    )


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
