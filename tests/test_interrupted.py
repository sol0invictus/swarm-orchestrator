from test_swarm import HEAD, WORKERS, commit, drain


def test_a_gate_ended_by_a_signal_is_gated_again_once_then_rejected_as_interrupted(make, tmp_path):
    # The test command kills itself: the run's own mark of an outside signal, not a verdict on the change.
    cfg, db, ctl = make(HEAD + '[merge]\ntest_command = "kill -TERM $$"\n' + WORKERS.format(n=1))
    commit(cfg, "w", "a.txt", "work\n")
    ctl.mq.submit("w", "work")
    drain(ctl)
    sub = db.one("SELECT * FROM submissions")
    assert (sub["status"], sub["reason"]) == ("rejected", "interrupted") and "ended by a signal" in sub[
        "detail"
    ]
    assert ctl.mq.interrupted == {sub["id"]}  # it was queued again once before that


def test_an_interrupted_gate_that_passes_the_second_time_merges(make, tmp_path):
    once = tmp_path / "once"
    cmd = f"if [ -f {once} ]; then exit 0; fi; touch {once}; kill -TERM $$"
    cfg, db, ctl = make(HEAD + f"[merge]\ntest_command = '{cmd}'\n" + WORKERS.format(n=1))
    commit(cfg, "w", "a.txt", "work\n")
    ctl.mq.submit("w", "work")
    drain(ctl)
    assert [s["status"] for s in db.q("SELECT * FROM submissions")] == ["merged"]
