"""Runs that start runs, and the channel between them (family.py)."""

import platform
import shutil

import pytest
from conftest import HEAD, NEVER, WORKERS, run_to_finish, serving, wait_for

from swarm import family, lock, runend
from swarm.controller import Controller
from swarm.db import DB
from swarm.mergeq import git

LEAD = """
cat > /dev/null
dir=$(dirname "$0")
[ -f $dir/spawned ] && exit 0
touch $dir/spawned
swarm spawn kid --goal "write kid.txt" --task "write kid.txt" --agents w=1 > $dir/spawn.out 2>&1
swarm tell kid "start with kid.txt" >> $dir/spawn.out 2>&1
"""
WORK = """
cat > /dev/null
swarm claim 1 > /dev/null 2>&1 || exit 0
swarm tell t "kid here" > /dev/null
echo made > kid.txt && git add kid.txt && git commit -qm kid && swarm submit "kid.txt" --task 1 > /dev/null
"""
TEAM = """
[[agents]]
name = "lead"
harness = "command"
command = "bash {dir}/lead.sh"
[[agents]]
name = "w"
harness = "command"
command = "bash {dir}/work.sh"
count = 0
"""


def bodies(db) -> str:
    return "\n".join(m["body"] for m in db.q("SELECT body FROM messages"))


def test_an_agent_starts_a_run_talks_with_it_and_is_told_where_its_work_is(make, tmp_path):
    cfg, db, ctl = make(HEAD + '[spawn]\nwho = "anyone"\n' + TEAM, {"lead.sh": LEAD, "work.sh": WORK})
    run_to_finish(cfg, db, ctl, 180)
    assert "run kid is working" in (tmp_path / "spawn.out").read_text()
    kid = DB(cfg.data_dir.parent / "kid" / "swarm.db")
    # the child started from the parent's merged work, did its task on its own branch, and finished
    assert kid.meta("finish_reason") == "quiescent" and kid.meta("parent") == str(cfg.data_dir)
    assert git(cfg.run.repo, "show", "swarm/kid/main:kid.txt") == "made"
    assert [a["name"] for a in kid.q("SELECT name FROM agents")] == ["w"]
    # each side's message is on the other's board, and the parent is told where the work is
    assert "From lead in run t: start with kid.txt" in bodies(kid)
    assert "From w in run kid: kid here" in bodies(db)
    told = db.val(
        "SELECT body FROM messages WHERE channel='dm:lead:swarm' AND body LIKE 'Run kid has finished%'"
    )
    assert "1 changes merged" in told and "git merge swarm/kid/main" in told
    # the parent waited for its child, and knows what it spent
    child = db.one("SELECT * FROM runs")
    assert child["finished"] and float(db.meta("finished_at")) >= child["finished"]
    assert [(k.name, k.relation, k.state) for k in family.kin(db)] == [("kid", "child", "finished")]
    assert [(k.name, k.relation) for k in family.kin(kid)] == [("t", "parent")]
    kid.close()


def test_who_may_start_runs_how_many_how_deep_and_on_what_budget(make):
    cfg, db, ctl = make(
        NEVER + '[spawn]\nwho = "anyone"\nmax_runs = 2\n[limits]\nmax_run_usd = 1.0\n' + WORKERS.format(n=2)
    )
    with serving(cfg, db, ctl) as (call, _):

        def spawn(name, **more):
            return call("w1", "POST", "/api/runs", {"name": name, "goal": "g", **more})

        assert "say --usd" in spawn("a")[1]["detail"]  # this run has a cost cap: a child's share is named
        assert "a goal and a name" in spawn("Bad Name", usd=0.1)[1]["detail"]
        assert "no agent template 'x'" in spawn("a", usd=0.1, agents={"x": 1})[1]["detail"]
        assert "1 to 4 agents" in spawn("a", usd=0.1, agents={"w": 5})[1]["detail"]
        assert spawn("a", usd=0.6) == (200, {"name": "a", "branch": "swarm/a/main"})
        assert (
            "$0.40 of its $1.00 left" in spawn("b", usd=0.6)[1]["detail"]
        )  # the first child's share is taken
        assert "already a run named a" in spawn("a", usd=0.1)[1]["detail"]
        assert spawn("b", usd=0.1)[0] == 200
        assert "has started 2 runs, its cap" in spawn("c", usd=0.1)[1]["detail"]
        assert (
            "no run 'zz' in this run's family: a (child), b (child)"
            in call("w1", "POST", "/api/runs/zz/tell", {"text": "hi"})[1]["detail"]
        )
        # a child is one run deep: with max_depth = 1 it starts none, and it sees its sibling
        wait_for(lambda: (cfg.data_dir.parent / "a" / "swarm.db").exists())
        a = DB(cfg.data_dir.parent / "a" / "swarm.db")
        wait_for(lambda: a.meta("operator_hash"))
        assert a.meta("depth") == "1" and {k.relation for k in family.kin(a)} == {"parent", "sibling"}
        a.close()
    assert family.reserved(db) <= 0.7


def test_agents_cannot_start_runs_unless_the_run_says_so(make):
    cfg, db, ctl = make(NEVER + WORKERS.format(n=2))
    with serving(cfg, db, ctl) as (call, _):
        refused = call("w1", "POST", "/api/runs", {"name": "a", "goal": "g"})
        assert refused == (400, {"detail": "agents cannot start runs in this run"})
        assert call("w1", "GET", "/api/runs") == (200, [])


def test_a_child_stops_with_its_parent_and_starts_again_with_it(make):
    slow = '[[agents]]\nname = "w"\nharness = "command"\ncommand = "sleep 60"\ncount = 2\n'
    cfg, db, ctl = make(NEVER + '[spawn]\nwho = "anyone"\n' + slow)
    where = cfg.data_dir.parent / "a"
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/runs", {"name": "a", "goal": "g", "tasks": ["wait"]})[0] == 200
        wait_for(lambda: lock.holder(where))
        assert [b.what for b in runend.pending(ctl) if b.kind == "run"] == [
            "run a, started from this one, is working"
        ]
    assert not lock.holder(where) and db.val("SELECT finished FROM runs") is None
    again = Controller(cfg, db)
    again.setup()
    with serving(cfg, db, again):
        wait_for(lambda: lock.holder(where))
    assert not lock.holder(where)


ADOPT = """
cat > /dev/null
dir=$(dirname "$0")
if [ ! -f "$dir/spawned" ]; then
  touch "$dir/spawned"
  swarm spawn kid --goal "write kid.txt" --task "write kid.txt" --agents w=1 > /dev/null
elif git rev-parse -q --verify swarm/kid/main > /dev/null && [ ! -f kid.txt ]; then
  git merge -q swarm/kid/main && swarm submit "the kid's work" > /dev/null
fi
"""


@pytest.mark.skipif(
    not (platform.system() == "Darwin" and shutil.which("sandbox-exec")), reason="runs sandbox-exec"
)
def test_a_sandboxed_agent_merges_the_work_of_the_run_it_started(make):
    work = WORK.replace('swarm tell t "kid here" > /dev/null\n', "")
    cfg, db, ctl = make(
        HEAD + '[spawn]\nwho = "anyone"\n[sandbox]\nkind = "os"\nguard = false\n' + TEAM,
        {"lead.sh": ADOPT, "work.sh": work},
    )
    run_to_finish(cfg, db, ctl, 240)
    assert db.val("SELECT status FROM submissions WHERE title='the kid''s work'") == "merged"
    assert git(cfg.run.repo, "show", f"{cfg.integration_branch}:kid.txt") == "made"
