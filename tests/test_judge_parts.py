import pytest
from conftest import HEAD, WORKERS, commit, drain, statuses

from swarm.config import ConfigError, load
from swarm.gatejudge import split

JUDGE = '[merge]\njudge = "Accurate."\njudge_part_chars = 500\n'
FILE = "line of text\n" * 25  # 325 characters: one file fills most of a part


def test_a_change_is_split_into_parts_of_whole_files():
    diff = "".join(f"diff --git a/{n} b/{n}\n+{n}\n" for n in "abc")
    assert split(diff, 1000) == [diff]
    assert split(diff, 30) == [f"diff --git a/{n} b/{n}\n+{n}\n" for n in "abc"]
    long = "diff --git a/x b/x\n" + "y" * 100
    assert [len(p) for p in split(long, 60)] == [60, 59] and "".join(split(long, 60)) == long
    assert split("", 10) == []


def scripted(monkeypatch, reject_part=0):
    asked = []

    def ask(harness, model, prompt, timeout=300):
        asked.append(prompt)
        if "of the change:\n" in prompt:  # a call about one part
            part = int(prompt.split("Part ")[1].split(" of")[0])
            return {"accept": part != reject_part, "feedback": f"part {part} noted"}
        return {"accept": "reject" not in prompt, "feedback": "Drawn over the parts."}

    monkeypatch.setattr("swarm.judge.ask", ask)
    return asked


def submit_three(cfg, ctl):
    for name in "abc":
        commit(cfg, "w", f"{name}.txt", FILE)
    ctl.mq.submit("w", "three files")
    drain(ctl)


def test_a_long_change_is_judged_in_parts_then_once_over_the_verdicts(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + WORKERS.format(n=1))
    asked = scripted(monkeypatch)
    submit_three(cfg, ctl)
    assert statuses(db) == ["merged"] and len(asked) == 4  # three parts, then one verdict
    assert "Part 1 of 3" in asked[0] and "Part 2: accept. part 2 noted" in asked[3]


def test_one_rejected_part_can_decide_the_change(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + WORKERS.format(n=1))
    scripted(monkeypatch, reject_part=2)
    submit_three(cfg, ctl)
    row = db.one("SELECT * FROM submissions")
    assert (row["status"], row["reason"]) == ("rejected", "judge") and "Drawn over the parts." in row[
        "detail"
    ]


def test_a_change_longer_than_the_judge_reads_is_refused_unread(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + "judge_max_parts = 2\n" + WORKERS.format(n=1))
    asked = scripted(monkeypatch)
    submit_three(cfg, ctl)
    row = db.one("SELECT * FROM submissions")
    assert (row["status"], row["reason"]) == ("rejected", "judge") and not asked
    assert "3 parts" in row["detail"] and "reads at most 2" in row["detail"]


def test_a_judge_that_cannot_be_run_says_nothing_about_the_change(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + "[limits]\ntest_timeout_minutes = 1\n" + WORKERS.format(n=1))
    timeouts = []

    def ask(harness, model, prompt, timeout=300):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise ValueError("the judge did not return JSON: Error: overloaded")
        return {"accept": True, "feedback": "Fine."}

    monkeypatch.setattr("swarm.judge.ask", ask)
    commit(cfg, "w", "a.txt", "x\n")
    ctl.mq.submit("w", "tiny")
    drain(ctl)
    row = db.one("SELECT * FROM submissions")
    assert (row["status"], row["regated"]) == ("merged", 1)  # gated again, not rejected
    assert all(t <= 60 for t in timeouts)  # within the gate's own time


def test_a_judge_that_keeps_failing_is_rejected_as_interrupted(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + WORKERS.format(n=1))

    def ask(harness, model, prompt, timeout=300):
        raise OSError("claude: not found")

    monkeypatch.setattr("swarm.judge.ask", ask)
    commit(cfg, "w", "a.txt", "x\n")
    ctl.mq.submit("w", "tiny")
    drain(ctl)
    row = db.one("SELECT * FROM submissions")
    assert (row["status"], row["reason"]) == ("rejected", "interrupted") and "could not be run" in row[
        "detail"
    ]


def test_a_short_change_is_one_call(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + WORKERS.format(n=1))
    asked = scripted(monkeypatch)
    commit(cfg, "w", "a.txt", "x\n")
    ctl.mq.submit("w", "tiny")
    drain(ctl)
    assert statuses(db) == ["merged"] and len(asked) == 1


@pytest.mark.parametrize("key", ["merge.judge_part_chars", "merge.judge_max_parts"])
def test_part_settings_must_be_positive(tmp_path, key):
    (tmp_path / "swarm.toml").write_text(HEAD.format(port=0) + WORKERS.format(n=1))
    with pytest.raises(ConfigError, match=rf"\[merge\] {key.split('.')[1]} must be at least 1, not 0"):
        load(tmp_path / "swarm.toml", {key: 0})
