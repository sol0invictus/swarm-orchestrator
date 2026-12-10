"""Message board rules: channels, threads, DMs, mentions and what counts as a notification."""

import re
import time

from .db import DB

MENTION = re.compile(r"@([a-z][a-z0-9-]*)")
CHANNEL = re.compile(r"^[a-z][a-z0-9-]*$")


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


def post(db: DB, author: str, channel: str, body: str, thread: int | None = None, max_chars: int = 0) -> int:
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
    return db.x(
        "INSERT INTO messages(ts, channel, thread, author, body) VALUES(?,?,?,?,?)",
        time.time(),
        channel,
        thread,
        author,
        body,
    )[0]


def notifications(db: DB, agent: str, cursor: int, limit: int = 30) -> list[dict]:
    """Messages after `cursor` that this agent must see: DMs, @mentions, and replies in its threads.

    Ordinary channel traffic is not pushed. Agents read channels on demand, which keeps a busy
    board from flooding every agent's context.
    """
    mine = {
        r["t"] for r in db.q("SELECT DISTINCT COALESCE(thread, id) AS t FROM messages WHERE author=?", agent)
    }
    out = []
    for m in db.q("SELECT * FROM messages WHERE id>? AND author!=? ORDER BY id", cursor, agent):
        dm = members(m["channel"])
        if dm is not None:
            hit = agent in dm
        else:
            names = set(MENTION.findall(m["body"]))
            hit = agent in names or "all" in names or (m["thread"] in mine)
        if hit:
            out.append(m)
            if len(out) == limit:
                break
    return out


def render(m: dict) -> str:
    where = "DM" if m["channel"].startswith("dm:") else f"#{m['channel']}"
    thread = f", thread {m['thread']}" if m["thread"] else ""
    return f"[{where} msg {m['id']}{thread}] {m['author']}: {m['body']}"
