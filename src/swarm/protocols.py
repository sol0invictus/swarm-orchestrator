"""Ways to coordinate that are not a reporting line: group decisions and task auctions.

A decision is a question with fixed options, put to a set of voters for one or more rounds. In every
round each voter picks an option and gives a reason; between rounds everyone sees the others' choices
and reasons and votes again, so several rounds make a debate. It is settled as soon as a round is
unanimous, or after the last round by its rule: majority, consensus (which records whether everyone
agreed), or leader (the most senior voter's choice).

In an auction, agents bid the number of turns they expect a task to take. The task goes to the agent
who would finish it first: its bid plus the bids it has already won and not finished."""

import json
import time
from collections import Counter

from . import board, org
from .config import Config
from .db import DB
from .mergeq import SwarmError

RULES = ("majority", "consensus", "leader")

# ---- decisions -------------------------------------------------------------------------


def _row(db: DB, decision: int) -> dict:
    d = db.one("SELECT * FROM decisions WHERE id=?", decision)
    if not d:
        raise SwarmError(f"no decision {decision}")
    return {**d, "options": json.loads(d["options"]), "voters": json.loads(d["voters"])}


def ballots(db: DB, decision: int, round_: int) -> list[dict]:
    return db.q("SELECT * FROM ballots WHERE decision=? AND round=? ORDER BY ts", decision, round_)


def open_decision(
    db: DB, cfg: Config, opener: str, question: str, options: list[str],
    rule: str = "", rounds: int = 0, gate: bool = False,
) -> int:  # fmt: skip
    question, options = question.strip(), [str(o).strip() for o in options]
    rule, rounds = rule or cfg.decide.rule, rounds or cfg.decide.rounds
    if not question or not 2 <= len(options) <= 8 or not all(options) or len(set(options)) < len(options):
        raise SwarmError("a decision needs a question and 2 to 8 different options")
    if rule not in RULES or not 1 <= rounds <= 6:
        raise SwarmError(f"rule must be one of {', '.join(RULES)}, with 1 to 6 rounds")
    t = org.tree(db)
    voters = sorted(t)
    if cfg.decide.voters == "team" and opener in t:  # the opener's manager, reports and teammates
        voters = sorted({opener} | (org.reach(t, opener, "team") or set()))
    if len(voters) < 2:
        raise SwarmError("there is nobody to decide this with")
    leader = min(voters, key=lambda v: (len(org.chain(t, v)), v != opener, v))
    now = time.time()
    decision = db.x(
        "INSERT INTO decisions(ts, question, options, opened_by, rule, rounds, voters, leader, gate, round_started) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        now, question, json.dumps(options), opener, rule, rounds, json.dumps(voters), leader, int(gate), now,
    )[0]  # fmt: skip
    _announce(db, _row(db, decision))
    return decision


def _announce(db: DB, d: dict) -> None:
    how = {
        "majority": "the option with the most votes wins",
        "consensus": "the group should end up agreeing",
        "leader": f"{d['leader']} decides after hearing everyone",
    }[d["rule"]]
    lines = [f"Decision #{d['id']}, round {d['round']} of {d['rounds']} ({how}): {d['question']}"]
    lines += [f"  {i}. {o}" for i, o in enumerate(d["options"], 1)]
    if d["round"] > 1:
        lines.append("Last round the group was split:")
        lines += [
            f"  {b['agent']} chose {b['choice']}: {b['why']}" for b in ballots(db, d["id"], d["round"] - 1)
        ]
        lines.append("Weigh these reasons. Keep your choice or change it.")
    if d["gate"]:
        lines.append("Work waits on this: no task can be taken until it is settled.")
    lines.append(f'Vote now with: swarm vote {d["id"]} <option number> --why "<your reason>"')
    for voter in d["voters"]:
        board.tell(db, voter, "\n".join(lines))


def vote(db: DB, cfg: Config, me: str, decision: int, choice: int, why: str) -> str:
    d = _row(db, decision)
    if d["status"] != "open":
        raise SwarmError(f"decision {decision} is already settled")
    if me not in d["voters"]:
        raise SwarmError(f"you are not one of the voters of decision {decision}")
    if not 1 <= choice <= len(d["options"]):
        raise SwarmError(f"choose an option number from 1 to {len(d['options'])}")
    db.x(
        "INSERT INTO ballots(decision, round, agent, choice, why, ts) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(decision, round, agent) DO UPDATE SET choice=excluded.choice, why=excluded.why, ts=excluded.ts",
        decision, d["round"], me, choice, why.strip()[:1000], time.time(),
    )  # fmt: skip
    _advance(db, d, timed_out=False)
    return _row(db, decision)["status"]


def _advance(db: DB, d: dict, timed_out: bool) -> None:
    cast = ballots(db, d["id"], d["round"])
    able = {r["name"] for r in db.q("SELECT name FROM agents WHERE hold='' AND state!='exhausted'")}
    waiting = (set(d["voters"]) & able) - {b["agent"] for b in cast}
    if waiting and not timed_out:
        return
    now = time.time()
    if not cast:  # the round ran out with no vote at all
        db.x("UPDATE decisions SET status='failed', closed=?, detail='nobody voted' WHERE id=?", now, d["id"])
        return
    tally = Counter(b["choice"] for b in cast)
    unanimous = len(tally) == 1
    if not unanimous and d["round"] < d["rounds"]:
        db.x("UPDATE decisions SET round=round+1, round_started=? WHERE id=?", now, d["id"])
        _announce(db, _row(db, d["id"]))
        return
    top = max(tally.values())
    outcome = min(c for c, n in tally.items() if n == top)  # a tie goes to the option listed first
    detail = f"{top} of {len(cast)} votes in round {d['round']}"
    if sum(1 for n in tally.values() if n == top) > 1:
        detail += ", a tie broken by the order of the options"
    theirs = next((b["choice"] for b in cast if b["agent"] == d["leader"]), None)
    if d["rule"] == "leader" and theirs:
        outcome, detail = theirs, f"chosen by {d['leader']}; {tally[theirs]} of {len(cast)} voted for it"
    db.x(
        "UPDATE decisions SET status='decided', outcome=?, unanimous=?, closed=?, detail=? WHERE id=?",
        outcome, int(unanimous), now, detail, d["id"],
    )  # fmt: skip
    text = f"Decision #{d['id']} is settled: {d['question']} -> {d['options'][outcome - 1]} ({detail}). Act on it."
    for voter in d["voters"]:
        board.tell(db, voter, text)


def gating(db: DB) -> list[int]:
    """Open decisions that work waits on."""
    return [r["id"] for r in db.q("SELECT id FROM decisions WHERE status='open' AND gate=1")]


def settled(db: DB) -> list[str]:
    rows = db.q("SELECT question, options, outcome FROM decisions WHERE status='decided' ORDER BY id")
    return [f"{r['question']} -> {json.loads(r['options'])[r['outcome'] - 1]}" for r in rows]


def view(db: DB) -> list[dict]:
    """Every decision with its ballots, for the dashboard and `swarm decisions`."""
    out = []
    for r in db.q("SELECT id FROM decisions ORDER BY id"):
        d = _row(db, r["id"])
        d["ballots"] = db.q(
            "SELECT round, agent, choice, why FROM ballots WHERE decision=? ORDER BY round, ts", d["id"]
        )
        out.append(d)
    return out


# ---- auctions --------------------------------------------------------------------------


def bid(db: DB, cfg: Config, me: str, task: int, turns: int, why: str) -> None:
    if cfg.org.claim != "auction":
        raise SwarmError("tasks are not auctioned in this run")
    t = db.one("SELECT * FROM tasks WHERE id=?", task)
    if not t or t["status"] != "open":
        raise SwarmError(f"task {task} is not open for bids")
    if gating(db):
        raise SwarmError(f"decision #{gating(db)[0]} must be settled before any task is taken: vote first")
    lane = db.agent(me)["lane"]
    if t["lane"] and t["lane"] != lane:
        raise SwarmError(f"task {task} is in lane {t['lane']}, not yours")
    if any(
        db.val("SELECT status FROM tasks WHERE id=?", int(d)) != "done" for d in t["deps"].split(",") if d
    ):
        raise SwarmError(f"task {task} is blocked by unfinished tasks")
    if turns < 1:
        raise SwarmError("bid the number of turns you expect to need: 1 or more")
    db.x(
        "INSERT INTO bids(task, agent, turns, why, ts) VALUES(?,?,?,?,?) "
        "ON CONFLICT(task, agent) DO UPDATE SET turns=excluded.turns, why=excluded.why",
        task, me, turns, why.strip()[:500], time.time(),
    )  # fmt: skip


def _award(db: DB, cfg: Config) -> None:
    open_bids = db.q(
        "SELECT b.*, t.lane, t.title FROM bids b JOIN tasks t ON t.id=b.task WHERE t.status='open' ORDER BY b.ts"
    )
    if not open_bids:
        return
    able = db.q("SELECT name, lane FROM agents WHERE hold='' AND state!='exhausted'")
    load = {  # turns each agent has promised for auctioned tasks it still holds
        r["agent"]: r["turns"]
        for r in db.q(
            "SELECT b.agent, SUM(b.turns) AS turns FROM bids b JOIN tasks t ON t.id=b.task "
            "WHERE t.status='claimed' AND t.owner=b.agent AND t.assigned_by='auction' GROUP BY b.agent"
        )
    }
    now = time.time()
    for task in dict.fromkeys(b["task"] for b in open_bids):
        bids = [b for b in open_bids if b["task"] == task]
        eligible = {a["name"] for a in able if not bids[0]["lane"] or a["lane"] == bids[0]["lane"]}
        if eligible - {b["agent"] for b in bids} and now - bids[0]["ts"] < cfg.org.auction_seconds:
            continue  # someone may still bid
        # The earliest expected finish wins; on a tie, the agent holding less work, then the first to bid.
        won = min(
            bids, key=lambda b: (load.get(b["agent"], 0) + b["turns"], load.get(b["agent"], 0), b["ts"])
        )
        if db.x(
            "UPDATE tasks SET status='claimed', owner=?, claimed=?, assigned_by='auction' WHERE id=? AND status='open'",
            won["agent"], now, task,
        )[1]:  # fmt: skip
            load[won["agent"]] = load.get(won["agent"], 0) + won["turns"]
            board.tell(
                db, won["agent"],
                f"You won task #{task} ({won['title']}) with your bid of {won['turns']} turn(s), "
                f'out of {len(bids)} bid(s). It is yours: do it, then `swarm done {task} --result "<text>"`.',
            )  # fmt: skip


def tick(db: DB, cfg: Config) -> None:
    """Called about once a second: close decision rounds that ran out of time, and award auctions."""
    late = time.time() - cfg.decide.round_minutes * 60
    for r in db.q("SELECT id FROM decisions WHERE status='open' AND round_started<?", late):
        _advance(db, _row(db, r["id"]), timed_out=True)
    if cfg.org.claim == "auction":
        _award(db, cfg)


def pending(db: DB) -> bool:
    """A decision or an auction is still in progress, so the swarm is not finished."""
    return bool(
        db.val("SELECT COUNT(*) FROM decisions WHERE status='open'")
        or db.val("SELECT COUNT(*) FROM bids b JOIN tasks t ON t.id=b.task WHERE t.status='open'")
    )
