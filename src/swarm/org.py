"""The organisation: who reports to whom, and what a reporting line allows.

Every function takes the tree as {agent: manager}, with '' for an agent at the top.
"""

from . import board
from .db import DB


def tree(db: DB) -> dict[str, str]:
    rows = db.q("SELECT name, boss FROM agents WHERE hold!='retired' ORDER BY rowid")
    return {r["name"]: r["boss"] for r in rows}


def reports(t: dict[str, str], name: str) -> list[str]:
    return [a for a, boss in t.items() if boss == name]


def chain(t: dict[str, str], name: str) -> list[str]:
    """The agent's managers, nearest first."""
    out = []
    while (name := t.get(name, "")) and name not in out:
        out.append(name)
    return out


def subtree(t: dict[str, str], name: str) -> set[str]:
    """Everyone below the agent."""
    return {a for a in t if name in chain(t, a)}


def team(t: dict[str, str], name: str) -> set[str]:
    """The agents with the same manager. Agents at the top are one team."""
    return {a for a, boss in t.items() if boss == t.get(name, "") and a != name}


def depth(t: dict[str, str]) -> int:
    return 1 + max((len(chain(t, a)) for a in t), default=0)


def direction(t: dict[str, str], src: str, dst: str) -> str:
    if dst in chain(t, src):
        return "up"
    if src in chain(t, dst):
        return "down"
    return "lateral" if t.get(src, "") == t.get(dst, "") else "cross"


def reach(t: dict[str, str], name: str, comms: str) -> set[str] | None:
    """The agents this one may address, or None when anyone may talk to anyone."""
    if comms == "open":
        return None
    near = set(reports(t, name)) | ({t[name]} if t.get(name) else set())
    return near | team(t, name) if comms == "team" else near


def channels(t: dict[str, str], name: str, comms: str) -> set[str] | None:
    """The public channels this agent may post in, or None for all. A team shares the channel
    named after its manager; the agents at the top share #general."""
    if comms == "open":
        return None
    if comms == "chain":
        return set()
    mine = {f"team-{name}"} if reports(t, name) else set()
    return mine | {f"team-{t[name]}" if t.get(name) else "general"}


def links(db: DB) -> list[dict]:
    """One agent addressing another: a DM, a reply in someone's thread, an @mention, or a review."""
    names = {r["name"] for r in db.q("SELECT name FROM agents")}
    out = []
    for p in db.q(
        "SELECT m.ts, m.author, m.channel, m.body, r.author AS root FROM messages m "
        "LEFT JOIN messages r ON r.id=m.thread WHERE m.author NOT IN ('human', 'merge-bot', 'swarm')"
    ):
        to = set(board.MENTION.findall(p["body"])) | {p["root"]}
        if p["channel"].startswith("dm:"):
            to |= set(p["channel"].split(":")[1:])
        out += [
            {"ts": p["ts"], "src": p["author"], "dst": dst, "kind": "message"}
            for dst in sorted(to & names - {p["author"]})
        ]
    out += db.q(
        "SELECT r.ts, r.reviewer AS src, s.agent AS dst, r.verdict AS kind "
        "FROM reviews r JOIN submissions s ON s.id=r.sub"
    )
    return sorted(out, key=lambda x: x["ts"])
