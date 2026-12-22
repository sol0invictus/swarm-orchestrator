"""The organisation: who reports to whom, and what a reporting line allows.

Every function takes the tree as {agent: manager}, with '' for an agent at the top.
"""

from . import board, mods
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


# A comms mode says who an agent may talk to: fn(tree, agent) -> (the agents it may address, the
# public channels it may post in), with None for no limit. `who` describes it to the agents.
@mods.comms("open")
def _open(t: dict[str, str], name: str) -> tuple[None, None]:
    return None, None


def _near(t: dict[str, str], name: str) -> set[str]:
    return set(reports(t, name)) | ({t[name]} if t.get(name) else set())


@mods.comms("team", who="your manager, your reports and your teammates")
def _team(t: dict[str, str], name: str) -> tuple[set[str], set[str]]:
    """A team shares the channel named after its manager; the agents at the top share #general."""
    mine = {f"team-{name}"} if reports(t, name) else set()
    return _near(t, name) | team(t, name), mine | {f"team-{t[name]}" if t.get(name) else "general"}


@mods.comms("chain", who="your manager and your reports")
def _chain(t: dict[str, str], name: str) -> tuple[set[str], set[str]]:
    return _near(t, name), set()


def reach(t: dict[str, str], name: str, comms: str) -> set[str] | None:
    """The agents this one may address, or None when anyone may talk to anyone."""
    return mods.comms.get(comms)(t, name)[0]


def channels(t: dict[str, str], name: str, comms: str) -> set[str] | None:
    """The public channels this agent may post in, or None for all."""
    return mods.comms.get(comms)(t, name)[1]


# An assign mode says who a manager may hand a task to: fn(tree, manager) -> the agents.
mods.assign("reports", whom="one of your reports")(lambda t, me: set(reports(t, me)))
mods.assign("subtree", whom="anyone below you")(subtree)
mods.assign("anyone", whom="any agent")(lambda t, me: set(t) - {me})


# A review mode narrows who reviews an author's work: fn(tree, author, reviewers, models) -> those to ask.
# `models` maps each agent to its (harness, model). If none of them can review, anyone may.
mods.review_by("anyone")(lambda t, author, names, models: names)
mods.review_by("team")(lambda t, author, names, models: team(t, author))


@mods.review_by("manager")
def _manager(t: dict[str, str], author: str, names: list[str], models: dict) -> list[str]:
    return [b for b in chain(t, author) if b in names][:1]


@mods.review_by("independent")
def _independent(t: dict[str, str], author: str, names: list[str], models: dict) -> list[str]:
    """Reviewers on another model or harness than the author, else outside the author's team, else anyone."""
    other = [n for n in names if models[n] != models[author]]
    return other or [n for n in names if n not in team(t, author)] or names


def links(db: DB) -> list[dict]:
    """One agent addressing another: a DM, a reply in someone's thread, an @mention, or a review."""
    names = {r["name"] for r in db.q("SELECT name FROM agents")}
    out = []
    for p in db.q(
        "SELECT m.ts, m.author, m.channel, m.body, m.sent_to, r.author AS root FROM messages m "
        "LEFT JOIN messages r ON r.id=m.thread WHERE m.author NOT IN ('human', 'merge-bot', 'swarm')"
    ):
        # sent_to adds whoever was addressed by role: @manager, @owner:<path> and the like
        to = set(board.MENTION.findall(p["body"])) | {p["root"]} | set(p["sent_to"].split(","))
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
