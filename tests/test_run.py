import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import HEAD, NEVER, SOLO, TEAM, WORKERS, run_to_finish

from swarm import board, upkeep
from swarm.config import ConfigError, load
from swarm.mergeq import git
from swarm.metrics import compute, export, write_report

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
git merge -q swarm/t/main && test -f a.txt || exit 0
swarm verify --pass "no evidence yet" > refused.txt 2>&1
swarm verify --run "test -s nothing.txt" > failed-run.txt 2>&1
swarm verify --pass "still no good run" > refused2.txt 2>&1
swarm verify --run "test -f a.txt && echo has a" > run.txt 2>&1
swarm verify --pass "a.txt is there"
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
    assert git(root / "one-r1" / "repo", "remote") == ""  # an agent cannot push to the real repository


def test_many_agents_all_merge(make):
    n = 30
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
    work = cfg.worktree("checker")
    assert "a pass needs evidence" in (work / "refused.txt").read_text()
    assert "a pass needs evidence" in (work / "refused2.txt").read_text()  # a run that failed is no evidence
    assert "exit 0" in (work / "run.txt").read_text() and "has a" in (work / "run.txt").read_text()
    runs = compute(db)["verify_evidence"]
    newest, older = runs[0], runs[1]
    assert (newest["cmd"], newest["rc"], newest["sha"]) == ("test -f a.txt && echo has a", 0, ctl.mq.head)
    assert older["rc"] == 1 and "has a" in newest["out"]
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
