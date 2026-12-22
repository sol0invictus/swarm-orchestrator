import pytest
from test_swarm import WITH_MODS, WORKERS, commit, drain

from swarm.config import ConfigError, load


def test_a_mod_judge_reads_the_change_instead_of_a_model(make, tmp_path):
    cfg, db, ctl = make(
        WITH_MODS + '[merge]\njudge_kind = "small"\njudge = "At most 50 added lines."\n' + WORKERS.format(n=1)
    )
    commit(cfg, "w", "big.txt", "x\n" * 60)
    ctl.mq.submit("w", "big")
    commit(cfg, "w", "small.txt", "y\n")
    drain(ctl)
    row = db.one("SELECT * FROM submissions")
    assert (row["status"], row["reason"]) == ("rejected", "judge") and "adds 60 lines" in row["detail"]
    with pytest.raises(ConfigError, match=r"\[merge\] .*must be one of: .*model"):
        load(tmp_path / "swarm.toml", {"merge.judge_kind": "nope"})
