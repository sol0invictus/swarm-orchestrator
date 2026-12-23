"""Ways to coordinate that are not a reporting line: group decisions and task auctions.

A decision is a question with fixed options, put to a set of voters for one or more rounds. In every
round each voter picks an option and gives a reason; between rounds everyone sees the others' choices
and reasons and votes again, so several rounds make a debate. It is settled as soon as a round is
unanimous, or after the last round by its rule: majority, consensus (which records whether everyone
agreed), or leader (the most senior voter's choice).

How open tasks reach agents is a claim mode: agents take them (open), managers hand them out
(assigned), or agents bid for them (auction). In an auction, agents bid the number of turns they
expect a task to take. The task goes to the agent who would finish it first: its bid plus the bids
it has already won and not finished."""

import json
import time
from collections import Counter

from . import board, mods, org
from .config import Config
from .db import DB
from .mergeq import SwarmError
from .metrics import bid_ratios, scores


# A decision rule settles a decision after its last round: fn(decision, the round's ballots, votes per
# option) -> (the winning option's number, a note on how it won). `how` describes it to the voters.
def _most(d: dict, cast: list[dict], tally: Counter) -> tuple[int, str]:
    top = max(tally.values())
    detail = f"{top} of {len(cast)} votes in round {d['round']}"
    if sum(1 for n in tally.values() if n == top) > 1:
        detail += ", a tie broken by the order of the options"
    return min(c for c, n in tally.items() if n == top), detail  # a tie goes to the option listed first


mods.decision_rule("majority", how="the option with the most votes wins")(_most)
mods.decision_rule("consensus", how="the group should end up agreeing")(_most)


@mods.decision_rule("leader", how="{leader} decides after hearing everyone")
def _leader(d: dict, cast: list[dict], tally: Counter) -> tuple[int, str]:
    theirs = next((b["choice"] for b in cast if b["agent"] == d["leader"]), None)
    if not theirs:
        return _most(d, cast, tally)
    return theirs, f"chosen by {d['leader']}; {tally[theirs]} of {len(cast)} voted for it"


# Who votes on a decision: fn(tree, opener) -> the voters. The operator's decisions go to everyone.
mods.voters("all")(lambda t, opener: t)
mods.voters("team")(
    lambda t, opener: {opener} | (org.reach(t, opener, "team") or set())
)  # manager, reports, teammates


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
    rule: str = "", rounds: int = 0, gate: bool = False, free: bool = False,
) -> int:  # fmt: skip
    question, options = question.strip(), [str(o).strip() for o in options]
    rule, rounds = rule or cfg.decide.rule, rounds or max(cfg.decide.rounds, 1 + free)
    if (
        not question
        or not (free or 2 <= len(options))
        or len(options) > 8
        or not all(options)
        or len(set(options)) < len(options)
    ):
        raise SwarmError("a decision needs a question and 2 to 8 different options (an open one, 0 to 8)")
    mods.decision_rule.check(rule, cfg.mods)
    if not 1 + free <= rounds <= 6:
        raise SwarmError(f"a decision takes {1 + free} to 6 rounds")
    t = org.tree(db)
    voters = sorted(mods.voters.get(cfg.decide.voters)(t, opener) if opener in t else t)
    if len(voters) < 2:
        raise SwarmError("there is nobody to decide this with")
    leader = min(voters, key=lambda v: (len(org.chain(t, v)), v != opener, v))
    now = time.time()
    decision = db.x(
        "INSERT INTO decisions(ts, question, options, opened_by, rule, rounds, voters, leader, gate, open, round_started) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        now, question, json.dumps(options), opener, rule, rounds, json.dumps(voters), leader, int(gate), int(free), now,
    )[0]  # fmt: skip
    _announce(db, _row(db, decision))
    return decision


def _announce(db: DB, d: dict) -> None:
    how = mods.decision_rule.about(d["rule"]).get("how", d["rule"]).format(**d)
    lines = [f"Decision #{d['id']}, round {d['round']} of {d['rounds']} ({how}): {d['question']}"]
    lines += [f"  {i}. {o}" for i, o in enumerate(d["options"], 1)]
    if d["open"] and d["round"] == 1:
        lines.append(
            "This one is open: in this round you may add an option of your own and vote for it with "
            f'`swarm vote {d["id"]} --add "<option>" --why "<reason>"`. Later rounds vote on the options collected.'
        )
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


def vote(db: DB, cfg: Config, me: str, decision: int, choice: int, why: str, add: str = "") -> str:
    d = _row(db, decision)
    if d["status"] != "open":
        raise SwarmError(f"decision {decision} is already settled")
    if me not in d["voters"]:
        raise SwarmError(f"you are not one of the voters of decision {decision}")
    if add.strip():
        choice = _add_option(db, d, add.strip())
        d = _row(db, decision)
    if not 1 <= choice <= len(d["options"]):
        raise SwarmError(f"choose an option number from 1 to {len(d['options'])}")
    db.x(
        "INSERT INTO ballots(decision, round, agent, choice, why, ts) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(decision, round, agent) DO UPDATE SET choice=excluded.choice, why=excluded.why, ts=excluded.ts",
        decision, d["round"], me, choice, why.strip()[:1000], time.time(),
    )  # fmt: skip
    _advance(db, d, timed_out=False)
    return _row(db, decision)["status"]


def _add_option(db: DB, d: dict, text: str) -> int:
    """A voter's own option, in the first round of an open decision: its number (that of an equal one, if listed)."""
    if not d["open"] or d["round"] != 1:
        raise SwarmError("options can only be added in the first round of an open decision")
    same = [i for i, o in enumerate(d["options"], 1) if o.lower() == text.lower()]
    if same:
        return same[0]
    if len(d["options"]) >= 8:
        raise SwarmError("a decision has at most 8 options: vote for one of them")
    db.x("UPDATE decisions SET options=? WHERE id=?", json.dumps(d["options"] + [text[:200]]), d["id"])
    return len(d["options"]) + 1


def recount(db: DB) -> None:
    """Close the open rounds that only wait for voters who have gone: call it when one leaves or runs out of turns."""
    for r in db.q("SELECT id FROM decisions WHERE status='open'"):
        _advance(db, _row(db, r["id"]), timed_out=False)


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
    outcome, detail = mods.decision_rule.get(d["rule"])(d, cast, tally)
    db.x(
        "UPDATE decisions SET status='decided', outcome=?, unanimous=?, closed=?, detail=? WHERE id=?",
        outcome, int(unanimous), now, detail, d["id"],
    )  # fmt: skip
    text = f"Decision #{d['id']} is settled: {d['question']} -> {d['options'][outcome - 1]} ({detail}). Act on it."
    for voter in d["voters"]:
        board.tell(db, voter, text)
    db.emit("decided", decision=_row(db, d["id"]))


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


# ---- how tasks are taken ---------------------------------------------------------------


@mods.claim("open")
class Claim:
    """How open tasks reach agents: `[org] claim` picks one of these by name. This one lets agents
    take tasks themselves; the others change parts of it."""

    busy_too = False  # an agent that holds a task is still shown the open ones
    offer = "Open tasks you could claim: "  # what the list of open tasks is called in a prompt
    commands = ""  # lines for the agents' list of task commands

    def taking(self, boss: str) -> str:
        """What an agent is told about getting tasks. `boss` is its manager, or ''."""
        return "Claim a task before working on it. A task that depends on unfinished tasks cannot be claimed yet."

    def refuse(self, cfg: Config, db: DB, me: str, task: dict) -> str:
        """Why this agent may not take this task with `swarm claim`, or ''."""
        return ""

    def visible(self, agent: dict, free: list[dict]) -> list[dict]:
        """The open tasks to show this agent."""
        return free

    def waits(self, agent: dict) -> bool:
        """True if this agent has nothing to start on until it is given work."""
        return False

    def tick(self, db: DB, cfg: Config) -> None:
        """Called about once a second, to hand out tasks."""


@mods.claim("assigned")
class Assigned(Claim):
    """An agent with a manager only works on what the manager assigns."""

    def taking(self, boss: str) -> str:
        if not boss:
            return super().taking(boss)
        return "You do not pick tasks yourself: your manager assigns them to you. With none, tell your manager you are free."

    def refuse(self, cfg: Config, db: DB, me: str, task: dict) -> str:
        boss = db.agent(me)["boss"]
        return f"in this run your manager ({boss}) assigns your tasks; tell them you are free" if boss else ""

    def visible(self, agent: dict, free: list[dict]) -> list[dict]:
        return [] if agent["boss"] else free

    def waits(self, agent: dict) -> bool:
        return bool(agent["boss"])


@mods.claim("auction")
class Auction(Claim):
    busy_too = True  # a busy agent can still bid: its load counts against it
    offer = "Open tasks you could bid on (swarm bid <id> <turns>): "
    commands = '\n    swarm bid <id> <turns> --why "<text>"   offer to do an open task'

    def taking(self, boss: str) -> str:
        return (
            "Tasks are auctioned, not claimed. Bid the number of turns you honestly expect a task to take you. "
            "It goes to whoever would finish it first, counting the work they already hold, so bid on what "
            "you are well placed to do. You are told when you win one."
        )

    def refuse(self, cfg: Config, db: DB, me: str, task: dict) -> str:
        return f"tasks are auctioned in this run: swarm bid {task['id']} <turns you expect to need>"

    def winner(
        self, bids: list[dict], load: dict[str, int], score: dict[str, float] | None = None,
        ratio: dict[str, float] | None = None,
    ) -> dict:  # fmt: skip
        """The winning bid: the earliest expected finish; on a tie, the agent holding less work, then
        the first to bid. `load` is the turns each agent has promised for tasks it still holds. With
        `score` (agents' records), a bid is discounted down to half for a record of 1 and raised by half
        for a record of 0, and a tie goes to the better record. With `ratio` (turns used over turns
        bid on finished tasks), a bid is scaled by it, kept between 0.5 and 3: an agent that used
        twice the turns it bid is taken to need twice what it bids."""
        score, ratio = score or {}, ratio or {}

        def finish(b: dict) -> float:
            honest = min(max(ratio.get(b["agent"], 1), 0.5), 3)
            return (load.get(b["agent"], 0) + b["turns"] * honest) * (1.5 - score.get(b["agent"], 0.5))

        return min(
            bids,
            key=lambda b: (finish(b), -score.get(b["agent"], 0.5), load.get(b["agent"], 0), b["ts"]),
        )

    def tick(self, db: DB, cfg: Config) -> None:
        _award(db, cfg, self.winner)


def bid(db: DB, cfg: Config, me: str, task: int, turns: int, why: str) -> None:
    if not isinstance(mods.claim.get(cfg.org.claim), Auction):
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


def _award(db: DB, cfg: Config, winner) -> None:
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
        won = winner(bids, load, *((scores(db), bid_ratios(db)) if cfg.org.use_records else ()))
        if db.x(
            "UPDATE tasks SET status='claimed', owner=?, claimed=?, assigned_by='auction' WHERE id=? AND status='open'",
            won["agent"], now, task,
        )[1]:  # fmt: skip
            load[won["agent"]] = load.get(won["agent"], 0) + won["turns"]
            db.emit("task_claimed", task=db.one("SELECT * FROM tasks WHERE id=?", task))
            board.tell(
                db, won["agent"],
                f"You won task #{task} ({won['title']}) with your bid of {won['turns']} turn(s), "
                f'out of {len(bids)} bid(s). It is yours: do it, then `swarm done {task} --result "<text>"`.',
            )  # fmt: skip


def tick(db: DB, cfg: Config) -> None:
    """Called about once a second: close decision rounds that ran out of time or that only wait for voters
    who can no longer vote (retired, out of turns), and hand out tasks."""
    late = time.time() - cfg.decide.round_minutes * 60
    for r in db.q("SELECT id, round_started FROM decisions WHERE status='open'"):
        _advance(db, _row(db, r["id"]), timed_out=r["round_started"] < late)
    mods.claim.get(cfg.org.claim).tick(db, cfg)


def pending(db: DB) -> bool:
    """A decision or an auction is still in progress, so the swarm is not finished."""
    return bool(
        db.val("SELECT COUNT(*) FROM decisions WHERE status='open'")
        or db.val("SELECT COUNT(*) FROM bids b JOIN tasks t ON t.id=b.task WHERE t.status='open'")
    )
