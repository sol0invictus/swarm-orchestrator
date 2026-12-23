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

    def ask(harness, model, prompt):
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


def test_parts_beyond_the_cap_are_left_unread_and_reported(make, monkeypatch):
    cfg, db, ctl = make(HEAD + JUDGE + "judge_max_parts = 2\n" + WORKERS.format(n=1))
    asked = scripted(monkeypatch)
    submit_three(cfg, ctl)
    assert len(asked) == 3 and "1 further parts were not read" in asked[2]
    note = db.one("SELECT body FROM messages WHERE channel='merges' AND author='merge-bot'")
    assert "2 of 3 parts" in note["body"]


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
    with pytest.raises(ConfigError, match="judge_part_chars and judge_max_parts"):
        load(tmp_path / "swarm.toml", {key: 0})
