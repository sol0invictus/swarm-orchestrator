"""The organisation: who reports to whom, and what a reporting line allows.

Every function takes the tree as {agent: manager}, with '' for an agent at the top. The primary
manager assigns, hires and fires. An agent may also have dotted-line managers (`Tree.also`): they
count as team for comms and review, may assign within their lane, and are told of results.
"""

from . import board, mods
from .db import DB


class Tree(dict):
    """{agent: manager} that also carries the dotted lines: {agent: its dotted-line managers}."""

    also: dict[str, set[str]]


def tree(db: DB) -> Tree:
    rows = db.q("SELECT name, boss, also FROM agents WHERE hold!='retired' ORDER BY rowid")
    t = Tree({r["name"]: r["boss"] for r in rows})
    t.also = {r["name"]: set(r["also"].split(",")) & t.keys() for r in rows if r["also"]}
    return t


def dotted_reports(t: dict[str, str], name: str) -> set[str]:
    """The agents that have this one as a dotted-line manager."""
    return {a for a, ms in getattr(t, "also", {}).items() if name in ms}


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
    """The agents with the same manager, the agent's dotted-line managers and those it manages that way.
    Agents at the top are one team."""
    mates = {a for a, boss in t.items() if boss == t.get(name, "") and a != name}
    return mates | getattr(t, "also", {}).get(name, set()) | dotted_reports(t, name)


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
    mine = {f"team-{name}"} if reports(t, name) or dotted_reports(t, name) else set()
    theirs = {f"team-{m}" for m in getattr(t, "also", {}).get(name, ())}
    return _near(t, name) | team(t, name), mine | theirs | {f"team-{t[name]}" if t.get(name) else "general"}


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


def dotted_assign(t: dict[str, str], me: str, task_lane: str, my_lane: str) -> set[str]:
    """Whom a dotted-line manager may hand a task to: its dotted reports, for a task in its own lane."""
    return dotted_reports(t, me) if task_lane and task_lane == my_lane else set()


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
    other = [n for n in names if models[n] != models.get(author)]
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
