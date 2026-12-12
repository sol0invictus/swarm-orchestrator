"""Message board rules: channels, threads, DMs, mentions, and who is told about a new message."""

import re
import time

from .db import DB

MENTION = re.compile(r"@([a-z][a-z0-9-]*)")
CHANNEL = re.compile(r"^[a-z][a-z0-9-]*$")
SYSTEM = {"human", "merge-bot", "swarm"}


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


def recipients(db: DB, author: str, channel: str, body: str, thread: int | None) -> set[str]:
    """Agents who get this message pushed into their next prompt.

    DMs go to the other party; public posts go to @mentioned agents, to everyone who wrote in the
    thread, and to agents whose policy is `lane` when it is their lane's channel. Agents with
    policy `none` only hear from the operator and the merge queue. Only those two may use @all,
    so one agent cannot wake the whole swarm.
    """
    agents = {r["name"]: r for r in db.q("SELECT name, lane, notify FROM agents WHERE hold!='retired'")}
    dm = members(channel)
    if dm is not None:
        out = set(dm)
    else:
        names = set(MENTION.findall(body))
        out = names & agents.keys()
        if "all" in names and author in SYSTEM:
            out |= agents.keys()
        if thread:
            out |= {
                r["author"]
                for r in db.q("SELECT DISTINCT author FROM messages WHERE id=? OR thread=?", thread, thread)
            }
        out |= {n for n, a in agents.items() if a["notify"] == "lane" and a["lane"] == channel}
    return {
        n for n in out if n in agents and n != author and (agents[n]["notify"] != "none" or author in SYSTEM)
    }


def post(
    db: DB, author: str, channel: str, body: str, thread: int | None = None, max_chars: int = 0,
    reach: set[str] | None = None,
) -> int:  # fmt: skip
    """`reach`, when given, is the set of agents the author is allowed to address."""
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
    msg = db.x(
        "INSERT INTO messages(ts, channel, thread, author, body) VALUES(?,?,?,?,?)",
        time.time(), channel, thread, author, body,
    )[0]  # fmt: skip
    db.many("INSERT OR IGNORE INTO inbox(agent, msg) VALUES(?,?)", [(a, msg) for a in to])
    return msg


def tell(db: DB, agent: str, text: str) -> None:
    """A notice from the swarm itself to one agent: an assignment, a finished task, a new manager."""
    post(db, "swarm", dm_channel(agent, "swarm"), text)


def inbox(db: DB, agent: str, limit: int = 30) -> list[dict]:
    """Undelivered messages for this agent, oldest first."""
    return db.q(
        "SELECT m.* FROM inbox i JOIN messages m ON m.id=i.msg WHERE i.agent=? ORDER BY m.id LIMIT ?",
        agent,
        limit,
    )


def delivered(db: DB, agent: str, messages: list[dict]) -> None:
    db.many("DELETE FROM inbox WHERE agent=? AND msg=?", [(agent, m["id"]) for m in messages])


def render(m: dict) -> str:
    where = "DM" if m["channel"].startswith("dm:") else f"#{m['channel']}"
    thread = f", thread {m['thread']}" if m["thread"] else ""
    return f"[{where} msg {m['id']}{thread}] {m['author']}: {m['body']}"
