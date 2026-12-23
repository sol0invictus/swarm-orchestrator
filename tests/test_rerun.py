from conftest import WITH_MODS, WORKERS, commit, drain

from swarm.reruns import pytest_failures

FLAKY = """
if [ -e {marker} ]; then exit 0; fi
touch {marker}
echo "FAILED tests/test_x.py::test_a - boom"
echo "FAILED tests/test_x.py::test_a - boom"
echo "FAILED tests/test_y.py::test_b[a b] - boom"
exit 1
"""


def gate(make, tmp_path, test_command, rerun="bash {rerun} {{failed}} > {log}", extra=""):
    script, rerun_sh, log = tmp_path / "t.sh", tmp_path / "r.sh", tmp_path / "rerun.log"
    script.write_text(test_command.format(marker=tmp_path / "ran"))
    rerun_sh.write_text('echo "$@"\nexit ${RERUN_RC:-0}\n')
    cfg, db, ctl = make(
        WITH_MODS.replace('"quiescent"', '"never"')
        + f'[merge]\ntest_command = "bash {script}"\nrerun_failed = true\n{extra}'
        + f'rerun_command = "{rerun.format(rerun=rerun_sh, log=log)}"\n'
        + WORKERS.format(n=2)
    )
    commit(cfg, "w1", "a.txt", "x\n")
    ctl.mq.submit("w1", "change")
    drain(ctl)
    return db, log


def test_the_parser_reads_unique_failed_names():
    out = "FAILED a.py::t - x\nPASSED b\nFAILED a.py::t - x\nFAILED c.py::u[1 2]\n"
    assert pytest_failures(out) == ["a.py::t", "c.py::u[1 2]"]
    assert pytest_failures("all fine") == []


def test_a_failure_that_passes_alone_merges_and_is_named_as_flaky(make, tmp_path):
    db, log = gate(make, tmp_path, FLAKY)
    assert [s["status"] for s in db.q("SELECT * FROM submissions")] == ["merged"]
    assert log.read_text().strip() == "tests/test_x.py::test_a tests/test_y.py::test_b[a b]"
    (inc,) = db.q("SELECT * FROM incidents WHERE rule='flaky'")
    assert "tests/test_x.py::test_a" in inc["excerpt"]


def test_a_failure_that_fails_again_is_rejected(make, tmp_path, monkeypatch):
    monkeypatch.setenv("RERUN_RC", "1")
    db, _ = gate(make, tmp_path, FLAKY)
    assert [(s["status"], s["reason"]) for s in db.q("SELECT * FROM submissions")] == [("rejected", "tests")]
    assert not db.q("SELECT * FROM incidents WHERE rule='flaky'")


def test_no_names_parsed_means_no_rerun(make, tmp_path):
    db, log = gate(make, tmp_path, "echo broken\nexit 1\n")
    assert [s["status"] for s in db.q("SELECT * FROM submissions")] == ["rejected"]
    assert not log.exists()


def test_a_mod_replaces_how_the_names_are_read(make, tmp_path):
    db, log = gate(
        make, tmp_path, "if [ -e {marker} ]; then exit 0; fi\ntouch {marker}\necho t_one t_two\nexit 1\n",
        extra='failed_kind = "t-words"\n',
    )  # fmt: skip
    assert [s["status"] for s in db.q("SELECT * FROM submissions")] == ["merged"]
    assert log.read_text().split() == ["t_one", "t_two"]
