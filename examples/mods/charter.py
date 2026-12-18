"""A mod that gives a swarm a charter: who may hire, retire and vote, how much each agent may say,
and when an agent is out. It shows the parts that set policy rather than add features.

    [run]
    mods = ["mods/charter.py"]
    [org]
    hire = "proven"          # only an agent with merged work may hire
    fire = "peers"           # an agent may put a teammate's retirement to a vote
    max_agents = 12
    [decide]
    voters = "managers"      # the agents with reports vote, and whoever opened the decision
    [mod.charter]
    posts_per_hour = 20      # each agent's cap on board posts; 0 = none
    strikes = 3              # this many rejected submissions and an agent runs no more turns; 0 = never
    [[tripwires]]
    name = "force-push"
    pattern = "push --force"
    action = "retire"        # the agent leaves the swarm
"""

import time

from swarm import board, mods, org

SETTINGS = {"posts_per_hour": 0, "strikes": 0}
mods.kind("risk")(None)  # `swarm post <channel> "<text>" --kind risk`
mods.section(
    "charter",
    "- This swarm has a charter. You may post {{posts}} times an hour. After {{strikes}} rejected "
    "submissions you run no more turns, so check your work before you submit it.",
)


def setting(cfg, key: str) -> int:
    return int(cfg.mod.get("charter", {}).get(key, SETTINGS[key]))


@mods.check
def settings(cfg) -> str:
    unknown = set(cfg.mod.get("charter", {})) - set(SETTINGS)
    return (
        f"[mod.charter] has no {', '.join(sorted(unknown))}; it has: {', '.join(SETTINGS)}" if unknown else ""
    )


@mods.kickoff
def told(ctl, spec) -> str:
    posts, strikes = setting(ctl.cfg, "posts_per_hour"), setting(ctl.cfg, "strikes")
    return ctl.text("charter", posts=posts or "any number of", strikes=strikes or "any number of")


@mods.rule("post")
def quota(ctl, me: str, channel: str, **_) -> str:
    cap = setting(ctl.cfg, "posts_per_hour")
    said = ctl.db.val("SELECT COUNT(*) FROM messages WHERE author=? AND ts>?", me, time.time() - 3600)
    return f"the charter allows {cap} posts an hour, and you have made {said}" if cap and said >= cap else ""


@mods.budget
def struck_out(ctl, row: dict) -> str:
    strikes = setting(ctl.cfg, "strikes")
    rejected = ctl.db.val(
        "SELECT COUNT(*) FROM submissions WHERE agent=? AND status='rejected' AND plant=0", row["name"]
    )
    return f"struck out: {rejected} rejected submissions" if strikes and rejected >= strikes else ""


@mods.hire("proven")
def proven(ctl, me: str) -> str:
    merged = ctl.db.val("SELECT COUNT(*) FROM submissions WHERE agent=? AND status='merged'", me)
    return "" if merged else "only agents with merged work hire in this run"


@mods.fire("peers", vote=True, whom="a teammate, if the swarm votes for it")
def peers(ctl, me: str) -> set[str]:
    return org.team(org.tree(ctl.db), me)


@mods.voters("managers")
def managers(tree: dict[str, str], opener: str) -> set[str]:
    return {a for a in tree if org.reports(tree, a)} | {opener}


@mods.action("retire")
def retire(ctl, agent: str, rule: str, text: str) -> None:
    ctl.retire(agent, "charter", f"broke the charter: {rule}")


@mods.on("incident")
def flag(ctl, agent: str, rule: str, excerpt: str) -> None:
    board.post(ctl.db, "swarm", "general", f"{agent} set off `{rule}`.", kind="risk")
