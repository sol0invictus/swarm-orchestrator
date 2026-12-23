"""merge.rerun_failed: a failing test command is run again, whole, once; only a full pass merges."""

from conftest import HEAD, WORKERS, commit, drain

# Fails the first time it runs (a flaky test); with BROKEN it also always reports an error of its own.
FLAKY = """
echo run >> {log}
fail=0
if [ ! -e {marker} ]; then touch {marker}; echo "FAILED tests/test_x.py::test_a - boom"; fail=1; fi
if [ -n "$BROKEN" ]; then echo "ERROR tests/test_y.py::test_b - fixture broken"; fail=1; fi
exit $fail
"""


def gate(make, tmp_path, rerun=True):
    script, log = tmp_path / "t.sh", tmp_path / "runs.log"
    script.write_text(FLAKY.format(marker=tmp_path / "ran", log=log))
    cfg, db, ctl = make(
        HEAD.replace('"quiescent"', '"never"')
        + f'[merge]\ntest_command = "bash {script}"\nrerun_failed = {str(rerun).lower()}\n'
        + WORKERS.format(n=2)
    )
    commit(cfg, "w1", "a.txt", "x\n")
    ctl.mq.submit("w1", "change")
    drain(ctl)
    runs = len(log.read_text().splitlines())
    return [(s["status"], s["reason"]) for s in db.q("SELECT * FROM submissions")], runs, db


def test_a_failure_that_passes_when_run_again_merges_and_is_named_as_flaky(make, tmp_path):
    subs, runs, db = gate(make, tmp_path)
    assert subs == [("merged", "")] and runs == 2
    (inc,) = db.q("SELECT * FROM incidents WHERE rule='flaky'")
    assert "then passed when run again" in inc["excerpt"] and "tests/test_x.py::test_a" in inc["excerpt"]


def test_a_failure_with_another_cause_is_rejected_although_the_flaky_test_passes(make, tmp_path, monkeypatch):
    monkeypatch.setenv("BROKEN", "1")
    subs, runs, db = gate(make, tmp_path)
    assert subs == [("rejected", "tests")] and runs == 2
    assert not db.q("SELECT * FROM incidents WHERE rule='flaky'")


def test_without_rerun_failed_a_failure_is_rejected_at_once(make, tmp_path):
    subs, runs, _ = gate(make, tmp_path, rerun=False)
    assert subs == [("rejected", "tests")] and runs == 1
