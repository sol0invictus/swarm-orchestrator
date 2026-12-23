import time

from conftest import NEVER, serving
from test_failures import fake_claude, wait_for

STUBBORN = """
[limits]
turn_timeout_minutes = 0.03
[[agents]]
name = "a"
harness = "command"
command = "trap '' TERM; while true; do echo working; sleep 0.1; done"
"""


def test_a_turn_that_never_ends_is_cut_at_the_timeout_and_counts_as_a_failure(make):
    cfg, db, ctl = make(NEVER + STUBBORN)
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM turns") == 1, 40)
        time.sleep(1)
    turn = db.one("SELECT * FROM turns")
    assert 1.5 < turn["ended"] - turn["started"] < 15 and "timed out" in turn["error"]
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule='timeout' AND agent='a'") == 1
    a = db.agent("a")
    assert a["failures"] == 1 and a["hold"] == "" and 10 < a["not_before"] - time.time() <= 20  # it backs off
    assert db.val("SELECT COUNT(*) FROM turns") == 1  # no turn right after it
    assert not any(rt.proc for rt in ctl.runtime.values())


def test_a_harness_that_hangs_every_turn_is_paused_like_any_failing_one(make):
    cfg, db, ctl = make(NEVER + STUBBORN)
    db.x("UPDATE agents SET failures=2 WHERE name='a'")  # two turns timed out already
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["hold"] == "paused", 40)
    a = db.agent("a")
    assert a["held_by"] == "failure" and a["note"].startswith("paused after 3 failed turns in a row")


FAKE_CLAUDE = """#!/bin/bash
[ "$1" = "--version" ] && echo "fake" && exit 0
call() { echo '{"type":"assistant","message":{"id":"'$1'","usage":{"input_tokens":100,"output_tokens":10},"content":[{"type":"text","text":"x"}]}}'; }
call m1; call m1; sleep 2.5; call m2
sleep 6
echo '{"type":"result","total_cost_usd":0.5,"usage":{"input_tokens":300,"output_tokens":40}}'
"""


def test_tokens_are_counted_while_the_turn_runs_and_replaced_by_the_final_totals(make, tmp_path, monkeypatch):
    cfg, db, ctl = fake_claude(make, tmp_path, monkeypatch, "")
    (tmp_path / "bin" / "claude").write_text(FAKE_CLAUDE)
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["tokens_in"] == 200, 20)
        row = db.agent("a")
        assert (row["tokens_in"], row["tokens_out"], row["turns"]) == (200, 20, 0)  # m1 once, m2 once
        assert row["state"] == "running" and 0 <= time.time() - row["turn_started"] < 6
        wait_for(lambda: db.agent("a")["turns"] == 1, 30)
    row = db.agent("a")
    assert (row["tokens_in"], row["tokens_out"], row["usd"]) == (300, 40, 0.5)
    assert db.one("SELECT tokens_in, usd FROM turns") == {"tokens_in": 300, "usd": 0.5}


def test_a_turn_is_stopped_when_it_uses_up_the_agents_budget(make, tmp_path, monkeypatch):
    cfg, db, ctl = fake_claude(make, tmp_path, monkeypatch, "")
    (tmp_path / "bin" / "claude").write_text(FAKE_CLAUDE)
    cfg.limits.max_tokens = 150  # the second call takes it past
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1, 30)
    turn = db.one("SELECT * FROM turns")
    assert turn["error"] == "token budget used" and turn["usd"] == 0  # cut before the final line
    assert db.agent("a")["failures"] == 0 and db.agent("a")["state"] == "exhausted"
