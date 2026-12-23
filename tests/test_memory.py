import pytest
from conftest import HEAD, WORKERS

from swarm import board, memory
from swarm.config import ConfigError, load
from swarm.metrics import export


def test_memory_lessons_ranked_recall_and_notes(make, tmp_path, monkeypatch):
    cfg, db, ctl = make(
        HEAD + "[limits]\nmax_lessons = 2\n[session]\nnotes_chars = 20\n" + WORKERS.format(n=2)
    )
    everyone = lambda channel: True
    # Lessons are deduplicated and capped.
    first, new = memory.remember(
        db, "w1", "Run the tokenizer tests with --slow", "tokenizer", cfg.limits.max_lessons
    )
    assert new and memory.remember(db, "w2", "run the  tokenizer tests with --slow", "") == (first, False)
    memory.remember(db, "w1", "Never edit generated parsers by hand", "", cfg.limits.max_lessons)
    with pytest.raises(ValueError, match="already 2 lessons"):
        memory.remember(db, "w1", "a third lesson", "", cfg.limits.max_lessons)
    # bm25 puts the document that is about the words ahead of one that merely contains them; lessons come first.
    board.post(db, "w1", "general", "tokenizer tokenizer tokenizer tabs")
    board.post(
        db, "w2", "general", "a long note that mentions the tokenizer once among many other unrelated words"
    )
    found = memory.recall(db, "tokenizer", everyone)
    assert [f["what"] for f in found] == ["lesson", "#general", "#general"]
    assert "tokenizer tokenizer" in found[1]["text"] and found[0]["ref"] == f"lesson {first}"
    metrics = memory.metrics(db)
    assert metrics == {"recalls": 1, "recall_hits": 3, "lessons": 2, "lessons_reused": 1}

    # Without FTS5 the plain keyword match answers.
    class NoFts:
        def execute(self, *a):
            raise memory.sqlite3.OperationalError("no such module: fts5")

        def close(self):
            pass

    monkeypatch.setattr(memory.sqlite3, "connect", lambda _: NoFts())
    assert len(memory.recall(db, "tokenizer", everyone)) == 3
    monkeypatch.undo()
    with pytest.raises(ValueError, match="3 or more letters"):
        memory.recall(db, "a b", everyone)
    with pytest.raises(ConfigError, match=r"\[session\] recall must be one of .*bm25, not 'magic'"):
        load(tmp_path / "swarm.toml", {"session.recall": "magic"})

    # A task's agent is told what the swarm knows, once.
    tid = db.x(
        "INSERT INTO tasks(title, body, status, owner, created) VALUES('Fix tokenizer tabs', '', 'claimed', 'w1', 1)"
    )[0]
    spec, row = ctl.specs["w1"], db.agent("w1")
    prompt = ctl._next_prompt(spec, row)[0]
    assert "already knows this about #1 Fix tokenizer tabs" in prompt and "tokenizer tokenizer" in prompt
    assert f"[task, #{tid}]" not in prompt  # not the task itself
    assert "already knows this about" not in ctl._next_prompt(spec, db.agent("w1"))[0]
    assert "already knows this about" not in ctl._next_prompt(ctl.specs["w2"], db.agent("w2"))[0]
    # A fresh or successor agent is given the end of its notes, and told how much was left out.
    (ctl.notes_dir / "w1.md").write_text("old news, long ago. " + "recent: merge, then rebase.")
    board.post(db, "w1", "general", "@w2 which parser?", kind="question")
    resumed = ctl._kickoff(spec, True)
    assert f"task #{tid} Fix tokenizer tabs" in resumed and "which parser?" in resumed  # open tasks and asks
    assert "the first 27 characters left out" in resumed and "then rebase." in resumed
    assert "old news" not in resumed
    # Lessons are exported with the run.
    assert (export(db, tmp_path / "out") / "lessons.jsonl").read_text().count("\n") == 2
