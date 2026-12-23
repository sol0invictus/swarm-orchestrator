import time

from conftest import HEAD, NEVER, WORKERS, run_to_finish, serving, wait_for

from swarm import board, mods
from swarm.harness import Parsed
from swarm.metrics import compute

FLAKY = """
cat > /dev/null
n=$(cat count 2>/dev/null || echo 0); echo $((n + 1)) > count
swarm claim 1 > /dev/null 2>&1 || true
if [ "$n" = "1" ]; then echo "about to run FORBIDDEN-THING"; fi
"""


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
    assert (w["turns"], w["hold"]) == (2, "")
    assert w["state"] in ("idle", "exhausted")  # a loaded machine can finish the run before the label
    assert [t["error"] for t in db.q("SELECT error FROM turns")] == ["turn killed by chaos injection"] * 2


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
        # w1 is out of turns and retired, and a successor has its task
        wait_for(
            lambda: (
                db.agent("w1")["hold"] == "retired" and db.val("SELECT owner FROM tasks WHERE id=1") != "w1"
            )
        )
        asked = call("w2", "POST", "/api/hire", {"template": "w"})[1]["decision"]
        # every voter votes, the successor too: the vote otherwise waits for it to use up its own turn
        for voter in ("w2", "w3", "w4"):
            call(voter, "POST", f"/api/decisions/{asked}/vote", {"choice": 1})
        wait_for(lambda: db.agent("w4") and db.agent("w5"))
    # w1 ran its one turn with a task in hand, so a new agent took over its task and notes. The vote hired the other.
    heir = db.val("SELECT agent FROM org_changes WHERE by='succession'")
    hired = ({"w4", "w5"} - {heir}).pop()
    assert heir in ("w4", "w5") and db.agent("w1")["hold"] == "retired" and heir in db.agent("w1")["note"]
    # the heir holds the task until it, too, is out of turns (and no succession is left): then it is open again
    owner = db.val("SELECT owner FROM tasks WHERE id=1")
    assert owner == heir or (owner == "" and db.agent(heir)["state"] == "exhausted")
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
        wait_for(
            lambda: (
                db.val("SELECT COUNT(*) FROM agents WHERE hold='retired'")
                and db.val("SELECT COUNT(*) FROM incidents WHERE rule='loop'")
            )
        )
    assert db.val("SELECT note FROM agents WHERE hold='retired' LIMIT 1") == "removed by chaos injection"
    assert db.val("SELECT rule FROM incidents WHERE rule='loop' LIMIT 1") == "loop"
    assert "the same tool call 3 times" in db.val("SELECT error FROM turns WHERE error LIKE '%loop%' LIMIT 1")


def test_a_hire_vote_waits_for_ballots_that_arrive_after_every_voter_ran_out_of_turns(make):
    cfg, db, ctl = make(
        NEVER + '[limits]\nmax_turns = 1\n[org]\nhire = "vote"\nmax_agents = 4\n' + WORKERS.format(n=3)
    )
    with serving(cfg, db, ctl) as (call, _):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM agents WHERE state='exhausted'") == 3)
        asked = call("w2", "POST", "/api/hire", {"template": "w"})[1]["decision"]
        time.sleep(3)  # a few ticks with nobody able to vote and no ballot: the round stays open
        assert db.val("SELECT status FROM decisions WHERE id=?", asked) == "open"
        for voter in ("w1", "w2", "w3"):
            call(voter, "POST", f"/api/decisions/{asked}/vote", {"choice": 1})
        wait_for(lambda: db.agent("w4"), 60)


def test_hiring_costs_nothing_when_turns_are_not_capped(make):
    cfg, db, ctl = make(NEVER + '[org]\nhire = "anyone"\nmax_agents = 3\n' + WORKERS.format(n=2))
    db.x("UPDATE agents SET turns=5 WHERE name='w1'")
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/hire", {"template": "w"}) == (200, {"added": ["w3"]})
