import sys

import pytest
from conftest import HEAD, WORKERS

from swarm import board, memory, mods, semantic
from swarm.config import ConfigError, load

# What was written down, and what someone later asks, in other words.
DOCS = [
    "Fails under load, passes alone: the auction test depends on wall-clock timing",
    "Never edit generated parsers by hand; regenerate them with the build script",
    "The merge gate rejects a submission when the integration branch moved and files overlap",
    "Agents spend the whole budget when a turn has no cap; set a limit per turn",
    "Reviewers approve only what they have actually checked in the diff",
    "The schema of the run database is versioned; an older program refuses a newer file",
    "Secrets must never appear in the board; the guard blocks tokens in posts",
    "Slow startup: importing the harness modules at the top of cli.py takes two seconds",
    "Delete stale worktrees after a run, otherwise the disk fills up",
    "A readme that lists known gaps should lose the entry when the gap is closed",
    "Network outages made the run stop early; wait and retry before giving up",
    "The sandbox only reads a command's words, so a script can still write elsewhere",
]
CASES = [
    ("flaky test", 0),
    ("intermittent failures", 0),
    ("bug in generated code", 1),
    ("merge conflict", 2),
    ("overlapping changes bounced", 2),
    ("expensive spending", 3),
    ("how is cost limited", 3),
    ("who approves work", 4),
    ("sqlite table versions", 5),
    ("password leak", 6),
    ("performance of the launch", 7),
    ("remove old folders", 8),
    ("documentation to update", 9),
    ("offline connection", 10),
    ("permission to write files", 11),
]


def recall_at_5(rank) -> float:
    docs = [{"text": t, "ts": i, "ref": str(i)} for i, t in enumerate(DOCS)]
    hits = sum(any(d["ref"] == str(want) for d in rank(q, [dict(x) for x in docs])[:5]) for q, want in CASES)
    return hits / len(CASES)


def test_semantic_beats_bm25_on_the_labelled_set():
    scores = {name: recall_at_5(mods.recall.get(name)) for name in ("keyword", "bm25", "semantic")}
    print("recall@5", scores)
    assert scores["semantic"] > scores["bm25"] and scores["semantic"] >= 0.8


def test_flaky_test_finds_the_note_in_other_words():
    docs = [{"text": t, "ts": i, "ref": str(i)} for i, t in enumerate(DOCS)]
    assert semantic.semantic("flaky test", docs)[0]["ref"] == "0"
    assert memory.bm25("flaky", docs) == []
    assert semantic.semantic("zzzz", docs) == [] and semantic.semantic("a b", docs) == []


def test_semantic_is_the_default_and_embeddings_needs_a_command(make, tmp_path):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    assert cfg.session.recall == "semantic"
    with pytest.raises(ConfigError, match="needs embed_command"):
        load(tmp_path / "swarm.toml", {"session.recall": "embeddings"})
    cfg = load(tmp_path / "swarm.toml", {"session.recall": "embeddings", "session.embed_command": "cat"})
    assert cfg.session.embed_command == "cat"


# An embed command with a two-word vocabulary: it counts "cat" and "dog" in each line, and logs its calls.
SCRIPT = """
import json, sys
with open(sys.argv[1], "a") as log:
    for line in sys.stdin:
        log.write(line)
        print(json.dumps([line.count("cat"), line.count("dog"), 0.1]))
"""


def test_embeddings_rank_by_vectors_and_cache_them(db, tmp_path):
    script, log = tmp_path / "embed.py", tmp_path / "calls.txt"
    script.write_text(SCRIPT)
    command = f"{sys.executable} {script} {log}"
    docs = [{"text": "a cat sat", "ts": 1, "ref": "a"}, {"text": "a dog ran", "ts": 2, "ref": "b"}]
    found = semantic.embeddings("dog", docs, db=db, command=command)
    assert [d["ref"] for d in found] == ["b", "a"]
    assert len(log.read_text().splitlines()) == 3
    semantic.embeddings("dog", docs, db=db, command=command)  # every vector is cached now
    assert len(log.read_text().splitlines()) == 3
    semantic.embeddings("cat", docs, db=db, command=command)  # only the new query is computed
    assert log.read_text().splitlines()[3:] == ["cat"]
    assert memory.ranker("embeddings", db, command)("cat", docs)[0]["ref"] == "a"


def test_a_failing_embed_command_falls_back_to_semantic_and_says_so_once(make):
    _cfg, db, _ = make(HEAD + WORKERS.format(n=1))
    docs = [{"text": "Fails under load, passes alone", "ts": 1, "ref": "a"}]
    assert semantic.embeddings("flaky test", docs, db=db, command="false")[0]["ref"] == "a"
    assert semantic.embeddings("flaky test", docs, db=db, command="/no/such/command")[0]["ref"] == "a"
    posts = [m["body"] for m in db.q("SELECT body FROM messages WHERE channel='general'")]
    assert len(posts) == 1 and "@human" in posts[0] and "embeddings is not in use" in posts[0]
    assert db.val("SELECT COUNT(*) FROM embeddings") == 0


def test_another_embed_command_does_not_reuse_the_vectors_of_the_first(db, tmp_path):
    two, three = tmp_path / "two.py", tmp_path / "three.py"
    for path, vec in ((two, "[1, 0]"), (three, "[1, 0, 0]")):
        path.write_text(f"import sys\nfor line in sys.stdin:\n    print({vec!r})\n")
    docs = [{"text": "a cat sat", "ts": 1, "ref": "a"}]
    semantic.embeddings("cat", docs, db=db, command=f"{sys.executable} {two}")
    assert db.val("SELECT COUNT(*) FROM embeddings") == 2
    assert semantic.embeddings("cat", docs, db=db, command=f"{sys.executable} {three}")[0]["ref"] == "a"
    assert db.val("SELECT COUNT(*) FROM embeddings") == 4  # computed again, not reused


def test_vectors_of_unequal_size_are_an_embed_failure(make, tmp_path):
    _cfg, db, _ = make(HEAD + WORKERS.format(n=1))
    script = tmp_path / "uneven.py"
    script.write_text("import sys\nfor i, line in enumerate(sys.stdin):\n    print([1] * (i + 1))\n")
    docs = [{"text": "Fails under load, passes alone", "ts": 1, "ref": "a"}]
    found = semantic.embeddings("flaky test", docs, db=db, command=f"{sys.executable} {script}")
    assert found[0]["ref"] == "a" and db.meta("recall:embed_failed") == "vectors of different sizes"


def test_recall_uses_the_configured_ranking(make):
    _cfg, db, _ = make(HEAD + WORKERS.format(n=1))
    memory.remember(db, "w", "Fails under load, passes alone", "auction")
    assert memory.recall(db, "flaky test", lambda c: True)[0]["what"] == "lesson"
    assert memory.recall(db, "flaky test", lambda c: True, "bm25") == []


def test_recall_searches_the_newest_posts_and_the_cache_drops_vectors_of_what_is_gone(
    db, tmp_path, monkeypatch
):
    monkeypatch.setattr(memory, "CORPUS", 3)
    board.post(db, "human", "general", "the cat sat on the mat")  # the oldest: past what recall searches
    for n in range(3):
        board.post(db, "human", "general", f"a dog ran, number {n}")
    assert memory.recall(db, "cat", lambda c: True, "keyword") == []
    script, log = tmp_path / "embed.py", tmp_path / "calls.txt"
    script.write_text(SCRIPT)
    command = f"{sys.executable} {script} {log}"
    memory.recall(db, "dog", lambda c: True, "embeddings", embed=command)
    assert db.val("SELECT COUNT(*) FROM embeddings") == 4  # three posts and the query
    db.x("DELETE FROM messages WHERE body LIKE '%number 0' OR body LIKE '%cat%'")
    memory.recall(db, "dog", lambda c: True, "embeddings", embed=command)
    assert db.val("SELECT COUNT(*) FROM embeddings") == 3  # the deleted post's vector is gone
