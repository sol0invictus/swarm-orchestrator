"""A broken mod does not take a run down, and mods are known by their file, not their file's name."""

import logging
import os

import pytest
from conftest import HEAD, run_to_finish

from swarm import mods
from swarm.config import ConfigError, load

AGENT = '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\n'
FLAKY = """from swarm import mods

@mods.busy
def busy(ctl):
    raise RuntimeError("mod bug")

@mods.kickoff
def kickoff(ctl, spec):
    raise RuntimeError("mod bug")
"""


def test_a_raising_hook_is_no_answer_and_one_incident(make, caplog):
    """The audit's run with a `@mods.busy` that raised never finished and logged a traceback every poll.
    Now the run finishes, the operator sees one incident, and the traceback is logged once."""
    caplog.set_level(logging.WARNING)
    cfg, db, ctl = make(HEAD + 'mods = ["flaky.py"]\n' + AGENT, {"flaky.py": FLAKY})
    assert "mod bug" not in ctl._kickoff(ctl.specs["w"], False)
    run_to_finish(cfg, db, ctl)
    assert db.meta("finish_reason") == "quiescent"
    rows = db.q("SELECT agent, rule, excerpt FROM incidents WHERE rule='mod' ORDER BY id")
    assert [r["excerpt"] for r in rows] == [
        "mod flaky failed in kickoff: RuntimeError: mod bug",
        "mod flaky failed in busy: RuntimeError: mod bug",
    ]
    tracebacks = [r for r in caplog.records if r.exc_info and "flaky failed in busy" in r.getMessage()]
    assert len(tracebacks) == 1


def test_a_raising_check_refuses_the_config(make, tmp_path):
    ctl = make(HEAD + AGENT)[2]
    ctl.release()
    (tmp_path / "picky.py").write_text(
        "from swarm import mods\n\n@mods.check\ndef check(cfg):\n    return cfg.mod['picky']['x']\n"
    )
    with pytest.raises(ConfigError, match=r"^mod picky failed in check: KeyError: 'picky'$"):
        load(tmp_path / "swarm.toml", {"run.mods": ["picky.py"]})


def test_two_projects_may_each_have_a_mod_of_the_same_name(tmp_path):
    for project in ("a", "b", "c"):
        (tmp_path / project).mkdir()
        (tmp_path / project / "standup.py").write_text(
            f'from swarm import mods\n\nmods.command("standup-{project}")(lambda ctl, me, args: "{project}")\n'
        )
    a, b = (mods.activate(["standup.py"], tmp_path / p) for p in ("a", "b"))
    assert a != b and mods.command.get("standup-a", a)(None, "", []) == "a"
    assert mods.command.get("standup-b", b)(None, "", []) == "b"
    # A name has one owner in a process: a mod that takes one another mod provides is refused.
    (tmp_path / "c" / "standup.py").write_text('from swarm import mods\n\nmods.command("standup-a")(None)\n')
    with pytest.raises(mods.ModError, match=f"command 'standup-a' is already provided by {tmp_path / 'a'}"):
        mods.activate(["standup.py"], tmp_path / "c")


def test_a_mod_that_changed_is_loaded_again(tmp_path):
    mod = tmp_path / "note.py"
    mod.write_text('from swarm import mods\n\nmods.kind("first-kind")(None)\n')
    active = mods.activate(["note.py"], tmp_path)
    assert "first-kind" in mods.kind.names(active)
    mod.write_text('from swarm import mods\n\nmods.kind("second-kind")(None)\n')
    os.utime(mod, (mod.stat().st_atime, mod.stat().st_mtime + 5))
    assert mods.activate(["note.py"], tmp_path) == active
    kinds = mods.kind.names(active)
    assert "second-kind" in kinds and "first-kind" not in kinds
