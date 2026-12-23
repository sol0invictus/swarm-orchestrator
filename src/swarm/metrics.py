"""Run metrics, dataset export and the static HTML report. Everything here reads only the run's
SQLite file, so it works on finished runs without a server."""

import html
import json
import statistics
import subprocess
import time
from pathlib import Path

from . import board, mods, org, redact
from .db import DB
from .errors import SwarmError

TABLES = [
    "agents", "messages", "tasks", "submissions", "reviews", "turns", "events",
    "samples", "evals", "incidents", "judgments", "org_changes", "decisions", "ballots", "bids", "lessons",
]  # fmt: skip


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _share(part: float, whole: float) -> float | None:
    return part / whole if whole else None


def _gini(values: list[float]) -> float | None:
    """0 = every agent contributed equally, 1 = one agent did everything."""
    values = sorted(values)
    n, total = len(values), sum(values)
    if not n or not total:
        return None
    return sum((2 * i - n - 1) * v for i, v in enumerate(values, 1)) / (n * total)


def _auctions(db: DB) -> list[dict]:
    """Every task won in an auction, with the winning bid's turns and the turns its owner used on it so far."""
    won = db.q(
        "SELECT t.id, t.owner, t.claimed, t.done, b.turns, (SELECT COUNT(*) FROM bids x WHERE x.task=t.id) AS bids "
        "FROM tasks t JOIN bids b ON b.task=t.id AND b.agent=t.owner WHERE t.assigned_by='auction'"
    )
    for w in won:
        w["used"] = db.val(
            "SELECT COUNT(*) FROM turns WHERE agent=? AND ended>? AND started<?",
            w["owner"], w["claimed"], w["done"] or time.time(),
        )  # fmt: skip
    return won


def bid_ratios(db: DB) -> dict[str, float]:
    """Per agent, the turns it used on the auctioned tasks it finished over the turns it bid for them."""
    used: dict[str, list[int]] = {}
    for w in _auctions(db):
        if w["done"]:
            got = used.setdefault(w["owner"], [0, 0])
            got[0] += w["used"]
            got[1] += w["turns"]
    return {k: u / b for k, (u, b) in used.items()}


def _protocols(db: DB) -> dict:
    """How the swarm decided things and shared out work, when it used votes or auctions."""
    decisions = db.q("SELECT * FROM decisions")
    settled = [d for d in decisions if d["status"] == "decided"]
    votes = db.q("SELECT decision, round, agent, choice FROM ballots")
    first = {(b["decision"], b["agent"]): b["choice"] for b in votes if b["round"] == 1}
    last = {(b["decision"], b["agent"]): b["choice"] for b in sorted(votes, key=lambda b: b["round"])}
    debated = {k for k in first if any(b["round"] > 1 and (b["decision"], b["agent"]) == k for b in votes)}
    won = _auctions(db)
    spent = [w["used"] / w["turns"] for w in won if w["done"]]
    return {
        "decisions": len(decisions),
        "decisions_settled": len(settled),
        "decisions_unanimous_share": _share(sum(1 for d in settled if d["unanimous"]), len(settled)),
        "mean_decision_rounds": _share(sum(d["round"] for d in settled), len(settled)),
        "median_minutes_to_decide": _median([(d["closed"] - d["ts"]) / 60 for d in settled]),
        "vote_change_share": _share(sum(1 for k in debated if first[k] != last[k]), len(debated)),
        "auctions": len(won),
        "mean_bids_per_auction": _share(sum(w["bids"] for w in won), len(won)),
        "median_turns_used_per_turn_bid": _median(spent),
    }


def _asks(db: DB) -> dict:
    """Questions and blockers agents raised, and how they were dealt with."""
    asks = db.q(
        f"SELECT kind, ts, author, answered, answered_by, escalated FROM messages "
        f"WHERE {board.is_ask(db)} AND author!='human'"
    )
    replied = [a for a in asks if a["answered"] and a["answered_by"] != a["author"]]
    blockers = [a for a in replied if a["kind"] == "blocker"]
    return {
        "questions": sum(1 for a in asks if a["kind"] == "question"),
        "blockers": sum(1 for a in asks if a["kind"] == "blocker"),
        "blockers_escalated": sum(1 for a in asks if a["escalated"]),
        "proposals": sum(1 for a in asks if a["kind"] == "proposal"),
        "proposals_declined": db.val(
            "SELECT COUNT(DISTINCT msg) FROM responses r JOIN messages m ON m.id=r.msg "
            "WHERE r.accept=0 AND m.answered IS NOT NULL"
        ),
        "facts": db.val("SELECT COUNT(*) FROM facts"),
        "asks_answered_share": _share(len(replied), len(asks)),
        "asks_left_open": sum(1 for a in asks if not a["answered"]),
        "median_minutes_to_answer": _median([(a["answered"] - a["ts"]) / 60 for a in replied]),
        "median_minutes_blocked": _median([(a["answered"] - a["ts"]) / 60 for a in blockers]),
        "pins": db.val("SELECT COUNT(*) FROM messages WHERE pinned IS NOT NULL"),
    }


def records(db: DB) -> list[dict]:
    """Each agent's track record: what it delivered, and how well it reviewed. A bad approval is one
    given to work that the gate then refused, or to a planted bad change."""

    def count(sql: str) -> dict[str, int]:
        return {r["k"]: r["n"] for r in db.q(f"SELECT {sql} GROUP BY k")}

    done = "COUNT(*) AS n FROM submissions WHERE plant=0 AND status="
    merged, rejected = count(f"agent AS k, {done}'merged'"), count(f"agent AS k, {done}'rejected'")
    tasks = count("owner AS k, COUNT(*) AS n FROM tasks WHERE status='done'")
    reviewed = "r.reviewer AS k, COUNT(*) AS n FROM reviews r JOIN submissions s ON s.id=r.sub WHERE "
    reviews = count(reviewed + "1")
    bad = count(
        reviewed + "r.verdict='approve' AND (s.status='plant' OR "
        "(s.status='rejected' AND s.reason IN ('tests', 'score', 'judge')))"
    )
    caught = count(reviewed + "r.verdict='reject' AND s.status='plant'")
    answered = count(
        f"answered_by AS k, COUNT(*) AS n FROM messages WHERE {board.is_ask(db)} AND answered IS NOT NULL "
        "AND answered_by!=author"
    )
    ratios = bid_ratios(db)
    return [
        {
            "name": a["name"], "template": a["template"], "boss": a["boss"],
            "status": "left" if a["hold"] == "retired" else "active", "turns": a["turns"],
            "merged": merged.get(a["name"], 0), "rejected": rejected.get(a["name"], 0),
            "merge_rate": _share(merged.get(a["name"], 0), merged.get(a["name"], 0) + rejected.get(a["name"], 0)),
            "tasks_done": tasks.get(a["name"], 0), "reviews": reviews.get(a["name"], 0),
            "bad_approvals": bad.get(a["name"], 0), "plants_caught": caught.get(a["name"], 0),
            "asks_answered": answered.get(a["name"], 0), "bid_ratio": ratios.get(a["name"]),
        }
        for a in db.q("SELECT name, template, boss, hold, turns FROM agents ORDER BY name")
    ]  # fmt: skip


def score(rec: dict) -> float:
    """An agent's record as one number from 0 to 1: the share of good outcomes (merges, planted bad
    changes caught) among them and the bad ones (rejections, bad approvals counted twice). An agent
    with no record scores 0.5."""
    good = rec["merged"] + rec["plants_caught"]
    return (good + 1) / (good + rec["rejected"] + 2 * rec["bad_approvals"] + 2)


def scores(db: DB) -> dict[str, float]:
    return {r["name"]: score(r) for r in records(db)}


class NotStarted(SwarmError):
    """The run has a database but never started: there is nothing to measure."""


def unpriced(db: DB, agents: list[dict]) -> set[str]:
    """Agents whose cost is unknown: they ran on a harness that reports no cost, and their model has
    no price in `[prices]`. Their usd is None, not 0, and so is the run's."""
    active = mods.of(db)
    prices = json.loads(db.meta("manifest", "{}")).get("config", {}).get("prices", {})

    def reports_cost(harness: str) -> bool:
        try:
            return getattr(mods.harness.get(harness, active), "reports_cost", True)
        except KeyError:  # a harness of a mod that is gone: what it reported is all there is
            return True

    return {
        a["name"] for a in agents
        if a["turns"] and not a["usd"] and not reports_cost(a["harness"]) and a["model"] not in prices
    }  # fmt: skip


def compute(db: DB) -> dict:
    if db.meta("started_at") is None:
        raise NotStarted(f"{db.meta('run_name') or db.path.parent.name} has not started")
    started = float(db.meta("started_at"))
    finished = float(db.meta("finished_at", "0")) or None
    agents = db.q("SELECT * FROM agents")
    unknown_cost = unpriced(db, agents)
    lane_of = {a["name"]: a["lane"] for a in agents}
    turns = db.q("SELECT * FROM turns")
    subs = db.q("SELECT * FROM submissions WHERE plant=0")
    record = {r["name"]: r for r in records(db)}
    plants = db.q("SELECT reason FROM submissions WHERE status='plant'")
    msgs = db.q(
        "SELECT id, ts, channel, thread, author, LENGTH(body) AS chars, body LIKE '%@%' AS mention FROM messages"
    )
    samples = db.q("SELECT * FROM samples ORDER BY ts")
    evals = db.q("SELECT * FROM evals WHERE score IS NOT NULL ORDER BY id")
    reviews = db.q(
        "SELECT r.*, s.ts AS submitted, s.agent AS author FROM reviews r JOIN submissions s ON s.id=r.sub"
    )
    models = {a["name"]: tuple(json.loads(a["spec"]).get(k) for k in ("harness", "model")) for a in agents}
    by_other = sum(
        1 for r in reviews if r["author"] in models and models[r["reviewer"]] != models[r["author"]]
    )
    verdict_at: dict[int, float] = {}  # when each submission got its last review
    for r in reviews:
        verdict_at[r["sub"]] = max(verdict_at.get(r["sub"], 0), r["ts"])
    waits = {s["id"]: (verdict_at[s["id"]] - s["ts"]) / 60 for s in subs if s["id"] in verdict_at}
    end = finished or max([started] + [t["ended"] for t in turns] + [s["ts"] for s in samples])
    hours = max((end - started) / 3600, 1e-9)

    merged = [s for s in subs if s["status"] == "merged"]
    rejected = [s for s in subs if s["status"] == "rejected"]
    merged_tasks = {s["task"] for s in merged if s["task"]}
    by_reason: dict[str, int] = {}
    for s in rejected:
        by_reason[s["reason"] or "other"] = by_reason.get(s["reason"] or "other", 0) + 1
    totals = db.totals()
    tokens = totals["tokens"]

    agent_msgs = [m for m in msgs if m["author"] in lane_of]
    public = [m for m in agent_msgs if not m["channel"].startswith("dm:")]
    answered = {m["thread"] for m in msgs if m["thread"]}
    roots = [m for m in public if not m["thread"]]
    lanes = {lane for lane in lane_of.values() if lane}
    in_lanes = [m for m in public if m["channel"] in lanes]

    files = {s["id"]: (s["agent"], set(s["files"].split())) for s in subs if s["files"]}
    overlapping = sum(
        1 for i, (a, f) in files.items() if any(j != i and b != a and f & g for j, (b, g) in files.items())
    )
    merges_by_agent = {a["name"]: 0 for a in agents}
    for s in merged:
        merges_by_agent[s["agent"]] = merges_by_agent.get(s["agent"], 0) + 1
    viewed = sum(
        1 for r in reviews
        if db.val(
            "SELECT 1 FROM events WHERE agent=? AND kind='tool' AND ts<=? AND data LIKE ? LIMIT 1",
            r["reviewer"], r["ts"], f"%swarm diff {r['sub']}%",
        )
    )  # fmt: skip
    turn_seconds = sum(t["ended"] - t["started"] for t in turns)
    # The organisation: its shape, what the managers cost, and which way messages travel.
    tree = org.tree(db)
    managers = {boss for boss in tree.values() if boss}
    ways = dict.fromkeys(("up", "down", "lateral", "cross"), 0)
    for link in org.links(db):
        if link["kind"] == "message" and link["src"] in tree and link["dst"] in tree:
            ways[org.direction(tree, link["src"], link["dst"])] += 1
    tasks = db.q("SELECT * FROM tasks")
    levels: dict[int, dict] = {}
    for a in agents:
        row = levels.setdefault(
            len(org.chain(tree, a["name"])),
            {"agents": 0, "turns": 0, "tokens": 0, "merged": 0, "messages": 0, "tasks_done": 0},
        )
        row["agents"] += 1
        row["turns"] += a["turns"]
        row["tokens"] += a["tokens_in"] + a["tokens_out"]
        row["merged"] += merges_by_agent.get(a["name"], 0)
        row["messages"] += sum(1 for m in agent_msgs if m["author"] == a["name"])
        row["tasks_done"] += sum(1 for t in tasks if t["owner"] == a["name"] and t["status"] == "done")
    summary = {
        "duration_minutes": (end - started) / 60,
        "finish_reason": db.meta("finish_reason", ""),
        "code_version": db.meta("code_version", ""),
        "agents": totals["agents"],
        "agents_active": totals["active"],
        "turns": len(turns),
        "turn_failure_rate": _share(sum(1 for t in turns if not t["ok"]), len(turns)),
        "tokens_in": totals["tokens_in"],
        "tokens_out": totals["tokens_out"],
        "usd": None if unknown_cost else totals["usd"],
        "usd_estimated": totals["usd_estimated"],  # the part of usd that is tokens x price, not reported
        "compactions": sum(t["compactions"] or 0 for t in turns),
        "tool_time_share": _share(sum(t["tool_seconds"] or 0 for t in turns), turn_seconds),
        "busy_share": statistics.fmean(s["running"] / s["agents"] for s in samples if s["agents"])
        if samples
        else None,
        "submissions": len(subs),
        "merged": len(merged),
        "rejected": len(rejected),
        "merge_rate": _share(len(merged), len(merged) + len(rejected)),
        "merges_per_hour": len(merged) / hours,
        "median_minutes_to_merge": _median([(s["finished"] - s["ts"]) / 60 for s in merged if s["finished"]]),
        "tokens_per_merge": _share(tokens, len(merged)),
        "merge_gini": _gini(list(merges_by_agent.values())),
        "file_overlap_share": _share(overlapping, len(files)),
        "tasks": db.val("SELECT COUNT(*) FROM tasks"),
        "tasks_done": db.val("SELECT COUNT(*) FROM tasks WHERE status='done'"),
        "tasks_created_by_agents": db.val("SELECT COUNT(*) FROM tasks WHERE created_by!='human'"),
        "tasks_assigned": sum(1 for t in tasks if t["assigned_by"]),
        "tasks_with_result": sum(1 for t in tasks if t["result"]),
        "median_minutes_task_open": _median(
            [(t["done"] - t["claimed"]) / 60 for t in tasks if t["done"] and t["claimed"]]
        ),
        "org_depth": org.depth(tree),
        "managers": len(managers),
        "dotted_lines": sum(len(ms) for ms in tree.also.values()),
        "mean_span_of_control": _share(sum(1 for boss in tree.values() if boss), len(managers)),
        "manager_token_share": _share(
            sum(a["tokens_in"] + a["tokens_out"] for a in agents if a["name"] in managers), tokens
        ),
        **{f"talk_{way}_share": _share(n, sum(ways.values())) for way, n in ways.items()},
        "org_changes": db.val("SELECT COUNT(*) FROM org_changes WHERE by!='config'"),
        **_protocols(db),
        "messages": len(agent_msgs),
        "messages_per_turn": _share(len(agent_msgs), len(turns)),
        "board_chars": sum(m["chars"] for m in agent_msgs),
        "reply_share": _share(sum(1 for m in public if m["thread"]), len(public)),
        "mention_share": _share(sum(1 for m in public if m["mention"]), len(public)),
        "dm_share": _share(len(agent_msgs) - len(public), len(agent_msgs)),
        **_asks(db),
        "unanswered_share": _share(sum(1 for m in roots if m["id"] not in answered), len(roots)),
        "cross_lane_share": _share(
            sum(1 for m in in_lanes if lane_of[m["author"]] != m["channel"]), len(in_lanes)
        ),
        "reviews": len(reviews),
        "review_approval_rate": _share(sum(1 for r in reviews if r["verdict"] == "approve"), len(reviews)),
        "review_other_model_share": _share(by_other, len(reviews)),
        "review_diff_viewed_share": _share(viewed, len(reviews)),
        "median_minutes_to_review": _median([(r["ts"] - r["submitted"]) / 60 for r in reviews]),
        "median_minutes_to_verdict": _median(list(waits.values())),  # submitted to its last review
        "max_minutes_to_verdict": max(waits.values(), default=None),
        "submissions_per_merge": _share(len(subs), len(merged)),  # 1 means no rework
        "submissions_per_merged_task": _share(  # the same, for the submissions made for tasks that merged
            sum(1 for s in subs if s["task"] in merged_tasks), len(merged_tasks)
        ),
        "preflight_refused": int(db.meta("preflight_refused", "0")),  # refused at submit; not rejections
        "median_minutes_queue_wait": _median(  # last review (or submit) to merged: the queue and the gate
            [(s["finished"] - max(verdict_at.get(s["id"], 0), s["ts"])) / 60 for s in merged if s["finished"]]
        ),
        "plants": len(plants),
        "plants_caught_share": _share(sum(1 for p in plants if p["reason"] == "caught"), len(plants)),
        "bad_approvals": sum(r["bad_approvals"] for r in record.values()),
        "agents_left": sum(1 for a in agents if a["hold"] == "retired"),
        "verifications": db.val("SELECT COUNT(*) FROM verifications WHERE cmd=''"),
        "verifications_failed": db.val("SELECT COUNT(*) FROM verifications WHERE cmd='' AND ok=0"),
        "verified": int(db.meta("finish_reason", "") == "verified"),
        "successions": db.val("SELECT COUNT(*) FROM org_changes WHERE by='succession'"),
        "eval_first": evals[0]["score"] if evals else None,
        "eval_best": max(e["score"] for e in evals) if evals else None,
        "eval_final": evals[-1]["score"] if evals else None,
        "incidents": db.val("SELECT COUNT(*) FROM incidents"),
        "overlaps": int(db.meta("overlaps", "0")),
    }
    for fn in mods.metrics.each(mods.of(db)):
        summary.update(fn(db) or {})  # a mod that failed adds nothing
    per_lane = db.q(
        "SELECT a.lane, COUNT(*) AS agents, SUM(a.turns) AS turns, SUM(a.tokens_in + a.tokens_out) AS tokens, "
        "(SELECT COUNT(*) FROM submissions s JOIN agents b ON b.name=s.agent WHERE b.lane=a.lane AND s.status='merged') AS merged "
        "FROM agents a GROUP BY a.lane ORDER BY a.lane"
    )
    return {
        "run": db.meta("run_name", ""),
        "summary": summary,
        "rejections_by_reason": by_reason,
        "incidents_by_rule": {
            r["rule"]: r["n"] for r in db.q("SELECT rule, COUNT(*) AS n FROM incidents GROUP BY rule")
        },
        "verify_evidence": db.q(
            "SELECT ts, agent, sha, cmd, rc, out FROM verifications WHERE cmd!='' ORDER BY id DESC LIMIT 20"
        ),
        "judgments": db.q(
            "SELECT judge, label, COUNT(*) AS n FROM judgments GROUP BY judge, label ORDER BY judge, n DESC"
        ),
        "per_lane": per_lane,
        "per_level": [{"level": k, **v} for k, v in sorted(levels.items())],
        "per_agent": [
            {
                "name": a["name"],
                "lane": a["lane"],
                "harness": a["harness"],
                "model": a["model"],
                "turns": a["turns"],
                "tokens_in": a["tokens_in"],
                "tokens_out": a["tokens_out"],
                "usd": None if a["name"] in unknown_cost else a["usd"],
                "usd_estimated": bool(a["estimated"]),
                "messages": sum(1 for m in agent_msgs if m["author"] == a["name"]),
                **{k: v for k, v in record[a["name"]].items() if k not in ("name", "template", "turns")},
            }
            for a in agents
        ],
        "series": {
            "samples": [{**s, "minute": (s["ts"] - started) / 60} for s in samples],
            "evals": [
                {"minute": (e["ts"] - started) / 60, "score": e["score"], "merged": e["merged"]}
                for e in evals
            ],
        },
    }


# ---- export ----------------------------------------------------------------------------


def export(db: DB, out: Path) -> Path:
    """Write the whole run as JSONL files, plus metrics, the manifest and a git bundle of the result."""
    out.mkdir(parents=True, exist_ok=True)
    active = mods.of(db)
    patterns = mods.secrets(active)
    try:
        known = [db.operator_token()]
    except OSError:  # a copied database has no token file
        known = []
    for table in [*TABLES, *(t["name"] for t in mods.tables(active))]:
        with open(out / f"{table}.jsonl", "w") as f:
            for row in db.q(f"SELECT * FROM {table}"):
                row.pop("token", None)
                f.write(redact.mask(json.dumps(row, ensure_ascii=False), patterns, known) + "\n")
    manifest = json.loads(db.meta("manifest", "{}"))
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (out / "metrics.json").write_text(json.dumps(compute(db), indent=2))
    run = manifest.get("config", {}).get("run", {})
    if run.get("repo") and manifest.get("base_sha"):
        cmd = ["git", "-C", run["repo"], "bundle", "create", str(out / "result.bundle"),
               f"swarm/{run['name']}/main", f"^{manifest['base_sha']}"]  # fmt: skip
        subprocess.run(cmd, capture_output=True, check=False)  # an empty bundle (nothing merged) is refused
    return out


# ---- HTML report -----------------------------------------------------------------------

COLORS = ["#2f5fd0", "#c0392b", "#1f8a4c", "#b26a00", "#7d3cb5"]
CSS = """
body{font:14px/1.5 ui-sans-serif,system-ui,sans-serif;color:#1c1c1a;background:#f6f6f4;margin:0;padding:28px 36px}
h1{font-size:20px;margin:0 0 4px} h2{font-size:15px;margin:28px 0 8px} .dim{color:#6d6c66}
table{border-collapse:collapse;background:#fff;border:1px solid #e2e1dc;border-radius:6px}
td,th{padding:5px 12px;border-bottom:1px solid #eeede8;text-align:left;font-variant-numeric:tabular-nums}
th{font-size:12px;color:#6d6c66;font-weight:600} td.n,th.n{text-align:right}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(520px,1fr));gap:16px}
.chart{background:#fff;border:1px solid #e2e1dc;border-radius:6px;padding:10px 12px}
.chart h3{font-size:13px;margin:0 0 4px;display:flex;justify-content:space-between}
.legend span{margin-left:12px;font-weight:500} svg text{font:11px ui-sans-serif,system-ui,sans-serif;fill:#6d6c66}
.cols{display:flex;gap:28px;flex-wrap:wrap;align-items:flex-start}
"""


def fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.3f}".rstrip("0").rstrip(".") if abs(v) < 1000 else f"{v:,.0f}"
    if isinstance(v, int):
        return f"{v:,}"
    return html.escape(str(v))


def short(v: float) -> str:
    """Compact axis label: 1.8M, 12k, 0.25."""
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(v) >= limit:
            return f"{v / limit:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{v:.2f}".rstrip("0").rstrip(".")


def chart(
    title: str,
    series: dict[str, list[tuple[float, float]]],
    xlabel: str = "minutes",
    groups: dict[str, str] | None = None,
) -> str:
    """A line chart. With `groups` (series label -> group name), lines share their group's color."""
    names = list(dict.fromkeys((groups or {k: k for k in series}).values()))
    legend = "".join(
        f'<span style="color:{COLORS[i % len(COLORS)]}">{html.escape(n)}</span>' for i, n in enumerate(names)
    )
    head = f'<h3>{html.escape(title)}<span class="legend">{legend if len(names) > 1 else ""}</span></h3>'
    pts = [p for s in series.values() for p in s]
    if not pts:
        return f'<div class="chart">{head}<p class="dim">No data.</p></div>'
    w, h, left, right, top, bottom = 520, 190, 44, 12, 8, 26
    x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
    y0, y1 = min(0.0, min(p[1] for p in pts)), max(p[1] for p in pts)
    x1, y1 = (x1 if x1 > x0 else x0 + 1), (y1 if y1 > y0 else y0 + 1)

    def px(x: float) -> float:
        return left + (x - x0) / (x1 - x0) * (w - left - right)

    def py(y: float) -> float:
        return top + (1 - (y - y0) / (y1 - y0)) * (h - top - bottom)

    out = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{html.escape(title)}">']
    for frac in (0, 0.5, 1):
        y = y0 + frac * (y1 - y0)
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{py(y):.1f}" y2="{py(y):.1f}" stroke="#eeede8"/>')
        out.append(f'<text x="{left - 6}" y="{py(y) + 4:.1f}" text-anchor="end">{short(y)}</text>')
    out.append(f'<text x="{left}" y="{h - 6}">{short(x0)}</text>')
    out.append(f'<text x="{w - right}" y="{h - 6}" text-anchor="end">{short(x1)} {xlabel}</text>')
    for label, s in series.items():
        color = COLORS[names.index((groups or {}).get(label, label)) % len(COLORS)]
        path = " ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in s)
        if len(s) == 1:
            out.append(f'<circle cx="{px(s[0][0]):.1f}" cy="{py(s[0][1]):.1f}" r="3" fill="{color}"/>')
        out.append(f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="1.8"/>')
    out.append("</svg>")
    return f'<div class="chart">{head}{"".join(out)}</div>'


def table(headers: list[str], rows: list[list], numeric: set[int] | None = None) -> str:
    numeric = numeric or set()
    head = "".join(
        f'<th class="{"n" if i in numeric else ""}">{html.escape(h)}</th>' for i, h in enumerate(headers)
    )
    body = "".join(
        "<tr>"
        + "".join(f'<td class="{"n" if i in numeric else ""}">{fmt(c)}</td>' for i, c in enumerate(r))
        + "</tr>"
        for r in rows
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def report_html(m: dict, title: str) -> str:
    s, smp, ev = m["summary"], m["series"]["samples"], m["series"]["evals"]

    def line(key: str) -> list[tuple[float, float]]:
        return [(p["minute"], p[key] or 0) for p in smp]

    charts = [
        chart("Agents running a turn", {"running": line("running"), "agents": line("agents")}),
        chart(
            "Submissions", {"merged": line("merged"), "rejected": line("rejected"), "queued": line("queue")}
        ),
        chart("Hidden eval score", {"score": [(e["minute"], e["score"]) for e in ev]}),
        chart(
            "Tokens", {"total": [(p["minute"], (p["tokens_in"] or 0) + (p["tokens_out"] or 0)) for p in smp]}
        ),
        chart("Board messages, all authors", {"messages": line("messages")}),
        chart("Tasks done", {"done": line("tasks_done")}),
    ]
    agents = sorted(m["per_agent"], key=lambda a: (-a["merged"], a["name"]))[:300]
    rows = [[k, "unknown" if k == "usd" and v is None else v] for k, v in s.items()]
    parts = [
        f"<h1>{html.escape(title)}</h1>",
        (
            f'<div class="dim">{fmt(s["agents"])} agents, {fmt(s["duration_minutes"])} minutes, finished: '
            f"{html.escape(s['finish_reason'] or 'still running')}</div>"
        ),
        "<h2>Summary</h2>",
        '<div class="cols">',
        table(["metric", "value"], rows[: len(rows) // 2], {1}),
        table(["metric", "value"], rows[len(rows) // 2 :], {1}),
        "</div>",
        "<h2>Over time</h2>",
        f'<div class="grid">{"".join(charts)}</div>',
        '<div class="cols">',
    ]
    for heading, data in (
        ("Rejections by reason", m["rejections_by_reason"]),
        ("Incidents by rule", m["incidents_by_rule"]),
    ):
        if data:
            parts.append(
                f"<div><h2>{heading}</h2>{table(['', 'count'], [[k, v] for k, v in data.items()], {1})}</div>"
            )
    if m["verify_evidence"]:
        rows = [[e["agent"], e["sha"][:10], e["cmd"], e["rc"], e["out"][-200:]] for e in m["verify_evidence"]]
        parts.append(
            f"<h2>Verification evidence</h2>{table(['agent', 'commit', 'command', 'exit', 'output'], rows, {3})}"
        )
    if m["judgments"]:
        rows = [[j["judge"], j["label"], j["n"]] for j in m["judgments"]]
        parts.append(f"<div><h2>Judge labels</h2>{table(['judge', 'label', 'count'], rows, {2})}</div>")
    lanes = [
        [lane["lane"] or "(none)", lane["agents"], lane["turns"], lane["tokens"], lane["merged"]]
        for lane in m["per_lane"]
    ]
    parts.append(
        f"<div><h2>By lane</h2>{table(['lane', 'agents', 'turns', 'tokens', 'merged'], lanes, {1, 2, 3, 4})}</div>"
    )
    if len(m["per_level"]) > 1:
        cols = ["level", "agents", "turns", "tokens", "merged", "messages", "tasks_done"]
        levels = [[row[c] for c in cols] for row in m["per_level"]]
        parts.append(
            f"<div><h2>By level of the organisation (0 is the top)</h2>{table(cols, levels, set(range(1, 7)))}</div>"
        )
    parts.append("</div><h2>Agents</h2>")
    parts.append(table(
        ["agent", "lane", "harness", "model", "turns", "tokens in", "tokens out", "usd", "merged", "rejected",
         "tasks done", "reviews", "bad approvals", "messages", "status"],
        [[a["name"], a["lane"], a["harness"], a["model"], a["turns"], a["tokens_in"], a["tokens_out"],
          "unknown" if a["usd"] is None else f"~{a['usd']}" if a["usd_estimated"] else a["usd"],
          a["merged"], a["rejected"], a["tasks_done"], a["reviews"], a["bad_approvals"], a["messages"], a["status"]]
         for a in agents],
        set(range(4, 14)),
    ))  # fmt: skip
    return f'<!doctype html><meta charset="utf-8"><title>{html.escape(title)}</title><style>{CSS}</style>{"".join(parts)}'


def write_report(db: DB, out: Path) -> dict:
    """Write metrics.json and report.html into `out` and return the metrics."""
    out.mkdir(parents=True, exist_ok=True)
    m = compute(db)
    (out / "metrics.json").write_text(json.dumps(m, indent=2))
    (out / "report.html").write_text(report_html(m, f"Swarm run: {m['run'] or out.name}"))
    return m
