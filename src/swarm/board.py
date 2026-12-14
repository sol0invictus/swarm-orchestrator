"""Message board rules: channels, threads, DMs, mentions, and who is told about a new message."""

import re
import time

from . import mods
from .db import DB

MENTION = re.compile(r"@([a-z][a-z0-9-]*)")
CHANNEL = re.compile(r"^[a-z][a-z0-9-]*$")
SYSTEM = {"human", "merge-bot", "swarm"}
KINDS = {"question", "blocker"}  # messages that expect a reply


class BoardError(ValueError):
    pass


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


def recipients(db: DB, author: str, channel: str, body: str, thread: int | None) -> set[str]:
    """Agents who get this message pushed into their next prompt.

    A message addresses the other party of a DM, the agents it @mentions and everyone who wrote in
    its thread. Each agent's notify policy then decides: `mentions` tells it what addresses it,
    `lane` also every post in its lane's channel, and `none` only what the operator and the merge
    queue address to it. Only those two may use @all, so one agent cannot wake the whole swarm.
    """
    agents = {r["name"]: r for r in db.q("SELECT name, lane, notify FROM agents WHERE hold!='retired'")}
    dm = members(channel)
    if dm is not None:
        direct = set(dm)
    else:
        names = set(MENTION.findall(body))
        direct = names & agents.keys()
        if "all" in names and author in SYSTEM:
            direct |= agents.keys()
        if thread:
            direct |= {
                r["author"]
                for r in db.q("SELECT DISTINCT author FROM messages WHERE id=? OR thread=?", thread, thread)
            }
    return {
        n for n, a in agents.items()
        if n != author and mods.notify.get(a["notify"])(a, author, channel, n in direct)
    }  # fmt: skip


def post(
    db: DB, author: str, channel: str, body: str, thread: int | None = None, max_chars: int = 0,
    reach: set[str] | None = None, kind: str = "",
) -> int:  # fmt: skip
    """`reach`, when given, is the set of agents the author is allowed to address. A `kind` marks a
    message that expects a reply; it stays open until someone else replies in its thread."""
    if kind and kind not in KINDS:
        raise BoardError(f"a message is a {' or a '.join(sorted(KINDS))}, or has no kind")
    body = body.strip()
    if not body:
        raise BoardError("empty message")
    if max_chars and len(body) > max_chars:
        raise BoardError(f"message is {len(body)} chars, the cap is {max_chars}. Shorten it.")
    m = members(channel)
    if m is None and not CHANNEL.match(channel):
        raise BoardError(f"bad channel name {channel!r}")
    if m is not None and author not in m:
        raise BoardError("you are not part of that DM")
    if thread is not None:
        root = db.one("SELECT id, thread, channel FROM messages WHERE id=?", thread)
        if not root or root["channel"] != channel:
            raise BoardError(f"message {thread} is not in {channel}")
        thread = root["thread"] or root["id"]  # replying to a reply joins its thread
    to = recipients(db, author, channel, body, thread)
    if reach is not None:
        to &= reach
    asked = to | (
        {"human"} if author != "human" and "human" in [*(m or []), *MENTION.findall(body)] else set()
    )
    if kind and not asked:
        raise BoardError(f"a {kind} needs someone to answer it: @mention them, or send it as a DM")
    now = time.time()
    msg = db.x(
        "INSERT INTO messages(ts, channel, thread, author, body, kind, sent_to) VALUES(?,?,?,?,?,?,?)",
        now, channel, thread, author, body, kind, "".join(f",{a}" for a in sorted(asked)) + "," if asked else "",
    )[0]  # fmt: skip
    boss = {r["name"]: r["boss"] for r in db.q("SELECT name, boss FROM agents")} if to else {}
    db.many(
        "INSERT OR IGNORE INTO inbox(agent, msg, rank) VALUES(?,?,?)",
        [(a, msg, 0 if author in SYSTEM or author == boss[a] else 1 if kind else 2) for a in to],
    )
    if thread:  # a reply from anyone but the asker answers it
        db.x(
            "UPDATE messages SET answered=?, answered_by=? WHERE id=? AND kind!='' AND answered IS NULL AND author!=?",
            now, author, thread, author,
        )  # fmt: skip
    db.emit("message", message=db.one("SELECT * FROM messages WHERE id=?", msg))
    return msg


def resolve(db: DB, who: str, msg: int) -> None:
    """The asker, or the operator, withdraws a question or blocker that no longer needs a reply."""
    m = db.one("SELECT author, kind, answered FROM messages WHERE id=?", msg)
    if not m or not m["kind"]:
        raise BoardError(f"message {msg} is not a question or a blocker")
    if who not in (m["author"], "human"):
        raise BoardError("only whoever asked can withdraw it; to answer it use `swarm reply`")
    if m["answered"] is None:
        db.x("UPDATE messages SET answered=?, answered_by=? WHERE id=?", time.time(), who, msg)


def asks(db: DB, of: str | None = None, by: str | None = None) -> list[dict]:
    """Open questions and blockers, oldest first: those waiting on `of`, or those `by` asked."""
    where, args = "", []
    if of is not None:
        where, args = " AND sent_to LIKE ?", [f"%,{of},%"]
    if by is not None:
        where, args = where + " AND author=?", [*args, by]
    return db.q(f"SELECT * FROM messages WHERE kind!='' AND answered IS NULL{where} ORDER BY id", *args)


def pin(db: DB, who: str, msg: int, cap: int) -> None:
    m = db.one("SELECT channel, pinned FROM messages WHERE id=?", msg)
    if not m or members(m["channel"]) is not None:
        raise BoardError(f"message {msg} is not in a shared channel")
    if m["pinned"]:
        return
    if (
        cap
        and db.val("SELECT COUNT(*) FROM messages WHERE channel=? AND pinned IS NOT NULL", m["channel"])
        >= cap
    ):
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


def tell(db: DB, agent: str, text: str) -> None:
    """A notice from the swarm itself to one agent: an assignment, a finished task, a new manager."""
    post(db, "swarm", dm_channel(agent, "swarm"), text)


def inbox(db: DB, agent: str, limit: int = 30) -> list[dict]:
    """Undelivered messages for this agent: the operator, the swarm and its manager first, then
    questions and blockers, then the rest, oldest first within each."""
    return db.q(
        "SELECT m.* FROM inbox i JOIN messages m ON m.id=i.msg WHERE i.agent=? ORDER BY i.rank, m.id LIMIT ?",
        agent,
        limit,
    )


def delivered(db: DB, agent: str, messages: list[dict]) -> None:
    db.many("DELETE FROM inbox WHERE agent=? AND msg=?", [(agent, m["id"]) for m in messages])


def render(m: dict) -> str:
    where = "DM" if m["channel"].startswith("dm:") else f"#{m['channel']}"
    thread = f", thread {m['thread']}" if m["thread"] else ""
    ask = f", {m['kind']}: answer with `swarm reply {m['id']}`" if m["kind"] and m["answered"] is None else ""
    return f"[{where} msg {m['id']}{thread}{ask}] {m['author']}: {m['body']}"
