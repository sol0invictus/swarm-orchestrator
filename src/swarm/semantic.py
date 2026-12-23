"""Recall by meaning, with no network and no heavy dependency: `semantic` expands the query and every
document with word stems, a small table of related words and character trigrams, and ranks with bm25
(so "flaky test" finds "fails under load, passes alone"). `embeddings` ranks by cosine similarity of
vectors that a configured command computes; the vectors are cached in the memory database."""

import hashlib
import json
import math
import re
import shlex
import subprocess
from collections import Counter

from . import board, mods
from .db import DB

WORDS = re.compile(r"\w{3,}")


class EmbedError(RuntimeError):
    pass


STOP = frozenset(
    WORDS.findall(
        "the and for are but not you all any can had her was one our out has have this that with from "
        "they will would there their what about which when them then than into been were your does"
    )
)
SUFFIXES = ("ies", "ing", "ed", "es", "s", "ly", "er")
# Words about the same thing. A word that is in a group brings the group's name along.
GROUPS = [
    "flaky flake intermittent sporadic nondeterministic unstable race timing load alone random wallclock",
    "test pass fail check assert suite spec",
    "bug error crash exception broken defect fault",
    "slow latency performance speed fast timeout hang",
    "conflict collision clash overlap merge",
    "reject refuse decline deny block bounce",
    "cost budget spend price dollar money expensive",
    "config setting option parameter flag",
    "delete remove drop purge erase",
    "start launch begin boot spawn",
    "stop halt kill terminate quit",
    "doc document readme guide manual write",
    "permission access forbidden sandbox guard",
    "database table schema store",
    "agent worker builder bot",
    "review approve reviewer feedback",
    "memory lesson remember recall note",
    "network url http socket connection offline outage",
    "secret password token credential key",
    "large big huge small limit cap",
]
TRIGRAM_WEIGHT = 0.25
K1, B = 1.5, 0.75


def stem(word: str) -> str:
    for suffix in SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return word


CONCEPTS = {stem(w): f"~{i}" for i, group in enumerate(GROUPS) for w in group.split()}


def tokens(text: str) -> tuple[list[str], list[str]]:
    """(stems and concepts, character trigrams) of a text."""
    stems = [stem(w) for w in (w.lower() for w in WORDS.findall(text)) if w not in STOP]
    concepts = [CONCEPTS[s] for s in stems if s in CONCEPTS]
    trigrams = [f"{s[i : i + 3]}" for s in stems for i in range(len(s) - 2)]
    return stems + concepts, trigrams


def scores(query: list[str], docs: list[list[str]]) -> list[float]:
    """bm25 of each document (a list of tokens) for the query's tokens."""
    n, avg = len(docs), (sum(map(len, docs)) / len(docs) or 1)
    seen = Counter(t for d in docs for t in set(d))
    out = []
    for d in docs:
        tf = Counter(d)
        out.append(
            sum(
                math.log(1 + (n - seen[t] + 0.5) / (seen[t] + 0.5))
                * tf[t] * (K1 + 1) / (tf[t] + K1 * (1 - B + B * len(d) / avg))
                for t in set(query)
                if tf[t]
            )
        )  # fmt: skip
    return out


@mods.recall(
    "semantic",
    how="bm25 over word stems, related words and trigrams: finds what is meant, not only what is said",
)
def semantic(query: str, docs: list[dict]) -> list[dict]:
    if not docs or not WORDS.search(query):
        return []
    words, grams = zip(*(tokens(d["text"]) for d in docs), strict=True)
    qwords, qgrams = tokens(query)
    total = [
        a + TRIGRAM_WEIGHT * b for a, b in zip(scores(qwords, words), scores(qgrams, grams), strict=True)
    ]
    best = sorted(range(len(docs)), key=lambda i: (-total[i], -(docs[i]["ts"] or 0)))
    return [{**docs[i], "hits": 1} for i in best if total[i] > 0]


# ---- embeddings ---------------------------------------------------------------------------------


def key(command: str, text: str) -> str:
    """Where a text's vector is cached."""
    return hashlib.sha256(f"{command}\n{' '.join(text.split())}".encode()).hexdigest()


def prune(db: DB, command: str, texts: list[str]) -> None:
    """Drop the cached vectors of every text but these: those of sources since gone, or of another command."""
    keep = {key(command, t) for t in texts}
    gone = [(r["key"],) for r in db.q("SELECT key FROM embeddings") if r["key"] not in keep]
    db.many("DELETE FROM embeddings WHERE key=?", gone)


def embed(db: DB, command: str, texts: list[str]) -> list[list[float]]:
    """The vector of each text: from the cache, or from the command (one text per line in, one JSON vector
    per line out) for those not seen before."""
    keys = [key(command, t) for t in texts]
    cached = {
        k: json.loads(v) for k in set(keys) if (v := db.val("SELECT vec FROM embeddings WHERE key=?", k))
    }
    todo = list(dict.fromkeys(k for k in keys if k not in cached))
    if todo:
        by_key = dict(zip(keys, texts, strict=True))
        lines = "\n".join(" ".join(by_key[k].split()) for k in todo) + "\n"
        try:
            done = subprocess.run(
                shlex.split(command), check=False, input=lines, capture_output=True, text=True, timeout=120
            )
            vectors = [json.loads(x) for x in done.stdout.splitlines() if x.strip()]
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            raise EmbedError(f"the embed command failed: {e}") from None
        if done.returncode or len(vectors) != len(todo):
            raise EmbedError(f"the embed command gave {len(vectors)} vectors for {len(todo)} lines")
        db.many(
            "INSERT OR REPLACE INTO embeddings(key, vec) VALUES(?,?)",
            [(k, json.dumps(v)) for k, v in zip(todo, vectors, strict=True)],
        )
        cached |= dict(zip(todo, vectors, strict=True))
    return [cached[k] for k in keys]


def cosine(a: list[float], b: list[float]) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm if norm else 0.0


@mods.recall("embeddings", how="cosine similarity of the vectors `session.embed_command` computes, cached")
def embeddings(query: str, docs: list[dict], db: DB = None, command: str = "") -> list[dict]:
    if not docs or not WORDS.search(query):
        return []
    try:
        query_vec, *vectors = embed(db, command, [query, *(d["text"] for d in docs)])
        if any(len(v) != len(query_vec) for v in vectors):
            raise EmbedError("vectors of different sizes")
    except EmbedError as e:  # a down service must not stop recall: answer by meaning with the built-in words
        if not db.meta("recall:embed_failed"):
            db.set_meta("recall:embed_failed", str(e))
            board.post(
                db,
                "swarm",
                "general",
                f"@human recall = embeddings is not in use, `semantic` answers instead: {e}",
            )
        return semantic(query, docs)
    sims = [cosine(query_vec, v) for v in vectors]
    best = sorted(range(len(docs)), key=lambda i: (-sims[i], -(docs[i]["ts"] or 0)))
    return [{**docs[i], "hits": 1} for i in best if sims[i] > 0]
