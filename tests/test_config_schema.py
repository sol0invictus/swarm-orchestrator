"""A wrong config is refused in one line that names the table and the key, before anything runs, and
reading a config (status, a hub save) writes nothing."""

import json
import re
from pathlib import Path

import pytest
from conftest import HEAD, swarm

from swarm import hubconfig, live
from swarm.config import ConfigError, load, read
from swarm.controller import Controller
from swarm.db import DB

AGENT = '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\n'


def config(tmp_path, extra: str = "", agent: str = "", run: str = "") -> str:
    path = tmp_path / "swarm.toml"
    path.write_text(HEAD.replace("{port}", "0") + run + "\n" + extra + "\n" + AGENT + agent)
    return str(path)


REFUSED = [  # (extra, agent, run), what the one line says
    (('[limits]\nmax_turns = "5"', "", ""), "[limits] max_turns must be a whole number, not '5'"),
    (("", 'count = "3"', ""), "agent w count must be a whole number, not '3'"),
    (("", "count = -2", ""), "agent w count must be at least 0, not -2"),
    (("", "", 'board = "no"'), "[run] board must be true or false, not 'no'"),
    (("[limits]\nmax_parallel = 0", "", ""), "[limits] max_parallel must be at least 1, not 0"),
    (("[limits]\npoll_seconds = 0", "", ""), "[limits] poll_seconds must be more than 0, not 0"),
    (("[limits]\nmax_turnz = 3", "", ""), "[limits]: unknown key 'max_turnz' (did you mean 'max_turns'?)"),
    (('[[tasks]]\ntitle = "a"\nbogus = 1', "", ""), "[[tasks]] #1: unknown key 'bogus'"),
    (
        ('[[tasks]]\ntitle = "a"\ndeps = [2]\n[[tasks]]\ntitle = "b"', "", ""),
        "[[tasks]] #1 deps: 2 is not an earlier task",
    ),
    (('[[tasks]]\ntitle = "a"\ndeps = [1]', "", ""), "[[tasks]] #1 deps: 1 is not an earlier task"),
    (
        ('[[tasks]]\ntitle = "a"\n[[tasks]]\ntitle = "b"\ndeps = [0]', "", ""),
        "[[tasks]] #2 deps must be at least 1, not 0",
    ),
    (('[[tasks]]\ntitle = "a"\ndeps = ["1"]', "", ""), "[[tasks]] #1 deps must be a list of whole numbers"),
    (
        ('[[waves]]\nat_minute = 1\nagent = "w"\nadd = -3', "", ""),
        "[[waves]] #1 add must be at least 1, not -3",
    ),
    (
        ('[[waves]]\nat_minute = -1\nagent = "w"\nadd = 1', "", ""),
        "[[waves]] #1 at_minute must be at least 0, not -1",
    ),
    (("[lanes]\nx = 3", "", ""), "[lanes] must give each lane name a string"),
    (('[prices.m]\ninput = 1\noutput = "a"', "", ""), "[prices.m] output must be a number, not 'a'"),
    (("[prices.m]\ninput = -1\noutput = 1", "", ""), "[prices.m] input must be at least 0, not -1"),
    (("[prices.m]\noutput = 1", "", ""), "[prices.m]: input is required"),
    (
        ('[sandbox]\nnetwork = "wide"', "", ""),
        "[sandbox] network must be one of open, model, none, not 'wide'",
    ),
    (("[run2]\nx = 1", "", ""), "the config: unknown key 'run2' (did you mean 'run'?)"),
    (("", "", 'tasks_file = "nope.jsonl"'), "[run] tasks_file: cannot read"),
    (
        (
            '[[agents]]\nname = "boss"\nharness = "command"\ncommand = "true"\nalso_reports_to = ["w"]',
            'also_reports_to = ["boss"]',
            "",
        ),
        "reporting lines go round in a loop",
    ),
    (("", 'reports_to = "ghost"', ""), "agent w reports_to: 'ghost' is not another agent template"),
    (
        ('[org]\nclaim = "lottery"', "", ""),
        "[org] claim must be one of open, assigned, auction, not 'lottery'",
    ),
]


@pytest.mark.parametrize(("parts", "said"), REFUSED, ids=[s for _, s in REFUSED])
def test_a_wrong_config_is_refused_in_one_line_naming_the_table_and_key(tmp_path, parts, said):
    path = config(tmp_path, *parts)
    with pytest.raises(ConfigError) as refused:
        read(path)
    assert said in str(refused.value) and "\n" not in str(refused.value)
    # The command line says the same, in one line, with no traceback and a failing exit.
    done = swarm("status", path)
    assert (
        (done.returncode, done.stdout) == (1, "") and said in done.stderr and "Traceback" not in done.stderr
    )


def test_set_overrides_are_checked_like_the_file(tmp_path):
    path = config(tmp_path)
    with pytest.raises(ConfigError, match="max_turns must be a whole number, not 'five'"):
        read(path, {"limits.max_turns": "five"})
    assert read(path, {"limits.max_open_submissions": 0}).limits.max_open_submissions == 0  # no cap


def test_a_bad_tasks_file_line_is_named(tmp_path):
    (tmp_path / "tasks.jsonl").write_text('{"title": "a"}\n{"title": \n')
    with pytest.raises(ConfigError, match=r"^tasks.jsonl line 2 is not JSON"):
        read(config(tmp_path, run='tasks_file = "tasks.jsonl"'))
    (tmp_path / "tasks.jsonl").write_text('{"title": "a"}\n{"title": "b", "deps": [1], "lane": "x"}\n')
    cfg = read(config(tmp_path, run='tasks_file = "tasks.jsonl"'))
    assert [(t["title"], t["deps"]) for t in cfg.tasks] == [("a", []), ("b", [1])]


def test_reading_a_config_writes_nothing(tmp_path):
    """`swarm status` and a hub save of a config whose repo is missing do not make the repo."""
    path = tmp_path / "swarm.toml"
    path.write_text(Path(config(tmp_path)).read_text().replace('repo = "repo"', 'repo = "fresh"'))
    done = swarm("status", str(path))
    assert done.returncode == 1 and "Traceback" not in done.stderr
    assert hubconfig.check(tmp_path, path.read_text()) == "config"
    assert not (tmp_path / "fresh").exists() and not (tmp_path / ".swarm").exists()
    assert (load(path).run.repo, (tmp_path / "fresh" / ".git").is_dir()) == (str(tmp_path / "fresh"), True)


def test_a_hub_save_checks_each_study_variant_and_its_booleans(tmp_path):
    config(tmp_path)
    study = '[study]\nname = "s"\nbase = "swarm.toml"\n'
    assert (
        hubconfig.check(tmp_path, study + '[[variants]]\nname = "a"\n[variants.set]\n"agents.w.count" = 2\n')
        == "study"
    )
    with pytest.raises(
        ValueError, match="variant b: override agents.ghost.count: no agent template named 'ghost'"
    ):
        hubconfig.check(
            tmp_path, study + '[[variants]]\nname = "b"\n[variants.set]\n"agents.ghost.count" = 1\n'
        )
    with pytest.raises(ValueError, match=r"\[study\] clone_repo must be true or false, not 'false'"):
        hubconfig.check(tmp_path, study + 'clone_repo = "false"\n')


def test_a_failed_first_setup_leaves_nothing_and_the_next_start_does_it_all(tmp_path):
    """Setup of a new run is one transaction: a decision that cannot be opened (one voter) leaves no
    token, no start time and no tasks behind, so a fixed config starts the run from the beginning."""
    tasks = '[[tasks]]\ntitle = "a"\n[[tasks]]\ntitle = "b"\ndeps = [1]\n'
    path = config(tmp_path, tasks + '[[decisions]]\nquestion = "q"\noptions = ["x", "y"]\n')
    cfg = load(path)  # a missing repo folder becomes a fresh workspace
    cfg.data_dir.mkdir(parents=True)
    db = DB(cfg.data_dir / "swarm.db")
    ctl = Controller(cfg, db)
    with pytest.raises(ValueError, match="nobody to decide this with"):
        ctl.setup()
    ctl.release()
    assert (db.meta("started_at"), db.meta("operator_hash"), db.val("SELECT COUNT(*) FROM tasks")) == (
        None,
        None,
        0,
    )
    ctl = Controller(load(path, {"agents.w.count": 2}), db)
    ctl.setup()
    assert [(t["title"], t["deps"]) for t in db.q("SELECT * FROM tasks ORDER BY id")] == [
        ("a", ""),
        ("b", "1"),
    ]
    ctl.release()


def test_status_and_report_of_a_run_that_never_started(tmp_path):
    data = tmp_path / ".swarm" / "t"
    data.mkdir(parents=True)
    DB(data / "swarm.db").close()
    done = swarm("status", str(data))
    assert done.returncode == 0 and "t has not started" in done.stdout, done.stderr
    done = swarm("report", str(data))
    assert done.returncode == 1 and done.stderr.strip() == "swarm: t has not started"


def test_live_set_checks_the_value_like_the_config(tmp_path):
    cfg = read(config(tmp_path))
    for setting, said in (
        ("limits.max_turns=2.5", "must be a whole number, not 2.5"),
        ("limits.max_turns=-1", "must be at least 0, not -1"),
        ("limits.max_parallel=0", "must be at least 1, not 0"),
        ("limits.lesson_runs=3", "read only when the run starts"),
        ("limits.max_turnz=3", "did you mean 'max_turns'?"),
        ("run.port=1", "only limits.* can"),
    ):
        with pytest.raises(ConfigError, match=re.escape(said)):
            live.live_set(cfg, setting)
    assert live.live_set(cfg, "limits.max_parallel=3") == ("limits.max_parallel", 8, 3)
    assert live.live_set(cfg, "limits.max_usd=2") == ("limits.max_usd", 0.0, 2.0)


def test_a_manifest_config_round_trips(tmp_path, make):
    """What a run records as its config parses again, as forks and resumes do."""
    cfg, db, ctl = make(HEAD + '[[tasks]]\ntitle = "a"\n' + AGENT)
    raw = json.loads(db.meta("manifest"))["config"]
    from swarm.config import parse

    assert parse(raw, cfg.data_dir, cfg.data_dir).tasks == cfg.tasks
    ctl.release()
