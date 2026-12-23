"""What the swarm remembers: lessons agents store on purpose, and recall over everything the run
has recorded (facts, task results, merged work, review comments, board posts, handoffs). Ranking
is a named choice (`mods.recall`, `[session] recall`), so a mod can rank by embeddings instead."""

import sqlite3
import time
from functools import partial

from . import board, mods, org
from .db import DB, norm
from .semantic import WORDS, embeddings, prune

MAX_QUERY_WORDS = 30
CORPUS = 2000  # recall searches the newest this many of each kind: messages, tasks, merges, reviews, lessons


class RecallError(ValueError):
    pass


def remember(
    db: DB, who: str, text: str, about: str = "", cap: int = 0, origin: str = "agent"
) -> tuple[int, bool]:
    """Store a durable lesson. A lesson already stored (same words) is not stored twice, and with a `cap`
    no more than that many are kept. Returns (its id, whether it is new)."""
    text = text.strip()
    if not text:
        raise RecallError("say what the lesson is")
    with db.tx():
        if (have := db.val("SELECT id FROM lessons WHERE key=?", norm(text))) is not None:
            return have, False
        if cap and db.val("SELECT COUNT(*) FROM lessons") >= cap:
            raise RecallError(f"there are already {cap} lessons; `swarm recall` finds one that this extends")
        new = db.x(
            "INSERT INTO lessons(key, text, about, by, ts, origin) VALUES(?,?,?,?,?,?)",
            norm(text), text, about.strip(), who, time.time(), origin,
        )  # fmt: skip
    return new[0], True


def documents(db: DB) -> tuple[list[dict], list[dict]]:
    """(lessons, everything else), each as {what, ref, by, ts, text}, and a message also with its channel.
    Of each kind only the newest CORPUS are searched, so a recall costs the same in a long run."""
    newest = f"ORDER BY id DESC LIMIT {CORPUS}"
    lessons = [
        {"what": "lesson", "ref": f"lesson {r['id']}", "by": r["by"], "ts": r["ts"], "text": lesson_text(r)}
        for r in db.q(f"SELECT * FROM lessons {newest}")
    ]
    found = [
        {"what": "fact", "ref": f["key"], "by": f["by"], "ts": f["ts"], "text": f"{f['key']}: {f['body']}"}
        for f in db.q("SELECT * FROM facts")
    ]
    found += [
        {"what": "task", "ref": f"#{t['id']}", "by": t["owner"], "ts": t["done"] or t["created"],
         "text": " | ".join(x for x in (t["title"], t["body"], t["result"]) if x)}
        for t in db.q(f"SELECT * FROM tasks {newest}")
    ]  # fmt: skip
    found += [
        {"what": "merged", "ref": f"submission {s['id']}", "by": s["agent"], "ts": s["finished"],
         "text": f"{s['title']} ({' '.join(s['files'].split())})"}
        for s in db.q(f"SELECT * FROM submissions WHERE status='merged' {newest}")
    ]  # fmt: skip
    found += [
        {"what": "review", "ref": f"submission {r['sub']}", "by": r["reviewer"], "ts": r["ts"],
         "text": f"{r['verdict']}: {r['comment']}"}
        for r in db.q(f"SELECT r.* FROM reviews r JOIN submissions s ON s.id=r.sub WHERE s.plant=0 ORDER BY r.id DESC LIMIT {CORPUS}")
    ]  # fmt: skip
    found += [
        {"what": f"#{m['channel']}", "ref": f"msg {m['id']}", "by": m["author"], "ts": m["ts"], "text": m["body"],
         "channel": m["channel"]}
        for m in db.q(f"SELECT * FROM messages WHERE author NOT IN ('merge-bot', 'swarm') AND channel!='facts' {newest}")
    ]  # fmt: skip
    return lessons, found


def lesson_text(r: dict) -> str:
    """A lesson as recall reads it."""
    return f"{r['text']} ({r['about']})" if r["about"] else r["text"]


def words(text: str) -> list[str]:
    return list(dict.fromkeys(w.lower() for w in WORDS.findall(text)))[:MAX_QUERY_WORDS]


@mods.recall("keyword", how="by how many of the query's words a document contains, newest first")
def keyword(query: str, docs: list[dict]) -> list[dict]:
    wanted = words(query)
    for d in docs:
        d["hits"] = sum(1 for w in wanted if w in d["text"].lower())
    return sorted((d for d in docs if d["hits"]), key=lambda d: (-d["hits"], -(d["ts"] or 0)))


@mods.recall("bm25", how="SQLite FTS5 bm25; the keyword match where FTS5 is missing")
def bm25(query: str, docs: list[dict]) -> list[dict]:
    wanted = words(query)
    if not wanted or not docs:
        return []
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE d USING fts5(text)")
        conn.executemany(
            "INSERT INTO d(rowid, text) VALUES(?,?)", [(i, d["text"]) for i, d in enumerate(docs)]
        )
        match = " OR ".join(f'"{w}"' for w in wanted)
        ranked = conn.execute(
            "SELECT rowid FROM d WHERE d MATCH ? ORDER BY bm25(d), rowid", (match,)
        ).fetchall()
    except sqlite3.OperationalError:  # no FTS5 in this SQLite
        return keyword(query, docs)
    finally:
        conn.close()
    return [{**docs[i], "hits": 1} for (i,) in ranked]


def ranker(name: str, db: DB, embed: str = ""):
    """The ranking called `name`; `embeddings` also needs the database and the embed command."""
    rank = mods.recall.get(name)
    return partial(rank, db=db, command=embed) if rank is embeddings else rank


def recall(
    db: DB, query: str, readable, rank: str = "semantic", limit: int = 12, skip: str = "", embed: str = ""
) -> list[dict]:
    """The best matches, lessons first. `skip` is a ref to leave out, such as the task being asked about."""
    if not words(query):
        raise RecallError("search for words of 3 or more letters")
    lessons, found = documents(db)
    if rank == "embeddings":  # the cache keeps vectors only for what recall can still return
        prune(db, embed, [d["text"] for d in (*lessons, *found)])
    found = [d for d in found if "channel" not in d or readable(d["channel"])]
    ranking = ranker(rank, db, embed)
    best = [d for d in [*ranking(query, lessons), *ranking(query, found)] if d["ref"] != skip][:limit]
    for key, n in (("recalls", 1), ("hits", len(best))):
        db.set_meta(f"memory:{key}", str(int(db.meta(f"memory:{key}", "0")) + n))
    ids = [int(d["ref"].split()[1]) for d in best if d["what"] == "lesson"]
    db.many("UPDATE lessons SET used=used+1 WHERE id=?", [(i,) for i in ids])
    return best


@mods.metrics
def metrics(db: DB) -> dict:
    return {
        "recalls": int(db.meta("memory:recalls", "0")),
        "recall_hits": int(db.meta("memory:hits", "0")),
        "lessons": db.val("SELECT COUNT(*) FROM lessons"),
        "lessons_reused": db.val("SELECT COUNT(*) FROM lessons WHERE used>0"),
    }


@mods.each_turn
def task_memory(ctl, spec, row) -> str:
    """What the swarm already knows about a task, shown once when the agent holds it."""
    allowed = org.channels(org.tree(ctl.db), spec.name, ctl.cfg.org.comms)

    def readable(channel: str) -> bool:
        return board.can_access(spec.name, channel) and (
            allowed is None or channel.startswith("dm:") or channel in allowed | {"merges", "reviews"}
        )

    out = []
    for t in ctl.db.q("SELECT id, title, body FROM tasks WHERE status='claimed' AND owner=?", spec.name):
        key = f"memory:shown:{spec.name}:{t['id']}"
        if ctl.db.meta(key):
            continue
        ctl.db.set_meta(key, "1")
        hits = recall(
            ctl.db,
            f"{t['title']} {t['body']}",
            readable,
            ctl.cfg.session.recall,
            ctl.cfg.session.recall_hits,
            skip=f"#{t['id']}",
            embed=ctl.cfg.session.embed_command,
        )
        if hits:
            from . import lessons

            lessons.show(
                ctl.cfg,
                ctl.db,
                t["id"],
                [{"id": int(h["ref"].split()[1]), "text": h["text"]} for h in hits if h["what"] == "lesson"],
            )
            lines = "\n".join(f"  [{h['what']}, {h['ref']}] {h['text'][:300]}" for h in hits)
            out.append(ctl.text("memory", task=f"#{t['id']} {t['title']}", hits=lines))
    return "\n".join(x for x in out if x)
