import pytest
from conftest import WITH_MODS, WORKERS, commit, drain

from swarm.config import ConfigError, load


def test_merge_steps_are_named_and_ordered(make, tmp_path):
    # Default order: tests, checks, judge, score. With `steps` a config reorders or drops steps.
    cfg, db, ctl = make(
        WITH_MODS.replace('"quiescent"', '"never"')
        + '[merge]\ntest_command = "false"\nchecks = ["no-todo"]\nsteps = ["no-todo", "tests"]\n'
        + WORKERS.format(n=2)
    )
    commit(cfg, "w1", "a.txt", "TODO: write this\n")
    ctl.mq.submit("w1", "half done")
    drain(ctl)
    # The check ran before the tests, which would also have failed.
    assert [(s["status"], s["reason"]) for s in db.q("SELECT * FROM submissions")] == [
        ("rejected", "no-todo")
    ]
    with pytest.raises(ConfigError, match=r"\[merge\] steps must be one of tests.*, not 'nope'"):
        load(tmp_path / "swarm.toml", {"merge.steps": ["tests", "nope"]})
