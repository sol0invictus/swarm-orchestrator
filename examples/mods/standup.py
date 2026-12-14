"""A mod that adds standups: every few turns each agent records one line on what it did and what
is in its way. It adds a table, an agent command, instructions, a reminder, a metric and a dashboard tab.

    [run]
    mods = ["mods/standup.py"]
    [mod.standup]
    every = 3          # turns between standups
"""

import html
import time

from swarm import mods

mods.table(
    "CREATE TABLE IF NOT EXISTS standups(id INTEGER PRIMARY KEY, ts REAL, agent TEXT, turn INTEGER, text TEXT)",
    name="standups",
    times=["ts"],
)


def every(ctl) -> int:
    return int(ctl.cfg.mod.get("standup", {}).get("every", 3))


@mods.command("standup", usage='standup "<text>"', help="record what you did and what is in your way")
def standup(ctl, me: str, args: list[str]) -> str:
    text = " ".join(args).strip()
    if not text:
        raise ValueError("say what you did and what is in your way")
    turn = ctl.db.agent(me)["turns"] if me != "human" else 0
    ctl.db.x("INSERT INTO standups(ts, agent, turn, text) VALUES(?,?,?,?)", time.time(), me, turn, text[:500])
    return "standup recorded"


@mods.kickoff
def rules(ctl, spec) -> str:
    return f"- Every {every(ctl)} turns, record a standup in one line: what you did, and what is in your way."


@mods.each_turn
def remind(ctl, spec, row) -> str:
    last = ctl.db.val("SELECT MAX(turn) FROM standups WHERE agent=?", spec.name) or 0
    return '[standup] Yours is due: swarm standup "<text>"' if row["turns"] - last >= every(ctl) else ""


@mods.metrics
def count(db) -> dict:
    return {"standups": db.val("SELECT COUNT(*) FROM standups")}


@mods.panel("standups", title="Standups")
def panel(ctl) -> str:
    rows = ctl.db.q("SELECT * FROM standups ORDER BY id DESC LIMIT 100")
    if not rows:
        return "<h3>Standups</h3><div class='dim'>None yet.</div>"
    cells = "".join(
        f"<tr><td>{html.escape(r['agent'])}</td><td class='num'>{r['turn']}</td><td>{html.escape(r['text'])}</td></tr>"
        for r in rows
    )
    return f"<h3>Standups</h3><table><tr><th>Agent</th><th class='num'>Turn</th><th>Standup</th></tr>{cells}</table>"
