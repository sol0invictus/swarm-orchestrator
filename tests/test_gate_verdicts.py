"""What the gate's steps and the hidden eval accept as a verdict, and what they treat as no verdict."""

import asyncio

from conftest import HEAD, WORKERS, commit, drain, statuses

from swarm.mergeq import parse_score

SCORE = HEAD + '[merge]\nscore_command = "{cmd}"\n' + WORKERS.format(n=3)


def rows(db):
    return [(s["status"], s["reason"]) for s in db.q("SELECT * FROM submissions ORDER BY id")]


def test_a_score_that_is_not_a_finite_number_is_no_score(make):
    assert parse_score("NaN") is None and parse_score('{"score": Infinity}') is None
    assert parse_score("-Infinity") is None and parse_score("2.5") == 2.5
    cfg, db, ctl = make(SCORE.replace("{cmd}", "cat score.txt"), files={"score.txt": "5\n"})
    commit(cfg, "w1", "score.txt", "NaN\n")
    ctl.mq.submit("w1", "nan")
    drain(ctl)
    commit(cfg, "w2", "score.txt", "4\n")
    ctl.mq.submit("w2", "worse")
    drain(ctl)
    assert rows(db) == [("rejected", "score"), ("rejected", "score")]
    assert (
        "must not score below the current 5" in db.one("SELECT detail FROM submissions WHERE id=2")["detail"]
    )


def test_without_a_baseline_the_score_step_refuses_and_says_why(make):
    # The branch as it is prints a number but fails: that is no baseline.
    cfg, db, ctl = make(SCORE.replace("{cmd}", "cat score.txt; test -f ok"), files={"score.txt": "5\n"})
    commit(cfg, "w1", "ok", "")
    commit(cfg, "w1", "score.txt", "4\n")
    ctl.mq.submit("w1", "adds ok")
    drain(ctl)
    sub = db.one("SELECT * FROM submissions")
    assert (sub["status"], sub["reason"]) == ("rejected", "score")
    assert "No score could be measured on swarm/t/main as it is (exit 1)" in sub["detail"]
    assert not db.q("SELECT * FROM meta WHERE key LIKE 'score:%'")


def test_a_baseline_ended_by_a_signal_gates_the_change_again(make, tmp_path):
    once = tmp_path / "once"
    cmd = f"if [ ! -f {once} ]; then touch {once}; kill -TERM $$; fi; cat score.txt"
    cfg, db, ctl = make(SCORE.replace("{cmd}", cmd), files={"score.txt": "5\n"})
    commit(cfg, "w1", "score.txt", "6\n")
    ctl.mq.submit("w1", "better")
    drain(ctl)
    assert rows(db) == [("merged", "")]


def test_a_second_interruption_of_a_batch_gates_each_change_alone(make, tmp_path):
    alone = tmp_path / "alone"  # a.txt was gated on its own
    gate = (
        f"if [ -f a.txt ] && [ -f b.txt ] && [ ! -f {alone} ]; then kill -TERM $$; fi; "
        f"if [ -f a.txt ] && [ ! -f b.txt ]; then touch {alone}; fi"
    )
    cfg, db, ctl = make(HEAD + f'[merge]\ntest_command = "{gate}"\nbatch_size = 2\n' + WORKERS.format(n=2))
    commit(cfg, "w1", "a.txt", "a\n")
    ctl.mq.submit("w1", "a")
    commit(cfg, "w2", "b.txt", "b\n")
    ctl.mq.submit("w2", "b")
    drain(ctl)
    assert statuses(db) == ["merged", "merged"]


def test_an_eval_cut_short_is_not_kept_and_the_final_eval_runs_it_again(make, tmp_path):
    once = tmp_path / "once"
    cmd = f"if [ ! -f {once} ]; then touch {once}; kill -TERM $$; fi; echo 0.9"
    _, db, ctl = make(HEAD + f'[eval]\ncommand = "{cmd}"\n' + WORKERS.format(n=1))
    asyncio.run(ctl.mq.evaluate())
    asyncio.run(ctl.mq.evaluate())  # not tried again before the final eval
    assert not db.q("SELECT * FROM evals")
    asyncio.run(ctl.mq.evaluate(final=True))
    assert [e["score"] for e in db.q("SELECT score FROM evals")] == [0.9]
