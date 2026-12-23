"""The operator's HTTP API: run state, overview, project, replay, report, scaling and agent controls."""

import json
import time
from dataclasses import asdict
from types import SimpleNamespace

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse

from . import fork, live, metrics, mods, org, runend
from .errors import SwarmError
from .mergeq import git


def routes(app: FastAPI, ctx: SimpleNamespace) -> None:
    cfg, db, ctl, who, operator, mq, links = (
        ctx.cfg,
        ctx.db,
        ctx.ctl,
        ctx.who,
        ctx.operator,
        ctx.mq,
        ctx.links,
    )

    # ---- operator ----------------------------------------------------------------------

    @app.get("/api/state")
    def state(_: str = Depends(operator)):
        rows = db.q("SELECT * FROM agents WHERE hold!='retired' ORDER BY name")
        for a in rows:
            del a["token"], a["spec"]
        last = {
            r["channel"]: r["last"]
            for r in db.q("SELECT channel, MAX(id) AS last FROM messages GROUP BY channel")
        }
        lanes = db.q("SELECT DISTINCT lane FROM agents WHERE lane!=''")
        names = ["general", *cfg.lanes, *(r["lane"] for r in lanes), "merges"]
        names += sorted(n for n in last if not n.startswith("dm:")) + sorted(
            n for n in last if n.startswith("dm:")
        )
        return {
            "run": {
                **asdict(cfg.run),
                "integration_branch": cfg.integration_branch,
                "head": mq.head[:10],
                "started_at": float(db.meta("started_at")),
                "finished_at": float(db.meta("finished_at", "0")),
                "finish_reason": db.meta("finish_reason", ""),
                "code_version": db.meta("code_version", ""),
                "templates": list(cfg.templates),
            },
            "limits": asdict(cfg.limits),
            "merge": asdict(cfg.merge),
            "panels": panels(""),
            "agents": rows,
            "departed": db.q(
                "SELECT name, lane, boss, turns, tokens_in, tokens_out, usd, retired, note FROM agents "
                "WHERE hold='retired' ORDER BY retired, name"
            ),
            "totals": db.totals(),
            "channels": [{"name": n, "last": last.get(n, 0)} for n in dict.fromkeys(names)],
            "tasks": db.q("SELECT * FROM tasks ORDER BY id DESC LIMIT 200"),
            "task_counts": {
                r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")
            },
            "submissions": db.q(
                "SELECT s.*, (SELECT COUNT(*) FROM reviews r WHERE r.sub=s.id AND r.verdict='approve') AS approvals "
                "FROM submissions s ORDER BY id DESC LIMIT 100"
            ),
            "sub_counts": {
                r["status"]: r["n"]
                for r in db.q("SELECT status, COUNT(*) AS n FROM submissions GROUP BY status")
            },
            "incidents": db.q("SELECT * FROM incidents ORDER BY id DESC LIMIT 100"),
            "incident_count": db.val("SELECT COUNT(*) FROM incidents"),
            "idle_with_work": ctl.idle_with_work(),
            "pending": [asdict(b) for b in runend.pending(ctl)],  # what the run waits on, and who
            "eval": db.one(
                "SELECT score, sha, ts FROM evals WHERE score IS NOT NULL ORDER BY id DESC LIMIT 1"
            ),
        }

    @app.post("/api/set")
    def set_limit(body: dict = Body(...), _: str = Depends(operator)):
        key, was, now = live.live_set(cfg, str(body.get("setting", "")))
        db.x(
            "INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)",
            time.time(), "human", 0, "setting", json.dumps({key: [was, now]}),
        )  # fmt: skip
        ctl.emit("setting", key=key, was=was, now=now)
        return {"key": key, "was": was, "now": now}

    app.state.links = links  # `swarm serve` prints the first one-time link before it serves

    @app.post("/api/link")
    def link(_: str = Depends(operator)):
        return {"code": links.make()}

    @app.post("/api/exchange")
    def exchange(body: dict = Body(...)):
        if not links.take(str(body.get("code", ""))):
            raise HTTPException(401, "this link was used or has expired")
        return {"token": db.operator_token()}

    @app.get("/api/series")
    def series(_: str = Depends(operator)):
        return {
            "samples": db.q("SELECT * FROM samples ORDER BY ts"),
            "evals": db.q("SELECT ts, score, merged FROM evals WHERE score IS NOT NULL ORDER BY id"),
        }

    @app.get("/api/overview")
    def overview(_: str = Depends(operator)):
        """Aggregates for the dashboard's overview: per-lane totals, who talks where, and recent activity."""
        feed = db.q(
            "SELECT finished AS ts, status AS kind, agent, title || CASE WHEN reason!='' THEN ' (' || reason || ')' ELSE '' END AS text "
            "FROM submissions WHERE status IN ('merged','rejected') "
            "UNION ALL SELECT ts, 'incident', agent, rule || ': ' || substr(excerpt, 1, 120) FROM incidents "
            "UNION ALL SELECT done, 'task done', owner, title FROM tasks WHERE status='done' "
            "UNION ALL SELECT ended, 'failed turn', agent, substr(error, 1, 140) FROM turns WHERE ok=0 "
            "UNION ALL SELECT ts, 'eval', '', 'score ' || round(score, 3) || ' after ' || merged || ' merges' FROM evals WHERE score IS NOT NULL "
            "ORDER BY ts DESC LIMIT 60"
        )
        return {
            "lanes": db.q(
                "SELECT a.lane, SUM(a.hold!='retired') AS agents, SUM(a.state='running' AND a.hold!='retired') AS running, SUM(a.turns) AS turns, "
                "SUM(a.tokens_in + a.tokens_out) AS tokens, "
                "(SELECT COUNT(*) FROM submissions s JOIN agents b ON b.name=s.agent WHERE b.lane=a.lane AND s.status='merged') AS merged, "
                "(SELECT COUNT(*) FROM submissions s JOIN agents b ON b.name=s.agent WHERE b.lane=a.lane AND s.status='rejected') AS rejected, "
                "(SELECT COUNT(*) FROM tasks t WHERE t.lane=a.lane) AS tasks, "
                "(SELECT COUNT(*) FROM tasks t WHERE t.lane=a.lane AND t.status='done') AS tasks_done "
                "FROM agents a GROUP BY a.lane ORDER BY a.lane"
            ),
            "matrix": db.q(
                "SELECT a.lane AS src, m.channel AS dst, COUNT(*) AS n FROM messages m JOIN agents a ON a.name=m.author "
                "WHERE m.channel NOT LIKE 'dm:%' GROUP BY a.lane, m.channel"
            ),
            "causes": db.q(
                "SELECT cause, COUNT(*) AS turns, SUM(tokens_in + tokens_out) AS tokens, SUM(ended - started) AS seconds, "
                "SUM(ok=0) AS failed FROM turns GROUP BY cause ORDER BY turns DESC"
            ),
            "comms": db.one(
                "SELECT COUNT(*) AS posts, SUM(thread IS NOT NULL) AS replies, SUM(body LIKE '%@%') AS mentions, "
                "SUM(channel LIKE 'dm:%') AS dms FROM messages WHERE author NOT IN ('human', 'merge-bot')"
            ),
            "rejections": db.q(
                "SELECT reason, COUNT(*) AS n FROM submissions WHERE status='rejected' GROUP BY reason ORDER BY n DESC"
            ),
            "leaders": db.q(
                "SELECT agent, COUNT(*) AS merged FROM submissions WHERE status='merged' GROUP BY agent ORDER BY merged DESC, agent LIMIT 8"
            ),
            "joined": db.q("SELECT lane, created FROM agents WHERE hold!='retired' ORDER BY created"),
            "feed": feed,
        }

    tree_cache: dict = {}  # integration head -> the files in it; rebuilt only when a merge moves the head

    def tree() -> dict:
        head, repo = mq.head, cfg.run.repo
        if tree_cache.get("head") != head:
            lines = {}
            for row in git(repo, "grep", "-I", "-c", "", head, check=False).splitlines():
                path, _, n = row.partition(":")[2].rpartition(":")
                lines[path] = int(n)
            paths = git(repo, "ls-tree", "-r", "--name-only", head).splitlines()
            base = cfg.run.base_branch
            tree_cache.update(
                head=head,
                files=[{"path": f, "lines": lines.get(f, 0)} for f in paths],
                commits=int(git(repo, "rev-list", "--count", f"{base}..{head}", check=False) or 0),
                stat=git(repo, "diff", "--shortstat", f"{base}...{head}", check=False),
            )
        return tree_cache

    @app.get("/api/project")
    def project(_: str = Depends(operator)):
        """What the swarm is building: the goal, the files on the integration branch, and the merges that made them."""
        t = tree()
        return {
            "goal": cfg.run.goal,
            "repo": str(cfg.run.repo),
            "base": cfg.run.base_branch,
            "branch": cfg.integration_branch,
            "head": t["head"],
            "commits": t["commits"],
            "stat": t["stat"],
            "files": t["files"],
            "merges": db.q(
                "SELECT s.id, s.agent, a.lane, s.title, s.files, s.finished FROM submissions s "
                "LEFT JOIN agents a ON a.name=s.agent WHERE s.status='merged' ORDER BY s.finished"
            ),
            "conflicts": db.q("SELECT detail FROM submissions WHERE status='rejected' AND reason='conflict'"),
        }

    @app.get("/api/project/file", response_class=PlainTextResponse)
    def project_file(path: str, _: str = Depends(operator)):
        if not any(f["path"] == path for f in tree()["files"]):
            raise HTTPException(404, "no such file on the integration branch")
        try:
            return git(cfg.run.repo, "show", f"{mq.head}:{path}")[:200_000]
        except UnicodeDecodeError:
            return "(not a text file)"

    @app.get("/api/replay")
    def replay(_: str = Depends(operator)):
        """Everything that has a timestamp, so the dashboard can redraw the swarm as it was at any moment."""
        posts = db.q(
            "SELECT ts, author, channel, substr(body, 1, 140) AS text FROM messages "
            "WHERE author NOT IN ('human', 'merge-bot', 'swarm') ORDER BY ts"
        )
        finished = float(db.meta("finished_at", "0"))
        return {
            "t0": float(db.meta("started_at")),
            "t1": finished or time.time(),
            "finished": bool(finished),
            "agents": db.q("SELECT name, lane, boss, also, created FROM agents WHERE hold!='retired'"),
            "turns": db.q(
                "SELECT agent, turn, started, ended, ok, cause, tokens_in + tokens_out AS tokens FROM turns ORDER BY started"
            ),
            "posts": posts,
            "links": org.links(db),
            "subs": db.q(
                "SELECT id, agent, ts, finished, status, reason, title FROM submissions ORDER BY ts"
            ),
            "tasks": db.q("SELECT id, title, lane, owner, claimed, done FROM tasks ORDER BY id"),
            "evals": db.q("SELECT ts, score FROM evals WHERE score IS NOT NULL ORDER BY ts"),
            "incidents": db.q("SELECT ts, agent, rule FROM incidents ORDER BY ts"),
        }

    @app.get("/api/report", response_class=HTMLResponse)
    def report(_: str = Depends(operator)):
        return metrics.report_html(metrics.compute(db), f"Swarm run: {cfg.run.name}")

    @app.get("/api/metrics")
    def run_metrics(_: str = Depends(operator)):
        return metrics.compute(db)

    @app.get("/api/checkpoints")
    def checkpoints(_: str = Depends(operator)):
        return fork.checkpoints(cfg.data_dir)

    @app.post("/api/checkpoints")
    def checkpoint(body: dict = Body(default={}), _: str = Depends(operator)):
        return ctl.checkpoint(str(body.get("label") or "manual"))

    @app.post("/api/run/reopen")
    async def reopen(_: str = Depends(operator)):
        ctl.reopen()
        return {"ok": True}

    @app.post("/api/scale")
    async def scale(body: dict = Body(...), _: str = Depends(operator)):
        return {"added": ctl.scale(body["template"], int(body["count"]), body.get("boss"))}

    @app.post("/api/agents/{name}/grant")
    def grant(name: str, body: dict = Body(...), _: str = Depends(operator)):
        db.x(
            "UPDATE agents SET extra_turns=extra_turns+? WHERE name=? OR ?='all'",
            int(body["turns"]),
            name,
            name,
        )
        return {"ok": True}

    @app.post("/api/agents/{name}/{action}")
    async def control(name: str, action: str, _: str = Depends(operator)):
        for target in list(ctl.specs) if name == "all" else [name]:
            ctl.control(target, action)
        return {"ok": True}

    @app.get("/api/agents/{name}/events")
    def events(name: str, after: int = 0, _: str = Depends(operator)):
        if after:
            return db.q("SELECT * FROM events WHERE agent=? AND id>? ORDER BY id LIMIT 500", name, after)
        return db.q("SELECT * FROM events WHERE agent=? ORDER BY id DESC LIMIT 300", name)[::-1]

    @app.get("/api/agents/{name}/spec")
    def spec(name: str, _: str = Depends(operator)):
        row = db.agent(name)
        if not row:
            raise HTTPException(404)
        return json.loads(row["spec"])

    # ---- mods --------------------------------------------------------------------------

    @app.get("/api/mods")
    def mods_of_run(_: str = Depends(operator)):
        specs = json.loads(db.meta("manifest", "{}")).get("config", {}).get("run", {}).get("mods", [])
        return {"text": mods.describe(cfg.mods), "mods": specs}

    @app.post("/api/commands/{name}")
    def command(name: str, body: dict = Body(default={}), me=Depends(who)):
        """An agent command that a mod provides: `swarm <name> <args>`."""
        if name not in mods.command.names(cfg.mods) or (
            mods.command.about(name).get("operator") and not me.operator
        ):
            raise SwarmError(f"there is no `swarm {name}` in this run; `swarm --help` lists the commands")
        return {
            "text": str(mods.command.get(name)(ctl, me.name, [str(a) for a in body.get("args", [])]) or "")
        }

    @app.get("/api/commands")
    def commands(_: str = Depends(operator)):
        return [
            {
                "name": n,
                "usage": a.get("usage", n),
                "help": a.get("help", ""),
                "operator": bool(a.get("operator")),
            }
            for n in mods.command.names(cfg.mods)
            for a in [mods.command.about(n)]
        ]

    @app.get("/api/panels")
    def panels(_: str = Depends(operator)):
        return [{"id": n, "title": mods.panel.about(n).get("title", n)} for n in mods.panel.names(cfg.mods)]

    @app.get("/api/panels/{name}", response_class=HTMLResponse)
    def panel(name: str, _: str = Depends(operator)):
        if name not in mods.panel.names(cfg.mods):
            raise HTTPException(404)
        return str(mods.panel.get(name)(ctl))
