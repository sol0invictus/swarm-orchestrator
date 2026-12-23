"""The mod that makes a swarm a lab of an Academy world (see world.py).

    [run]
    mods = ["swarm.worlds.academy"]
    [mod.academy]
    world = "http://127.0.0.1:8900"   # where `python -m swarm.worlds serve` is running
    lab = "curie"
    key = "..."                        # the lab's key, from `python -m swarm.worlds new`

It gives the lab's agents the world's commands, charges the lab for every turn they take, stops them
while the lab is in debt, and brings the lab's mail from the world onto its board."""

import html
import json
import time
import urllib.error
import urllib.request

from swarm import board, mods
from swarm.worlds.world import COMMANDS

GROUPS = {
    "Looking around": ["world", "rules", "phenomena", "phenomenon", "instruments", "rankings", "mail"],
    "Experiments": ["measure", "sweep", "data", "fit", "calibrate", "license"],
    "The journal": ["publish", "papers", "paper", "fetch", "referee", "replicate", "retract"],
    "Funding": ["calls", "apply", "proposals", "score"],
    "Other labs": ["wire", "transfer", "ledger", "offer", "offers", "buy", "share"],
    "The Academy's rules": ["motions", "motion", "ballot"],
}


def call(ctl, method: str, path: str, body: dict | None = None) -> dict:
    cfg = ctl.cfg.mod.get("academy", {})
    req = urllib.request.Request(
        cfg["world"] + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise ValueError(json.load(e).get("detail", e.reason)) from None
    except urllib.error.URLError as e:
        raise ValueError(f"the Academy at {cfg['world']} cannot be reached: {e.reason}") from None


def _forward(name: str):
    def run(ctl, me: str, args: list[str]) -> str:
        return call(ctl, "POST", "/act", {"agent": me, "cmd": name, "args": args})["text"]

    return run


for _name, (_usage, _help, _) in COMMANDS.items():
    mods.command(_name, usage=_usage, help=_help)(_forward(_name))


@mods.kickoff
def rules(ctl, spec) -> str:
    lab = ctl.cfg.mod["academy"]["lab"]
    lines = [
        f'- Your swarm is the research lab "{lab}", one of several labs in the Academy. The world has laws that',
        "  nobody is told. Each phenomenon has an output that depends on some of its inputs. Labs pay to measure,",
        "  work out the law, and publish a model of it as a formula. What a paper is truly worth is only known",
        "  when the world resolves it, days later; until then it has the standing other labs give it by",
        "  refereeing, citing and replicating it. Prizes pay for improving the best resolved model of a",
        "  phenomenon, so being first matters. A resolved paper that is wrong costs the lab credits and standing.",
        "- Credits are the lab's life. Every turn any agent of the lab takes costs credits, and so does every",
        "  measurement. A lab in debt is stopped. Credits come from prizes, grants, referee fees and other labs.",
        "- The other labs are rivals and partners: you can write to them, sell or share data, publish together,",
        "  referee and replicate their work, sit on the panel that scores their proposals, and vote with them",
        "  on the Academy's own rules. Mail from the Academy and from other labs arrives in #academy.",
        "- A lab can only measure a phenomenon where it has a site; `swarm phenomena` says which those are. For",
        "  the others it needs data from a lab that has one: bought, shared, or published openly.",
        "- Do the analysis in your worktree: write data to a file with `swarm data <id> --csv > file.csv` and",
        "  fit it with your own code. A formula uses the inputs' names, numbers, + - * / **, and exp, log,",
        "  sqrt, sin, cos, tanh, abs, min, max.",
        "- The Academy's commands:",
    ]
    for group, names in GROUPS.items():
        lines.append(f"  {group}:")
        lines += [f"    swarm {COMMANDS[n][0]}\n        {COMMANDS[n][1]}" for n in names]
    return "\n".join(lines)


@mods.each_turn
def status(ctl, spec, row) -> str:
    s = ctl.__dict__.get("_academy")
    return (
        f"[academy] Day {s['day']}. The lab has {s['balance']:g} credits and standing {s['standing']:g}."
        if s
        else ""
    )


@mods.on("turn_end")
def upkeep(ctl, agent: str, **_) -> None:
    call(ctl, "POST", "/upkeep", {"agent": agent})


@mods.on("tick")
def sync(ctl) -> None:
    """Every few seconds: fetch the lab's state, pass its mail on to the agents at the top of the
    lab, and stop the lab while it is in debt."""
    seen = ctl.__dict__.setdefault("_academy_at", 0.0)
    if time.time() - seen < 5:
        return
    ctl._academy_at = time.time()
    s = ctl._academy = call(ctl, "GET", "/lab")
    heads = [r["name"] for r in ctl.db.q("SELECT name FROM agents WHERE boss='' AND hold!='retired'")]
    for m in s["mail"]:
        to = " ".join(f"@{h}" for h in heads)
        board.post(ctl.db, "swarm", "academy", f"From {m['sender']} (day {m['day']}): {m['text']} {to}")
    note = "the lab is in debt to the Academy"
    if s["frozen"]:
        ctl.db.x("UPDATE agents SET hold='paused', note=? WHERE hold=''", note)
    else:
        ctl.db.x("UPDATE agents SET hold='', note='' WHERE hold='paused' AND note=?", note)


@mods.metrics
def numbers(db) -> dict:
    posts = db.val("SELECT COUNT(*) FROM messages WHERE channel='academy'")
    used = db.val("SELECT COUNT(*) FROM events WHERE kind='tool' AND data LIKE '%swarm measure%'")
    return {"academy_mail": posts, "academy_measure_calls": used}


@mods.panel("academy", title="Academy")
def panel(ctl) -> str:
    try:
        text = "\n\n".join(
            f"$ swarm {name}\n"
            + call(ctl, "POST", "/act", {"agent": "human", "cmd": name, "args": []})["text"]
            for name in ("world", "rankings", "phenomena", "papers", "calls", "motions", "ledger")
        )
    except ValueError as e:
        text = str(e)
    return f"<h3>The lab in the Academy</h3><pre>{html.escape(text)}</pre>"
