"""Lessons the swarm writes itself, shows at the right moment, and keeps across runs. No model is called."""

import argparse
import json
import urllib.request
from types import SimpleNamespace

import pytest
from conftest import HEAD, WORKERS, commit, drain, serving

from swarm import cli_memory, lessons, memory, study
from swarm.config import ConfigError, load
from swarm.db import DB
from swarm.metrics import compute

REVIEWED = HEAD + "[merge]\nrequired_reviews = 1\n" + WORKERS.format(n=2)


def task(db, title="Fix the parser", owner="w1", body="") -> int:
    return db.x(
        "INSERT INTO tasks(title, body, status, owner, created) VALUES(?,?,'claimed',?,1)", title, body, owner
    )[0]


def texts(db, origin="auto") -> list[str]:
    return [r["text"] for r in db.q("SELECT text FROM lessons WHERE origin=? ORDER BY id", origin)]


def test_a_rejection_and_the_rework_that_merged_become_lessons(make):
    cfg, db, ctl = make(REVIEWED)
    tid = task(db)
    commit(cfg, "w1", "parser.py", "tabs\n")
    first = ctl.mq.submit("w1", "parser", tid)["id"]
    ctl.mq.review("w2", first, False, "tabs break the tokenizer, use spaces")
    (rejected,) = texts(db)
    assert "tabs break the tokenizer" in rejected and "Rejected (review)" in rejected
    assert db.val("SELECT about FROM lessons") == "parser.py"
    commit(cfg, "w1", "parser.py", "spaces\n")
    second = ctl.mq.submit("w1", "parser with spaces", tid)["id"]
    ctl.mq.review("w2", second, True, "spaces now, tokenizer test passes")
    drain(ctl)
    reworked = texts(db)[1]
    assert "rejected first (review: Rejected in review by w2: tabs break" in reworked
    assert "parser with spaces" in reworked and "approved: spaces now" in reworked
    assert len(texts(db)) == 2
    metrics = compute(db)["summary"]
    assert metrics["lessons_automatic"] == 2 and metrics["lessons_by_agents"] == 0


def test_a_refused_submit_is_a_lesson_about_the_files_it_touched(make):
    cfg, db, ctl = make(HEAD + '[merge]\npreflight = "test ! -e bad.txt"\n' + WORKERS.format(n=2))
    commit(cfg, "w1", "bad.txt", "x\n")
    with pytest.raises(ValueError, match="Not submitted"):
        ctl.mq.submit("w1", "bad")
    assert "refused before review" in texts(db)[0] and db.val("SELECT about FROM lessons") == "bad.txt"


def test_repeats_and_the_cap_drop_automatic_lessons(make):
    cfg, db, _ = make(HEAD + "[limits]\nmax_lessons = 1\n" + WORKERS.format(n=1))
    lessons.learn(cfg, db, "one thing", "a.py")
    lessons.learn(cfg, db, "One  thing", "a.py")
    lessons.learn(cfg, db, "another", "b.py")
    assert texts(db) == ["one thing"]


def test_the_swarm_fills_half_the_cap_and_agents_can_still_remember(make):
    cfg, db, _ = make(HEAD + "[limits]\nmax_lessons = 4\n" + WORKERS.format(n=1))
    for n in range(5):
        lessons.learn(cfg, db, f"auto {n}", "a.py")
    assert len(texts(db)) == 2
    lessons.remember(cfg, db, "w1", "mine one")
    lessons.remember(cfg, db, "w1", "mine two")
    with pytest.raises(memory.RecallError):
        lessons.remember(cfg, db, "w1", "mine three")


def test_lessons_are_shown_on_claim_submit_and_review_and_counted(make):
    cfg, db, ctl = make(REVIEWED)
    lessons.remember(cfg, db, "w2", "parser.py: never use tabs", "parser.py")
    lessons.remember(cfg, db, "w2", "unrelated", "docs.md")
    tid = task(db, "Fix the parser", body="see parser.py")
    plain = task(db, "Tune", body="e.g. 1.5 or i.e. nothing")
    assert lessons.claim_note(cfg, db, plain) == ""
    assert lessons.claim_note(cfg, db, tid).startswith("1 lesson about task 1: [1] parser.py: never use tabs")
    commit(cfg, "w1", "parser.py", "x\n")
    sid = ctl.mq.submit("w1", "parser", tid)["id"]
    assert lessons.submit_note(cfg, db, sid) == "1 lesson about parser.py: [1] parser.py: never use tabs"
    assert lessons.review_note(cfg, db, sid).startswith("1 lesson about parser.py")
    assert db.val("SELECT COUNT(*) FROM lesson_shown") == 1  # once per task and lesson
    ctl.mq.review("w2", sid, True, "fine")
    drain(ctl)
    summary = compute(db)["summary"]
    assert summary["lessons_shown"] == 1 and summary["lessons_by_agents"] == 2
    assert summary["first_time_merge_shown"] == 1.0 and summary["first_time_merge_not_shown"] is None


def test_first_time_merge_rate_of_tasks_shown_a_lesson_against_those_not(make):
    cfg, db, ctl = make(REVIEWED)
    lessons.remember(cfg, db, "w2", "keep it small", "a.txt")
    shown, bare = task(db, "shown"), task(db, "bare")
    lessons.show(cfg, db, shown, lessons.relevant(cfg, db, "a.txt"))
    for tid, name in ((shown, "a.txt"), (bare, "b.txt")):
        commit(cfg, "w1", name, "x\n")
        sid = ctl.mq.submit("w1", name, tid)["id"]
        ctl.mq.review("w2", sid, tid == shown, "no" if tid == bare else "ok")
        if tid == bare:
            commit(cfg, "w1", name, "y\n")
            ctl.mq.review("w2", ctl.mq.submit("w1", name, tid)["id"], True, "ok")
        drain(ctl)
    summary = compute(db)["summary"]
    assert summary["first_time_merge_shown"] == 1.0 and summary["first_time_merge_not_shown"] == 0.0


def test_the_claim_and_the_diff_carry_the_lessons_over_the_api(make):
    # A run that never ends by itself: a quiescent one could finish between the test's own calls.
    cfg, db, ctl = make(REVIEWED.replace('stop_when = "quiescent"', 'stop_when = "never"'))
    lessons.remember(cfg, db, "w2", "parser.py needs spaces", "parser.py")
    task_id = db.x("INSERT INTO tasks(title, body, created) VALUES('Fix parser.py', '', 1)")[0]
    with serving(cfg, db, ctl) as (call, _):
        status, got = call("w1", "POST", f"/api/tasks/{task_id}/claim")
        assert status == 200 and "parser.py needs spaces" in got["lessons"]
        commit(cfg, "w1", "parser.py", "x\n")
        status, got = call("w1", "POST", "/api/submit", {"title": "p", "task": task_id})
        assert "parser.py needs spaces" in got["lessons"]
        req = urllib.request.Request(
            f"http://127.0.0.1:{cfg.run.port}/api/submissions/{got['id']}/diff",
            headers={"Authorization": f"Bearer {ctl.token('w2')}"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            assert "1 lesson about parser.py" in r.read().decode()


def _later_run(cfg, tmp_path, name):
    cfg.run.name = name
    ctl = SimpleNamespace(cfg=cfg, db=DB(tmp_path / f"{name}.db"))
    lessons.begin(ctl)
    return ctl


def test_a_new_run_starts_with_what_the_project_kept_and_marks_it(make, tmp_path):
    cfg, db, _ = make(HEAD + WORKERS.format(n=2))
    lessons.remember(cfg, db, "w1", "use spaces", "parser.py")
    lessons.keep_fact(cfg, "w1", "style", "spaces only")
    assert (cfg.project_dir / "memory.db").exists()
    second = _later_run(cfg, tmp_path, "second")
    (row,) = second.db.q("SELECT * FROM lessons")
    assert (row["text"], row["origin"], row["run"]) == ("use spaces", "project", "t")
    assert second.db.val("SELECT body FROM facts WHERE key='style'") == "spaces only (from an earlier run, t)"
    lessons.begin(second)  # a resume does not start the run again
    assert second.db.val("SELECT COUNT(*) FROM lessons") == 1
    lessons.keep_fact(cfg, "w1", "style", "")
    assert not _later_run(cfg, tmp_path, "third").db.q("SELECT * FROM facts")


def test_a_full_project_store_leaves_agents_room_and_facts_are_capped(make, tmp_path):
    cfg, _db, _ = make(HEAD + "[limits]\nmax_lessons = 4\nmax_facts = 2\n" + WORKERS.format(n=1))
    for n in range(4):
        lessons.keep(
            cfg, "INSERT INTO lessons(key, text, about, by, ts, run, origin) VALUES(?,?,?,?,?,?,?)",
            f"p{n}", f"p{n}", "", "w1", n, "t", "agent",
        )  # fmt: skip
    for n in range(3):
        lessons.keep(
            cfg, "INSERT INTO facts(key, body, by, ts, run) VALUES(?,?,?,?,?)", f"k{n}", "b", "w1", n, "t"
        )
    second = _later_run(cfg, tmp_path, "second")
    assert second.db.val("SELECT COUNT(*) FROM lessons") == 2
    assert {r["key"] for r in second.db.q("SELECT key FROM facts")} == {"k1", "k2"}
    for n in range(5):
        lessons.learn(cfg, second.db, f"auto {n}")
    assert texts(second.db) == []
    lessons.remember(cfg, second.db, "w1", "mine one")
    lessons.remember(cfg, second.db, "w1", "mine two")
    with pytest.raises(memory.RecallError):
        lessons.remember(cfg, second.db, "w1", "mine three")


def test_a_lesson_no_run_showed_is_dropped_after_lesson_runs(make, tmp_path):
    cfg, db, _ = make(HEAD + "[limits]\nlesson_runs = 2\n" + WORKERS.format(n=2))
    lessons.remember(cfg, db, "w1", "used one", "a.py")
    lessons.remember(cfg, db, "w1", "ignored one", "b.py")
    second = _later_run(cfg, tmp_path, "second")
    lessons.show(
        cfg, second.db, 1, lessons.relevant(cfg, second.db, "a.py")
    )  # shown: its idle count restarts
    third = _later_run(cfg, tmp_path, "third")
    assert [r["text"] for r in third.db.q("SELECT text FROM lessons")] == ["used one"]
    assert [r["shown"] for r in lessons.listing(cfg.project_dir)] == [1]


def test_memory_run_and_none_keep_nothing_across_runs(make):
    cfg, db, _ = make(HEAD + WORKERS.format(n=1))
    cfg.run.memory = "run"
    lessons.remember(cfg, db, "w1", "stays here", "a.py")
    assert not (cfg.project_dir / "memory.db").exists()
    cfg.run.memory = "none"
    with pytest.raises(memory.RecallError, match="off in this run"):
        lessons.remember(cfg, db, "w1", "no", "")
    assert lessons.relevant(cfg, db, "a.py") == []


def test_memory_setting_is_checked_and_a_study_defaults_to_run(make, tmp_path, monkeypatch):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    assert cfg.run.memory == "project" and cfg.limits.lesson_runs == 5
    with pytest.raises(ConfigError, match="memory must be"):
        load(tmp_path / "swarm.toml", {"run.memory": "forever"})
    seen = []
    monkeypatch.setattr(
        study.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or SimpleNamespace(returncode=0)
    )
    cell = study.Cell("v", 1, {}, tmp_path / "cell")
    study.run_cell(study.Study("s", tmp_path / "swarm.toml", 1, False, tmp_path, [cell]), cell)
    study.run_cell(
        study.Study("s", tmp_path / "swarm.toml", 1, False, tmp_path, [cell]),
        study.Cell("w", 1, {"run.memory": "project"}, tmp_path / "cell2"),
    )
    assert 'run.memory="run"' in seen[0] and 'run.memory="project"' in seen[1]


def test_the_operator_lists_forgets_exports_and_imports(make, tmp_path, capsys):
    cfg, db, _ = make(HEAD + WORKERS.format(n=1))
    lessons.remember(cfg, db, "w1", "helps often", "a.py")
    lessons.remember(cfg, db, "w1", "never shown", "b.py")
    lessons.keep_fact(cfg, "w1", "style", "spaces")
    lessons.show(cfg, db, 1, lessons.relevant(cfg, db, "a.py"))
    project = str(cfg.project_dir.parent)

    def run(action, arg=None):
        cli_memory.run(argparse.Namespace(action=action, arg=arg, project=project))
        return capsys.readouterr().out

    listed = run("list").splitlines()
    assert "helps often" in listed[0] and "shown 1" in listed[0] and "never shown" in listed[1]
    dump = run("export")
    assert [json.loads(x)["kind"] for x in dump.splitlines()] == ["lesson", "lesson", "fact"]
    assert run("forget", "1").strip() == "forgotten" and run("forget", "1").strip() == "no lesson 1"
    (tmp_path / "dump.jsonl").write_text(dump)
    assert run("import", str(tmp_path / "dump.jsonl")).strip() == "imported 1 lessons, 0 facts"
    assert len(run("list").splitlines()) == 2


def test_memory_commands_name_a_bad_line_refuse_unknown_kinds_and_create_nothing(make, tmp_path, capsys):
    cfg, db, _ = make(HEAD + WORKERS.format(n=1))
    lessons.remember(cfg, db, "w1", "kept", "a.py")
    project, nowhere = str(cfg.project_dir.parent), tmp_path / "nowhere"
    nowhere.mkdir()

    def run(action, arg=None, where=project):
        try:
            cli_memory.run(argparse.Namespace(action=action, arg=arg, project=str(where)))
        except SystemExit as e:
            return f"exit: {e.code}"
        return capsys.readouterr().out.strip()

    good = json.dumps({"kind": "lesson", "text": "only the text"})  # the optional fields take their defaults
    for lines, said in (
        ([good, "{not json"], "line 2 is not JSON"),
        (
            [good, json.dumps({"kind": "rumour", "text": "x"})],
            "line 2: the kind is one of lesson, fact, not 'rumour'",
        ),
        ([json.dumps({"kind": "fact", "key": "k"})], "line 1: a fact needs body"),
        ([json.dumps({"kind": "lesson", "text": " "})], "line 1: a lesson needs text"),
    ):
        (tmp_path / "in.jsonl").write_text("\n".join(lines) + "\n")
        assert run("import", str(tmp_path / "in.jsonl")).startswith(f"exit: swarm: {said}")
    assert [r["text"] for r in lessons.listing(cfg.project_dir)] == ["kept"]  # a bad file imports nothing
    (tmp_path / "in.jsonl").write_text(
        good + "\n" + json.dumps({"kind": "fact", "key": "k", "body": "b"}) + "\n"
    )
    assert run("import", str(tmp_path / "in.jsonl")) == "imported 1 lessons, 1 facts"
    assert (
        run("forget", "abc")
        == "exit: swarm: memory forget needs a lesson id (a number from `swarm memory list`), not 'abc'"
    )
    assert run("import", str(tmp_path / "missing.jsonl")).startswith("exit: swarm: [Errno 2]")
    for action in ("list", "export"):
        assert (
            run(action, where=nowhere)
            == f"exit: swarm: there is no project memory at {nowhere}/.swarm/memory.db"
        )
    assert run("forget", "1", where=nowhere).startswith("exit: swarm: there is no project memory")
    assert not (nowhere / ".swarm").exists()


def test_a_cap_of_one_brings_one_lesson_from_the_project(make, tmp_path):
    cfg, _db, _ = make(HEAD + "[limits]\nmax_lessons = 1\n" + WORKERS.format(n=1))
    for n in range(3):
        lessons.keep(
            cfg, "INSERT INTO lessons(key, text, about, by, ts, run, origin) VALUES(?,?,?,?,?,?,?)",
            f"p{n}", f"p{n}", "", "w1", n, "t", "agent",
        )  # fmt: skip
    assert _later_run(cfg, tmp_path, "second").db.val("SELECT COUNT(*) FROM lessons") == 1
