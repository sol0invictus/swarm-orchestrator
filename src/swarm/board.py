"""Message board rules: channels, threads, DMs, mentions, and who is told about a new message."""

import re
import time

from . import etiquette, mods
from .change import atomic, later
from .db import DB

MENTION = re.compile(r"@([a-z][a-z0-9-]*)")
ROLE = re.compile(r"@(owner|task):#?([\w./-]*\w)")  # @owner:<path> and @task:<id> name whoever holds them
TASK = re.compile(r"(?<![\w&#])#(\d+)\b")
PATH = re.compile(r"[\w./-]*\w")
CHANNEL = re.compile(r"^[a-z][a-z0-9-]*$")
SYSTEM = {"human", "merge-bot", "swarm"}
FYI = 3  # the inbox rank of a post that is only related to an agent's work: it never wakes the agent


class BoardError(ValueError):
    pass


ABLE = "hold='' AND state!='exhausted'"  # SQL: an agent that can act now (not held, retired or out of budget)
PRESENT = (
    "hold!='retired' AND state!='exhausted'"  # SQL: an agent that has not left for good (it may be held)
)


def able(db: DB) -> set[str]:
    """The agents that can act now: who a vote, a proposal or an auction counts at the time it is judged."""
    return {r["name"] for r in db.q(f"SELECT name FROM agents WHERE {ABLE}")}


# Kinds of message. An ask stays open until it is answered; the others say what news they carry. A mod adds
# its own with mods.kind("<name>")(None), or mods.kind("<name>", ask=True)(None) for an ask.
for _note in ("finding", "working", "handoff"):
    mods.kind(_note)(None)
mods.kind("question", ask=True)(None)
mods.kind("blocker", ask=True, escalate=True)(None)
mods.kind("proposal", ask=True)(None)


def ask_kinds(db: DB) -> list[str]:
    """The kinds that wait for an answer."""
    return [k for k in mods.kind.names(db.mods or ()) if mods.kind.about(k).get("ask")]


def flagged(db: DB, rows: list[dict]) -> list[dict]:
    """Messages as the API returns them, each saying whether its kind waits for an answer (`ask`)."""
    waits = ask_kinds(db)
    return [{**m, "ask": m["kind"] in waits} for m in rows]


def in_kinds(kinds: list[str]) -> str:
    return "kind IN (" + ", ".join("'" + k.replace("'", "''") + "'" for k in kinds) + ")"


def is_ask(db: DB) -> str:
    return in_kinds(ask_kinds(db))


def dm_channel(a: str, b: str) -> str:
    return "dm:" + ":".join(sorted([a, b]))


def members(channel: str) -> list[str] | None:
    """Participants of a DM channel, or None for a public channel."""
    return channel[3:].split(":") if channel.startswith("dm:") else None


def can_access(who: str, channel: str) -> bool:
    m = members(channel)
    return m is None or who in m or who == "human"


# A notify policy says whether an agent is told about a message: fn(agent, author, channel, direct),
# where `agent` has name, lane and notify, and `direct` is true if the message addresses the agent.
@mods.notify("mentions")
def _mentions(agent: dict, author: str, channel: str, direct: bool) -> bool:
    return direct


@mods.notify("lane")
def _lane(agent: dict, author: str, channel: str, direct: bool) -> bool:
    return direct or agent["lane"] == channel


@mods.notify("none")
def _none(agent: dict, author: str, channel: str, direct: bool) -> bool:
    return direct and author in SYSTEM


def owner(db: DB, role: str, ref: str) -> str:
    """Who holds a task, or who last had a change to a file merged; '' if nobody."""
    if role == "task":
        return db.val("SELECT owner FROM tasks WHERE id=?", int(ref)) or "" if ref.isdigit() else ""
    rows = db.q("SELECT agent, files FROM submissions WHERE status='merged' ORDER BY id DESC")
    return next((r["agent"] for r in rows if ref in r["files"].split()), "")


def related(db: DB, body: str) -> set[str]:
    """Agents whose work a post is about: it names a task they hold (#12), or a file that a
    submission of theirs changed."""
    out = {owner(db, "task", t) for t in TASK.findall(body)}
    words = {w for w in PATH.findall(body) if "/" in w or "." in w}
    if words:
        rows = db.q(
            "SELECT DISTINCT agent, files FROM submissions WHERE status NOT IN ('rejected', 'withdrawn') AND plant=0"
        )
        out |= {r["agent"] for r in rows if words & set(r["files"].split())}
    return out - {""}


def recipients(db: DB, author: str, channel: str, body: str, thread: int | None) -> tuple[set[str], set[str]]:
    """(agents who get this message pushed into their next prompt, agents it is only related to).

    A message addresses the other party of a DM, the agents it @mentions and everyone who wrote in
    its thread. An agent can also be addressed by what it is to the author (@manager, @reports, and
    @team under a manager) or by what it holds (@owner:<path>, @task:<id>). Each agent's notify
    policy then decides: `mentions` tells it what addresses it, `lane` also every post in its lane's
    channel, and `none` only what the operator and the merge queue address to it. Only those two may
    use @all, so one agent cannot wake the whole swarm. A public post that names a task or a file is
    also shown to whoever works on it, the next time they run.
    """
    agents = {
        r["name"]: r for r in db.q("SELECT name, lane, notify, boss, also FROM agents WHERE hold!='retired'")
    }
    dm = members(channel)
    if dm is not None:
        direct = set(dm)
    else:
        names, me = set(MENTION.findall(body)), agents.get(author, {})
        direct = names & agents.keys()
        if "all" in names and author in SYSTEM:
            direct |= agents.keys()
        if "manager" in names:
            direct.add(me.get("boss", ""))
        if "reports" in names:
            direct |= {n for n, a in agents.items() if a["boss"] == author}
        if "team" in names and me.get("boss"):
            direct |= {n for n, a in agents.items() if a["boss"] == me["boss"]}
        if "team" in names:  # dotted lines: my dotted-line managers and those I manage that way
            direct |= set(me.get("also", "").split(",")) | {
                n for n, a in agents.items() if author in a["also"].split(",")
            }
            direct.discard("")
        direct |= {owner(db, role, ref) for role, ref in ROLE.findall(body)}
        if thread:
            direct |= {
                r["author"]
                for r in db.q("SELECT DISTINCT author FROM messages WHERE id=? OR thread=?", thread, thread)
            }

    to = {
        n for n, a in agents.items()
        if n != author and mods.notify.get(a["notify"])(a, author, channel, n in direct)
    }  # fmt: skip
    if dm is not None or author in SYSTEM:
        return to, set()
    about = {n for n in related(db, body) & agents.keys() if agents[n]["notify"] != "none"}
    return to, about - to - {author}


def post(
    db: DB, author: str, channel: str, body: str, thread: int | None = None, max_chars: int = 0,
    reach: set[str] | None = None, kind: str = "", channels: set[str] | None = None,
) -> int:  # fmt: skip
    """Every post goes through here, and so do the rules on where it may go. `reach`, when given, is the
    set of agents the author may address (in a DM or by mention), and `channels` the public channels it
    may post in. A DM is between the author and one other. A `kind` says what the message is: an ask
    stays open until it is answered, the others are kinds of news. A reply answers the ask it replies to."""
    kinds, waits = set(mods.kind.names(db.mods or ())), ask_kinds(db)
    if kind and kind not in kinds:
        raise BoardError(f"a message is one of: {', '.join(sorted(kinds))}, or has no kind")
    body = body.strip()
    if not body:
        raise BoardError("empty message")
    if max_chars and len(body) > max_chars:
        raise BoardError(f"message is {len(body)} chars, the cap is {max_chars}. Shorten it.")
    m = members(channel)
    if m is None and not CHANNEL.match(channel):
        raise BoardError(f"bad channel name {channel!r}")
    if m is None and channels is not None and channel not in channels:
        raise BoardError(
            f"you can only post in: {', '.join('#' + c for c in sorted(channels)) or 'no channel; use DMs'}"
        )
    if m is not None and author != "swarm":  # the swarm posts in any DM: its notices, a settled proposal
        if author not in m:
            raise BoardError("you are not part of that DM")
        if len(set(m)) != 2 or channel != dm_channel(*m):
            raise BoardError("a DM is between you and one other: `swarm dm <name>`")
        other = next(a for a in m if a != author)
        if other == "merge-bot" and author not in SYSTEM:
            raise BoardError("the merge queue reads no replies: there is nothing to answer")
        if other not in SYSTEM and not db.one("SELECT 1 FROM agents WHERE name=? AND hold!='retired'", other):
            raise BoardError(f"no such recipient {other!r}")
        if reach is not None and other not in SYSTEM and other not in reach:
            raise BoardError(f"in this run you can only message: {', '.join(sorted(reach)) or 'nobody'}")
    with atomic(db):
        answers = thread
        if thread is not None:
            root = db.one("SELECT id, thread, channel FROM messages WHERE id=?", thread)
            if not root or root["channel"] != channel:
                raise BoardError(f"message {thread} is not in {channel}")
            thread = root["thread"] or root["id"]  # replying to a reply joins its thread
        to, fyi = recipients(db, author, channel, body, thread)
        if reach is not None:
            to, fyi = to & reach, fyi & reach
        asked = to | (
            {"human"} if author != "human" and "human" in [*(m or []), *MENTION.findall(body)] else set()
        )
        empty = not kind and author not in SYSTEM and etiquette.courtesy(body)
        if thread and empty and all(a["id"] != answers for a in asks(db)):
            to, fyi = set(), fyi | to  # read with the next turn there is a reason for; not a reason itself
        if kind in waits and not asked:
            raise BoardError(f"a {kind} needs someone to answer it: @mention them, or send it as a DM")
        now = time.time()
        msg = db.x(
            "INSERT INTO messages(ts, channel, thread, author, body, kind, sent_to) VALUES(?,?,?,?,?,?,?)",
            now, channel, thread, author, body, kind, "".join(f",{a}" for a in sorted(asked)) + "," if asked else "",
        )[0]  # fmt: skip
        boss = {r["name"]: r["boss"] for r in db.q("SELECT name, boss FROM agents")} if to else {}
        db.many(
            "INSERT OR IGNORE INTO inbox(agent, msg, rank) VALUES(?,?,?)",
            [(a, msg, 0 if author in SYSTEM or author == boss[a] else 1 if kind in waits else 2) for a in to]
            + [(a, msg, FYI) for a in fyi],
        )
        if answers:  # a reply from anyone but the asker answers an ask, except a proposal (see respond)
            db.x(
                f"UPDATE messages SET answered=?, answered_by=? WHERE id=? AND {in_kinds([k for k in waits if k != 'proposal'])} "
                "AND answered IS NULL AND author!=?",
                now, author, answers, author,
            )  # fmt: skip
        later(db, "message", message=db.one("SELECT * FROM messages WHERE id=?", msg))
    return msg


def resolve(db: DB, who: str, msg: int) -> None:
    """The asker, or the operator, withdraws an ask that needs no reply now."""
    m = db.one("SELECT author, kind, answered FROM messages WHERE id=?", msg)
    if not m or m["kind"] not in ask_kinds(db):
        raise BoardError(f"message {msg} is not an ask: one of {', '.join(ask_kinds(db))}")
    if who not in (m["author"], "human"):
        raise BoardError("only whoever asked can withdraw it; to answer it use `swarm reply`")
    db.x(
        "UPDATE messages SET answered=?, answered_by=? WHERE id=? AND answered IS NULL", time.time(), who, msg
    )


def _settle(db: DB, m: dict, who: str, text: str) -> bool:
    """Close an open ask once, saying why in its thread. False if something else closed it first."""
    if not db.x(
        "UPDATE messages SET answered=?, answered_by=? WHERE id=? AND answered IS NULL",
        time.time(),
        who,
        m["id"],
    )[1]:
        return False
    post(db, "swarm", m["channel"], text, thread=m["id"])
    return True


def _accepted(db: DB, m: dict) -> list[str] | None:
    """Who accepted a proposal, once every addressee who can still act has: None while it waits."""
    agreed = {r["agent"] for r in db.q("SELECT agent FROM responses WHERE msg=? AND accept=1", m["id"])}
    now = able(db) | {"human"}
    voters = {a for a in m["sent_to"].split(",") if a in now}
    return sorted(agreed) if voters and voters <= agreed else None


def respond(db: DB, who: str, msg: int, accept: bool, why: str = "") -> str:
    """An answer to a proposal. It is settled when every addressee who can still act has accepted, or as
    soon as one of them declines; the proposer is told in its thread."""
    if not accept and not why.strip():
        raise BoardError("say why you decline")
    with atomic(db):
        m = db.one("SELECT * FROM messages WHERE id=?", msg)
        if not m or m["kind"] != "proposal":
            raise BoardError(f"message {msg} is not a proposal")
        asked = [a for a in m["sent_to"].split(",") if a]
        if who not in asked:
            raise BoardError("that proposal was not put to you")
        if m["answered"] is not None:
            raise BoardError(f"proposal {msg} is already settled")
        db.x(
            "INSERT OR REPLACE INTO responses(msg, agent, accept, why, ts) VALUES(?,?,?,?,?)",
            msg, who, int(accept), why.strip()[:1000], time.time(),
        )  # fmt: skip
        if not accept:
            _settle(db, m, who, f"Proposal {msg} was declined by {who}: {why.strip()}.")
            return "declined"
        if (agreed := _accepted(db, m)) is None:
            n = db.val("SELECT COUNT(*) FROM responses WHERE msg=? AND accept=1", msg)
            return f"recorded ({n} of {len(asked)} have accepted)"
        _settle(db, m, who, f"Proposal {msg} was accepted by {', '.join(agreed)}.")
        return "accepted"


def recheck(db: DB) -> None:
    """Someone can no longer act (it left, or ran out of budget): give back the tasks of agents out of
    budget, settle the proposals that everyone still able has now accepted, and withdraw the asks that
    nobody left can answer, telling the asker."""
    with atomic(db):
        for t in db.q(
            "SELECT id FROM tasks WHERE status='claimed' AND owner IN "
            "(SELECT name FROM agents WHERE state='exhausted' AND hold!='retired')"
        ):
            transition(db, t["id"], "release", "swarm")
        here = {r["name"] for r in db.q(f"SELECT name FROM agents WHERE {PRESENT}")} | {"human"}
        for m in asks(db):
            if not {a for a in m["sent_to"].split(",") if a} & here:
                _settle(
                    db, m, "swarm", f"Withdrawn: nobody this {m['kind']} was put to can answer it any more."
                )
            elif m["kind"] == "proposal" and (agreed := _accepted(db, m)) is not None:
                _settle(db, m, "swarm", f"Proposal {m['id']} was accepted by {', '.join(agreed)}.")


def asks(db: DB, of: str | None = None, by: str | None = None) -> list[dict]:
    """Open questions, blockers and proposals, oldest first: those waiting on `of`, or those `by` asked."""
    where, args = "", []
    if of is not None:
        where = (
            " AND sent_to LIKE ? AND NOT EXISTS "
            "(SELECT 1 FROM responses r WHERE r.msg=messages.id AND r.agent=?)"
        )
        args = [f"%,{of},%", of]
    if by is not None:
        where, args = where + " AND author=?", [*args, by]
    return db.q(f"SELECT * FROM messages WHERE {is_ask(db)} AND answered IS NULL{where} ORDER BY id", *args)


def escalating(db: DB) -> list[str]:
    return [k for k in ask_kinds(db) if mods.kind.about(k).get("escalate")]


def escalate(db: DB, minutes: float) -> None:
    """A blocker (or an ask kind that says `escalate=True`) with no reply after `minutes` goes to the nearest manager of the asker who has not
    been asked yet. Once per blocker."""
    if not minutes:
        return
    now = time.time()
    for m in db.q(
        f"SELECT * FROM messages WHERE {in_kinds(escalating(db))} AND answered IS NULL AND escalated IS NULL "
        "AND ts<?",
        now - minutes * 60,
    ):
        if not db.x("UPDATE messages SET escalated=? WHERE id=? AND escalated IS NULL", now, m["id"])[1]:
            continue
        boss = {r["name"]: r["boss"] for r in db.q("SELECT name, boss FROM agents WHERE hold!='retired'")}
        seen, up = {m["author"]}, boss.get(m["author"], "")
        while up and up not in seen and f",{up}," in m["sent_to"]:
            seen.add(up)
            up = boss.get(up, "")
        if up and up not in seen:
            tell(
                db, up,
                f"{m['author']} has been blocked for {(now - m['ts']) / 60:.0f} min with no reply from "
                f"{', '.join(a for a in m['sent_to'].split(',') if a)} (msg {m['id']}): {m['body']}\n"
                f"Unblock them: answer with `swarm reply {m['id']}` or by DM, or get them an answer.",
            )  # fmt: skip


def pin(db: DB, who: str, msg: int, cap: int) -> None:
    with atomic(db):
        m = db.one("SELECT channel, pinned FROM messages WHERE id=?", msg)
        if not m or members(m["channel"]) is not None:
            raise BoardError(f"message {msg} is not in a shared channel")
        if m["pinned"]:
            return
        pinned = db.val("SELECT COUNT(*) FROM messages WHERE channel=? AND pinned IS NOT NULL", m["channel"])
        if cap and pinned >= cap:
            raise BoardError(
                f"#{m['channel']} already has {cap} pins. Unpin one first: `swarm pins {m['channel']}`"
            )
        db.x("UPDATE messages SET pinned=?, pinned_by=? WHERE id=?", time.time(), who, msg)


def unpin(db: DB, msg: int) -> None:
    db.x("UPDATE messages SET pinned=NULL, pinned_by='' WHERE id=?", msg)


def pins(db: DB, channels: list[str]) -> list[dict]:
    marks = ",".join("?" * len(channels))
    return db.q(
        f"SELECT * FROM messages WHERE pinned IS NOT NULL AND channel IN ({marks}) ORDER BY channel, id",
        *channels,
    )


def set_fact(db: DB, who: str, key: str, body: str, cap: int = 0, max_chars: int = 0) -> None:
    """Record what the swarm has agreed and must not forget, under a short key. Setting a key again
    replaces it, an empty body removes it, and every change is kept in #facts."""
    body = body.strip()
    if not CHANNEL.match(key):
        raise BoardError(f"a fact's key looks like api-style, not {key!r}")
    if max_chars and len(body) > max_chars:
        raise BoardError(f"a fact is at most {max_chars} chars; this one is {len(body)}")
    with atomic(db):
        if not body:
            if not db.x("DELETE FROM facts WHERE key=?", key)[1]:
                raise BoardError(f"there is no fact {key}")
        elif cap and not db.one("SELECT 1 FROM facts WHERE key=?", key) and len(facts(db)) >= cap:
            raise BoardError(f"there are already {cap} facts. Replace or remove one: `swarm facts`")
        else:
            db.x(
                "INSERT OR REPLACE INTO facts(key, body, by, ts) VALUES(?,?,?,?)", key, body, who, time.time()
            )
        post(db, who, "facts", f"{key}: {body or '(removed)'}", reach=set())


def facts(db: DB) -> list[dict]:
    return db.q("SELECT * FROM facts ORDER BY key")


def digest(db: DB, channels: list[str] | None, working_minutes: float) -> str:
    """The board in a few lines, for an agent that has not been following it: what is agreed, who is
    on what, what is waiting for an answer, and what was found. `channels` limits it to those."""
    now = time.time()
    marks = ",".join("?" * len(channels or []))
    where = f" AND channel IN ({marks})" if channels is not None else " AND channel NOT LIKE 'dm:%'"
    args = channels or []

    def ago(ts: float) -> str:
        return f"{(now - ts) / 60:.0f} min ago"

    def rows(sql: str, *more) -> list[dict]:
        return db.q(f"SELECT * FROM messages WHERE {sql}{where} ORDER BY id DESC", *more, *args)

    working: dict[str, dict] = {}
    for m in rows("kind='working' AND ts>?", now - working_minutes * 60):
        working.setdefault(m["author"], m)  # an agent's latest note replaces its earlier ones
    parts = [
        ("Agreed facts", [f"{f['key']}: {f['body']}" for f in facts(db)]),
        ("Pinned", [render(m) for m in rows("pinned IS NOT NULL")[::-1]]),
        ("Who is on what", [f"{m['author']}: {m['body']} ({ago(m['ts'])})" for m in working.values()]),
        ("Waiting for an answer", [render(m) for m in rows(f"{is_ask(db)} AND answered IS NULL")[:10][::-1]]),
        ("Recent findings", [render(m) for m in rows("kind='finding'")[:8][::-1]]),
        ("Recent handoffs", [render(m) for m in rows("kind='handoff'")[:3][::-1]]),
        ("Channels", [
            f"#{r['channel']}: {r['n']} messages, the last {ago(r['last'])}"
            for r in db.q(
                f"SELECT channel, COUNT(*) AS n, MAX(ts) AS last FROM messages WHERE 1{where} "
                "GROUP BY channel ORDER BY last DESC LIMIT 12",
                *args,
            )
        ]),
    ]  # fmt: skip
    return "\n".join(f"{title}:\n" + "\n".join(f"    {x}" for x in lines) for title, lines in parts if lines)


def tell(db: DB, agent: str, text: str) -> None:
    """A notice from the swarm itself to one agent: an assignment, a finished task, a new manager."""
    post(db, "swarm", dm_channel(agent, "swarm"), text)


def finished_unowned(db: DB, task_id: int) -> bool:
    """Whether an unowned task's work is done anyway: it has subtasks and all are done, or a merged
    submission names it."""
    subs = db.q("SELECT status FROM tasks WHERE parent=?", task_id)
    return (bool(subs) and all(s["status"] == "done" for s in subs)) or bool(
        db.val("SELECT COUNT(*) FROM submissions WHERE task=? AND status='merged'", task_id)
    )


# ---- tasks ------------------------------------------------------------------------------
# A task is open, claimed (it has an owner) or done, and every change of that goes through `transition`:
# its checks and its write are one transaction, so of two requests at once only one can win.
MOVES = {  # move -> (the states it starts from, the state it leaves the task in)
    "claim": (("open",), "claimed"),  # an agent takes it
    "award": (("open",), "claimed"),  # an agent won its auction
    "assign": (("open", "claimed"), "claimed"),  # a manager, the operator or the swarm hands it to someone
    "release": (("claimed",), "open"),  # its owner gives it back, or the swarm does for an owner who left
    "close": (("open", "claimed"), "done"),
}
MOVERS = {"human", "swarm"}  # may move any task, with no cap


def transition(
    db: DB, task_id: int, move: str, by: str, to: str = "", result: str = "", cap: int = 0
) -> dict:
    """Make one move of a task (MOVES) for `by`, giving it to `to` (assign, award), with `result` (close).
    `cap` is the most claimed tasks the new owner may hold. Returns the task as it is now; refuses with
    a BoardError, and changes nothing, when the task is in another state or the move is not `by`'s."""
    starts, ends = MOVES[move]
    with atomic(db):
        t = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if not t:
            raise BoardError(f"no task {task_id}")
        if t["status"] not in starts:
            raise BoardError(f"task {task_id} is {t['status']} (owner: {t['owner'] or 'none'})")
        owner = {"claim": by, "award": to, "assign": to, "release": "", "close": t["owner"]}[move]
        if (
            move == "assign"
            and t["status"] == "claimed"
            and by not in (*MOVERS, t["owner"], t["assigned_by"])
        ):
            raise BoardError(f"task {task_id} is claimed (owner: {t['owner']})")
        if move == "release" and by not in (*MOVERS, t["owner"]):
            raise BoardError(f"task {task_id} is {t['owner']}'s to give back, not yours")
        if move == "close" and not (
            by in (*MOVERS, t["owner"], t["assigned_by"])
            or (not t["owner"] and t["created_by"] != by and finished_unowned(db, task_id))
        ):
            raise BoardError(
                f"task {task_id} is not yours to close (only its owner, whoever assigned it or the operator; "
                "anyone may close an unowned task once all its subtasks are done or a merged submission names it)"
            )
        if ends == "claimed" and t["status"] == "open":
            waits = [
                d
                for d in t["deps"].split(",")
                if d and db.val("SELECT status FROM tasks WHERE id=?", int(d)) != "done"
            ]
            if waits:
                raise BoardError(f"task {task_id} is blocked by unfinished task(s) {', '.join(waits)}")
        if ends == "claimed" and cap and by not in MOVERS and owner != t["owner"]:
            held = db.val("SELECT COUNT(*) FROM tasks WHERE status='claimed' AND owner=?", owner)
            if held >= cap:
                raise BoardError(
                    f"you already hold {held} claimed task(s); finish one before claiming another" if owner == by
                    else f"{owner} already holds {held} claimed task(s), the most they may hold"
                )  # fmt: skip
        now = time.time()
        assigned = {"claim": "", "award": "auction", "assign": by, "release": "", "close": t["assigned_by"]}[
            move
        ]
        db.x(
            "UPDATE tasks SET status=?, owner=?, assigned_by=?, claimed=?, done=?, result=? "
            "WHERE id=? AND status=? AND owner=?",
            ends, owner, assigned, now if ends == "claimed" else t["claimed"], now if ends == "done" else None,
            result if ends == "done" else t["result"], task_id, t["status"], t["owner"],
        )  # fmt: skip
        t = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if ends != "open":
            later(db, "task_done" if ends == "done" else "task_claimed", task=t)
    return t


def close_task(db: DB, task_id: int, me: str, result: str) -> bool:
    """Mark a task done by `me` (its owner, whoever assigned it, the operator, or the swarm itself), and tell whoever asked
    for it, and the owner of its parent once every subtask is done. Anyone but its creator may also
    close an unowned task whose work is finished. False if it is not `me`'s to close."""
    with atomic(db):
        try:
            t = transition(db, task_id, "close", me, result=result)
        except BoardError:
            return False
        asker = t["assigned_by"] if db.agent(t["assigned_by"]) else t["created_by"]  # not "auction"
        if asker != me and db.agent(asker):
            said = f" Result: {result}" if result else ""
            tell(db, asker, f"Task #{task_id} ({t['title']}) was finished by {me}.{said}")
        for m in (db.agent(me) or {}).get("also", "").split(","):
            if m and m != asker and db.agent(m):  # a dotted-line manager is told of results too
                tell(db, m, f"Task #{task_id} ({t['title']}) was finished by {me}, your dotted-line report.")
        parent = t["parent"] and db.one("SELECT * FROM tasks WHERE id=? AND status!='done'", t["parent"])
        if parent and not db.val(
            "SELECT COUNT(*) FROM tasks WHERE parent=? AND status!='done'", parent["id"]
        ):
            lead = parent["owner"] or parent["created_by"]
            if lead not in (me, asker) and db.agent(lead):
                tell(db, lead, f"Every subtask of task #{parent['id']} ({parent['title']}) is done.")
    return True


def inbox(db: DB, agent: str, limit: int = 30) -> list[dict]:
    """Undelivered messages for this agent: the operator, the swarm and its manager first, then
    questions and blockers, then the rest, then posts that are only related to its work, oldest
    first within each."""
    return db.q(
        "SELECT m.*, i.rank FROM inbox i JOIN messages m ON m.id=i.msg WHERE i.agent=? "
        "ORDER BY i.rank, m.id LIMIT ?",
        agent,
        limit,
    )


def wakes(notes: list[dict], batch_seconds: float) -> bool:
    """Whether these undelivered messages are a reason to run a turn now. Anything from the operator,
    the swarm or a manager, and any ask, is. Ordinary messages are once the oldest has waited
    `batch_seconds`, so a burst of them costs one turn. Related posts never are."""
    now = time.time()
    return any(m["rank"] < 2 or (m["rank"] == 2 and now - m["ts"] >= batch_seconds) for m in notes)


def delivered(db: DB, agent: str, messages: list[dict]) -> None:
    db.many("DELETE FROM inbox WHERE agent=? AND msg=?", [(agent, m["id"]) for m in messages])


def render(m: dict) -> str:
    where = "DM" if m["channel"].startswith("dm:") else f"#{m['channel']}"
    thread = f", thread {m['thread']}" if m["thread"] else ""
    ask = ""
    if m["kind"] == "proposal" and m["answered"] is None:
        ask = f', proposal: `swarm accept {m["id"]}` or `swarm decline {m["id"]} "<why>"`'
    elif m["kind"] in mods.kind.items and mods.kind.about(m["kind"]).get("ask") and m["answered"] is None:
        ask = f", {m['kind']}: answer with `swarm reply {m['id']}`"
    elif m["kind"]:
        ask = f", {m['kind']}"
    return f"[{where} msg {m['id']}{thread}{ask}] {m['author']}: {m['body']}"
