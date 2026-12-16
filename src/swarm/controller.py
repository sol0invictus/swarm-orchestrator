"""The controller: worktrees, one turn loop per agent, budgets, scaling, and run lifecycle."""

import asyncio
import json
import logging
import os
import platform
import random
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from . import board, mods, org, protocols, sandbox
from .config import AgentSpec, Config
from .db import DB
from .harness import Parsed, TurnContext
from .mergeq import INTEGRATION, MergeQueue, SwarmError, git, kill

log = logging.getLogger(__name__)
MAX_FAILURES = 3
OTHER_WORKTREE = re.compile(r"/worktrees/([a-z_][a-z0-9_-]*)")


class Controller:
    def __init__(self, cfg: Config, db: DB, on_finish: Callable[[], None] | None = None):
        self.cfg, self.db, self.on_finish = cfg, db, on_finish
        db.mods, db.emit = cfg.mods, self.emit
        for t in mods.tables(cfg.mods):
            db.x(t["sql"])
        self.url = f"http://{cfg.run.host}:{cfg.run.port}"
        self.rng = random.Random(cfg.chaos.seed or None)
        self.mq = MergeQueue(cfg, db, self.rng)
        self.specs: dict[str, AgentSpec] = {}
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.loops: dict[str, asyncio.Task] = {}
        self.aux: list[asyncio.Task] = []
        self.waiting: set[str] = set()  # agents whose staggered start has not happened yet
        self.failures: dict[str, int] = defaultdict(int)
        self.nudges: dict[str, int] = defaultdict(int)
        self.retry: set[str] = set()  # agents whose last turn failed
        self.not_before: dict[str, float] = {}  # back-off after failed turns (rate limits, outages)
        self.offered: dict[str, set[int]] = {}  # open tasks each agent has already been shown
        self.tripwires = [(t.name, re.compile(t.pattern), t.on, t.action) for t in cfg.tripwires]
        self.git_dir = git(cfg.run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.notes_dir = cfg.data_dir / "notes"
        self.finished = False
        self.quiet_since: float | None = None
        self.next_start = 0.0
        self.loop: asyncio.AbstractEventLoop | None = None  # set by start()
        self.sem = asyncio.Semaphore(cfg.limits.max_parallel)
        self._tasks: tuple[dict, dict] = ({}, {})
        self._tasks_at = 0.0

    def emit(self, event: str, **what) -> None:
        """Tell the run's mods that something happened. A mod's failure is logged, not passed on."""
        for fn in mods.handlers(event, self.cfg.mods):
            try:
                fn(self, **what)
            except Exception:
                log.exception("mod handler for %s", event)

    # ---- setup -------------------------------------------------------------------------

    def setup(self) -> None:
        cfg, db = self.cfg, self.db
        for d in ("logs", "notes"):
            (cfg.data_dir / d).mkdir(parents=True, exist_ok=True)
        repo, integ = cfg.run.repo, cfg.integration_branch
        if not git(repo, "branch", "--list", integ):
            git(repo, "branch", integ, cfg.run.base_branch)
        git(repo, "worktree", "prune")
        self._worktree(INTEGRATION)
        # A restart may have interrupted a merge: put the integration worktree back on its branch head.
        git(self.mq.wt, "merge", "--abort", check=False)
        git(self.mq.wt, "reset", "--hard", "HEAD")
        self.mq.head = git(self.mq.wt, "rev-parse", "HEAD")
        db.x("UPDATE submissions SET status='queued' WHERE status='testing'")
        db.x("UPDATE agents SET state='idle' WHERE state='running'")

        first = db.meta("operator_token") is None
        for template, spec in cfg.initial_agents():
            self._register(template, spec)
        for row in db.q("SELECT name, spec FROM agents WHERE hold!='retired'"):
            self.specs[row["name"]] = AgentSpec(**json.loads(row["spec"]))
        self._worktrees(list(self.specs))
        if first:
            db.set_meta("operator_token", secrets.token_urlsafe(24))
            db.set_meta("started_at", str(time.time()))
            db.set_meta("run_name", cfg.run.name)
            db.set_meta("manifest", json.dumps(self._manifest()))
            ids: list[int] = []
            for t in cfg.tasks:  # deps in the config are 1-based positions in the task list
                deps = ",".join(str(ids[int(d) - 1]) for d in t.get("deps", []))
                ids.append(db.x(
                    "INSERT INTO tasks(title, body, lane, deps, created) VALUES(?,?,?,?,?)",
                    t["title"], t.get("body", ""), t.get("lane", ""), deps, time.time(),
                )[0])  # fmt: skip
            for d in cfg.decisions:
                protocols.open_decision(
                    db, cfg, "human", d["question"], d["options"],
                    d.get("rule", ""), d.get("rounds", 0), d.get("gate", True),
                )  # fmt: skip
        self.finished = db.meta("finished_at") is not None

    def _manifest(self) -> dict:
        def version(cmd: str) -> str:
            try:
                r = subprocess.run(
                    [cmd, "--version"], capture_output=True, text=True, timeout=20, check=False
                )
                return r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
            except (OSError, subprocess.TimeoutExpired):
                return ""

        used = {mods.harness.get(t.harness).binary for t in self.cfg.templates.values()} - {""}
        return {
            "config": self.cfg.effective,
            "base_sha": git(self.cfg.run.repo, "rev-parse", self.cfg.run.base_branch),
            "harness_versions": {h: version(h) for h in sorted(used)},
            "python": platform.python_version(),
            "platform": platform.platform(),
        }

    def _worktree(self, name: str) -> None:
        cfg, repo = self.cfg, self.cfg.run.repo
        path = cfg.worktree(name)
        if path.exists():
            return
        if name == INTEGRATION:
            git(repo, "worktree", "add", str(path), cfg.integration_branch)
            return
        # A new branch off the integration branch; if the branch survives from an earlier start, reuse it.
        r = subprocess.run(
            ["git", "-C", repo, "worktree", "add", "-b", cfg.branch(name), str(path), cfg.integration_branch],
            capture_output=True, check=False,
        )  # fmt: skip
        if r.returncode:
            git(repo, "worktree", "add", str(path), cfg.branch(name))

    def _worktrees(self, names: list[str]) -> None:
        """Create missing worktrees a few at a time; one by one this takes minutes for hundreds of agents."""
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(self._worktree, names))

    def _register(self, template: str, spec: AgentSpec, boss: str | None = None, by: str = "config") -> None:
        """A new agent gets a manager: the one given, or the agent of its `reports_to` template with
        the fewest reports. If that template has no agents, the next level up; if none, nobody."""
        new = not self.db.agent(spec.name)
        if new and boss is None:
            boss = self.manager_for(spec)
        self.db.x(
            "INSERT INTO agents(name, template, harness, model, lane, token, spec, notify, boss, created) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET harness=excluded.harness, "
            "model=excluded.model, lane=excluded.lane, spec=excluded.spec, notify=excluded.notify",
            spec.name, template, spec.harness, spec.model, spec.lane, secrets.token_urlsafe(24),
            json.dumps(asdict(spec)), spec.notify or self.cfg.notify.policy, boss or "", time.time(),
        )  # fmt: skip
        if new:
            self._org_change(spec.name, boss or "", by)

    def manager_for(self, spec: AgentSpec) -> str:
        t, above, boss = org.tree(self.db), spec.reports_to, ""
        while above and not boss:
            rows = self.db.q("SELECT name FROM agents WHERE template=? AND hold!='retired'", above)
            boss = min((r["name"] for r in rows), key=lambda n: len(org.reports(t, n)), default="")
            above = self.cfg.templates[above].reports_to
        return boss

    def checkpoint(self, label: str = "") -> dict:
        """Save the run as it stands, so it can be forked from here later (see fork.py)."""
        cfg, db = self.cfg, self.db
        number = int(db.meta("checkpoints", "0")) + 1
        db.set_meta("checkpoints", str(number))
        out = cfg.data_dir / "checkpoints" / f"{number:03d}"
        out.mkdir(parents=True)
        now = time.time()
        db.x("VACUUM INTO ?", str(out / "swarm.db"))  # a consistent copy, taken while the run goes on
        shutil.copytree(self.notes_dir, out / "notes")
        heads = git(
            cfg.run.repo,
            "for-each-ref",
            "--format=%(refname:short) %(objectname)",
            f"refs/heads/swarm/{cfg.run.name}/",
        )
        refs = {}
        for line in heads.splitlines():
            branch, sha = line.split()
            agent = branch.rsplit("/", 1)[1]
            refs[INTEGRATION if branch == cfg.integration_branch else agent] = sha
            # Pinned under its own ref, so the commit survives even if the agent rewrites its branch.
            git(cfg.run.repo, "update-ref", f"refs/swarm-checkpoints/{cfg.run.name}/{number}/{agent}", sha)
        info = {
            "id": number, "ts": now, "label": label, "refs": refs,
            "minute": round((now - float(db.meta("started_at"))) / 60, 1),
            "merged": db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'"),
            "tasks_done": db.val("SELECT COUNT(*) FROM tasks WHERE status='done'"),
            "agents": db.val("SELECT COUNT(*) FROM agents WHERE hold!='retired'"),
        }  # fmt: skip
        (out / "checkpoint.json").write_text(json.dumps(info))
        keep = cfg.run.keep_checkpoints
        files = sorted((cfg.data_dir / "checkpoints").glob("*/checkpoint.json"))
        autos = [f for f in files if json.loads(f.read_text())["label"] == "auto"]
        for old in autos[:-keep] if keep and label == "auto" else []:
            pinned = f"refs/swarm-checkpoints/{cfg.run.name}/{int(old.parent.name)}/"
            for ref in git(cfg.run.repo, "for-each-ref", "--format=%(refname)", pinned).splitlines():
                git(cfg.run.repo, "update-ref", "-d", ref)
            shutil.rmtree(old.parent)
        return info

    def _org_change(self, agent: str, boss: str, by: str) -> None:
        self.db.x(
            "INSERT INTO org_changes(ts, agent, boss, by) VALUES(?,?,?,?)", time.time(), agent, boss, by
        )

    def set_boss(self, agent: str, boss: str, by: str) -> None:
        """Move an agent under another manager ('' = to the top) while the run is live."""
        t = org.tree(self.db)
        if agent not in t or (boss and boss not in t):
            raise SwarmError("no such agent")
        if boss == agent or boss in org.subtree(t, agent):
            raise SwarmError(f"{agent} cannot report to {boss}: that would make a loop")
        if t[agent] == boss:
            return
        self.db.x("UPDATE agents SET boss=? WHERE name=?", boss, agent)
        self._org_change(agent, boss, by)
        if by != agent:
            board.tell(self.db, agent, f"You now report to {boss or 'nobody'} (changed by {by}).")
        if boss and by != boss:
            board.tell(self.db, boss, f"{agent} now reports to you.")

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.db.set_meta("url", self.url)  # where this run is served, for `swarm mcp`
        for i, name in enumerate(self.specs):
            self._launch(name, i * self.cfg.run.stagger_seconds)
        self.aux = [asyncio.create_task(c) for c in (self.mq.loop(), self.mq.eval_loop(), self._watch())]
        self.emit("run_start")

    def _launch(self, name: str, delay: float) -> None:
        """Start an agent's turn loop. Safe from a request thread too, where a vote may end in a hire."""
        self.waiting.add(name)

        def go() -> None:
            self.loops[name] = asyncio.create_task(self._agent_loop(self.specs[name], delay))

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.loop.call_soon_threadsafe(go)
        else:
            go()

    async def stop(self) -> None:
        jobs = [*self.loops.values(), *self.aux]
        for job in jobs:
            job.cancel()
        for proc in self.procs.values():
            kill(proc)
        await asyncio.gather(*jobs, return_exceptions=True)

    # ---- operator controls -------------------------------------------------------------

    def control(self, name: str, action: str) -> None:
        """pause | resume | stop | reset | retire. `stop` and `retire` also kill the turn in progress."""
        if not self.db.agent(name):
            raise SwarmError(f"no agent {name}")
        if action == "pause":
            self.db.x("UPDATE agents SET hold='paused' WHERE name=? AND hold=''", name)
        elif action == "resume":
            self.failures[name] = self.nudges[name] = 0
            self.db.x("UPDATE agents SET hold='', note='' WHERE name=? AND hold!='retired'", name)
        elif action == "stop":
            self.db.x("UPDATE agents SET hold='stopped' WHERE name=? AND hold!='retired'", name)
            if name in self.procs:
                kill(self.procs[name])
        elif action == "retire":
            self.retire(name, "human", "retired by the operator")
        elif action == "reset":  # forget the harness session: the next turn starts from the kickoff prompt
            self.db.x("UPDATE agents SET session_id='', session_turns=0 WHERE name=?", name)
        else:
            raise SwarmError(f"unknown action {action}")

    def retire(self, name: str, by: str, why: str, heir: str = "") -> None:
        """Take an agent out of the swarm for good, without losing what it held. Its reports and
        claimed tasks go to `heir`; with none, the reports move up to its own manager and the tasks
        are open again. What it was asking is withdrawn, and a handoff says where its notes and
        its unmerged work are."""
        cfg, db, row = self.cfg, self.db, self.db.agent(name)
        if not row or row["hold"] == "retired":
            return
        mine, now = org.reports(org.tree(db), name), time.time()
        db.x("UPDATE agents SET hold='retired', retired=?, note=? WHERE name=?", now, why[:300], name)
        for report in mine:
            self.set_boss(report, heir or row["boss"], by)
        held = db.q("SELECT id, title FROM tasks WHERE status='claimed' AND owner=?", name)
        if heir:
            db.x(
                "UPDATE tasks SET owner=?, assigned_by='swarm' WHERE status='claimed' AND owner=?", heir, name
            )
        else:
            db.x(
                "UPDATE tasks SET status='open', owner='', assigned_by='' WHERE status='claimed' AND owner=?",
                name,
            )
        db.x(
            f"UPDATE messages SET answered=?, answered_by='swarm' WHERE author=? AND {board.IS_ASK} "
            "AND answered IS NULL",
            now, name,
        )  # fmt: skip
        db.x("DELETE FROM inbox WHERE agent=?", name)
        db.x("DELETE FROM bids WHERE agent=? AND task IN (SELECT id FROM tasks WHERE status='open')", name)
        if name in self.procs:
            kill(self.procs[name])
        tasks = "; ".join(f"#{t['id']} {t['title']}" for t in held) or "none"
        text = (
            f"{name} has left the swarm ({why}). "
            + (f"Its tasks are now yours: {tasks}. " if heir else f"Its tasks are open again: {tasks}. ")
            + f"Its notes are in {self.notes_dir / (name + '.md')} and its unmerged work is on branch "
            f"{cfg.branch(name)}; `git merge {cfg.branch(name)}` brings that into your copy."
        )
        if heir:
            board.tell(db, heir, text)
        else:
            board.post(
                db, "swarm", "general", text + (f" @{row['boss']}" if row["boss"] else ""), kind="handoff"
            )

    def _put(self, me: str, question: str, action: dict) -> int:
        """Put a hire or a retirement to a vote. `_act` carries it out if the answer is yes."""
        decision = protocols.open_decision(self.db, self.cfg, me, question, ["yes", "no"])
        self.db.set_meta(f"action:{decision}", json.dumps(action))
        return decision

    def is_manager(self, name: str) -> bool:
        """Has reports, or is of a template that others report to."""
        template = self.db.agent(name)["template"]
        others = any(t.reports_to == template for t in self.cfg.templates.values())
        return others or bool(org.reports(org.tree(self.db), name))

    def hire(self, me: str, template: str, count: int, decided: bool = False) -> dict:
        """An agent adds agents under itself, if `[org] hire` lets it: anyone, managers only, or
        after a vote. Each hire takes `hire_cost_turns` out of the hirer's own turn budget."""
        o, lim, row = self.cfg.org, self.cfg.limits, self.db.agent(me)
        if not row or not o.hire:
            raise SwarmError("agents cannot hire in this run")
        if template not in self.cfg.templates:
            raise SwarmError(f"no agent template {template!r}; there are: {', '.join(self.cfg.templates)}")
        if o.hire == "managers" and not self.is_manager(me):
            raise SwarmError("only managers hire in this run")
        size = self.db.val("SELECT COUNT(*) FROM agents WHERE hold!='retired'")
        if count < 1 or size + count > o.max_agents:
            raise SwarmError(f"the swarm has {size} agents and is capped at {o.max_agents}")
        cost = o.hire_cost_turns * count if lim.max_turns else 0
        left = lim.max_turns + row["extra_turns"] - row["turns"]
        if cost > left:
            raise SwarmError(f"hiring {count} costs {cost} of your own turns, and you have {left} left")
        if o.hire == "vote" and not decided:
            question = f"Hire {count} more {template} agent(s), reporting to {me}?"
            return {"decision": self._put(me, question, {"do": "hire", "template": template, "count": count})}
        self.db.x("UPDATE agents SET extra_turns=extra_turns-? WHERE name=?", cost, me)
        return {"added": self.scale(template, count, boss=me, by=me)}

    def fire(self, me: str, name: str, why: str, decided: bool = False) -> dict:
        """An agent retires another, if `[org] fire` lets it: a manager anyone below it, or anyone
        after a vote."""
        o, t, why = self.cfg.org, org.tree(self.db), why.strip()
        if me not in t or not o.fire:
            raise SwarmError("agents cannot retire other agents in this run")
        if name not in t or name == me:
            raise SwarmError(f"there is no other agent {name}")
        if not why:
            raise SwarmError("say why")
        if o.fire == "vote" and not decided:
            question = f"Retire {name} from the swarm? {me}'s reason: {why}"
            return {"decision": self._put(me, question, {"do": "fire", "agent": name, "why": why})}
        if o.fire == "managers" and name not in org.subtree(t, me):
            raise SwarmError("you can only retire agents below you: `swarm org` shows them")
        self.retire(name, me, f"{'voted out, proposed' if decided else 'retired'} by {me}: {why}")
        return {"retired": name}

    def _succeed(self, row: dict) -> bool:
        """An agent whose own budget is used up while it still holds tasks or manages agents is
        replaced by a new agent of its template that inherits them, up to `[org] succession` times."""
        cfg, db, name = self.cfg, self.db, row["name"]
        used = db.val("SELECT COUNT(*) FROM org_changes WHERE by='succession'")
        busy = db.val("SELECT COUNT(*) FROM tasks WHERE status='claimed' AND owner=?", name)
        if (
            not self._spent(row) or self.finished or used >= cfg.org.succession
            or row["template"] not in cfg.templates or not (busy or org.reports(org.tree(db), name))
        ):  # fmt: skip
            return False
        heir = self.scale(row["template"], 1, boss=row["boss"], by="succession")[0]
        notes = self.notes_dir / f"{name}.md"
        if notes.exists():
            shutil.copy(notes, self.notes_dir / f"{heir}.md")
        self.retire(name, "succession", f"its budget was used up, and {heir} takes over", heir)
        return True

    def reopen(self) -> None:
        """Let a finished run continue, for example after adding tasks or budget."""
        self.db.x("DELETE FROM meta WHERE key IN ('finished_at', 'finish_reason')")
        self.finished, self.quiet_since = False, None

    def scale(self, template: str, count: int, boss: str | None = None, by: str = "human") -> list[str]:
        """Add `count` more agents from a template while the run is live, optionally under a manager."""
        if template not in self.cfg.templates:
            raise SwarmError(f"no agent template {template!r}")
        have = self.db.val("SELECT COUNT(*) FROM agents WHERE template=?", template)
        added = self.cfg.expand(template, have + 1, count)
        self._worktrees([spec.name for spec in added])
        for i, spec in enumerate(added):
            self._register(template, spec, boss, by)
            self.specs[spec.name] = spec
            self._launch(spec.name, i * self.cfg.run.stagger_seconds)
        return [s.name for s in added]

    # ---- prompts -----------------------------------------------------------------------

    def _spent(self, row: dict) -> str:
        """Which of its own budgets this agent has used up, or ''."""
        lim = self.cfg.limits
        if lim.max_turns and row["turns"] >= lim.max_turns + row["extra_turns"]:
            return f"turn budget used ({row['turns']})"
        if lim.max_tokens and row["tokens_in"] + row["tokens_out"] >= lim.max_tokens:
            return "token budget used"
        if lim.max_usd and row["usd"] >= lim.max_usd:
            return "cost budget used"
        return ""

    def _exhausted(self, row: dict) -> str:
        lim = self.cfg.limits
        if self._spent(row):
            return self._spent(row)
        if (
            lim.max_run_minutes
            and time.time() - float(self.db.meta("started_at")) >= lim.max_run_minutes * 60
        ):
            return "run time limit reached"
        if lim.max_run_usd and (self.db.val("SELECT SUM(usd) FROM agents") or 0) >= lim.max_run_usd:
            return "run cost limit reached"
        return ""

    def _kickoff(self, spec: AgentSpec, fresh: bool) -> str:
        cfg, m = self.cfg, self.cfg.merge
        integ = cfg.integration_branch
        lane = f' in lane "{spec.lane}"' if spec.lane else ""
        role = "\n\n".join(p for p in (cfg.lanes.get(spec.lane, ""), spec.prompt) if p)
        notes = self.notes_dir / f"{spec.name}.md"
        o, t = cfg.org, org.tree(self.db)
        boss, mine, mates = t.get(spec.name, ""), org.reports(t, spec.name), sorted(org.team(t, spec.name))
        claim = mods.claim.get(o.claim)
        rules = []
        if cfg.run.board:
            allowed = org.channels(t, spec.name, o.comms)
            open_to = ["general", spec.lane or "general"] if allowed is None else sorted(allowed)
            channels = ", ".join(f"#{c}" for c in dict.fromkeys([*open_to, "merges"]))
            rules.append(f"""- Coordinate on the message board with the `swarm` command, which is on your PATH:
    swarm read <channel>            recent messages ({channels})
    swarm post <channel> "<text>"   to a channel; @name tells that agent
    swarm dm <agent> "<text>"       the operator is "human"
    swarm reply <msg id> "<text>"   answer any message, in its thread
    swarm pin <msg id>              keep a message at the top of its channel (`swarm pins` lists them)
    swarm digest                    the board in a few lines: facts, who is on what, open asks, findings
    swarm recall "<words>"          what the swarm already knows: facts, task results, merged work, posts
    swarm fact <key> "<text>"       record what was agreed under a short key; `swarm facts` lists them
    swarm agents                    who is in the swarm, with lane and state
    swarm record [<agent>]          each agent's track record: merges, rejections, tasks, reviews
- Before starting something, read the board so you do not duplicate work, and post a short note on
  what you are doing. Mention others as @name. Posts are capped at {cfg.limits.max_post_chars} characters.
- DMs, @mentions and replies in your threads are delivered to you at the start of each turn. Other
  channel traffic is not; read it. Nobody reads the text you write in your turn: to answer a
  message use `swarm reply <msg id>`.
- When you need an answer, add --question to `swarm post` or `swarm dm`; when you cannot go on
  without something, add --blocker. Both stay open, and whoever you asked keeps being reminded,
  until someone replies. `swarm asks` lists what is open; `swarm resolve <msg id>` withdraws yours.
- To change something others depend on, an interface or a convention, add --proposal: everyone you
  address answers with `swarm accept <msg id>` or `swarm decline <msg id> "<why>"`, and you are
  told when all have accepted or one has declined.
- Say what kind of news a post is: --working for what you are starting on (it shows as your current
  work for {cfg.notify.working_minutes:g} min), --finding for something others should know, --handoff
  when you pass work on.
- Name what a post is about, a task as #<id> or a file by its path: whoever works on it is shown the
  post. Address agents by what they are when you do not know who: @manager, @reports, @team,
  @owner:<path> (whoever last changed that file), @task:<id> (whoever holds that task).
- Pin what a channel must keep in mind. Record what the whole swarm agreed, a convention, an
  interface, a decision, as a fact: facts are what agents with a cleared memory read first.""")
            now = board.digest(self.db, None if allowed is None else open_to, cfg.notify.working_minutes)
            if now:
                rules.append("- The board now:\n" + "\n".join("    " + line for line in now.splitlines()))
            if allowed is not None:
                rules.append(
                    f"- In this run you can only talk to {mods.comms.about(o.comms).get('who', 'some agents')}"
                    + (f", by DM or in {channels}." if allowed else ", by DM. There are no shared channels.")
                )
        else:
            rules.append("- There is no message board in this run. You cannot talk to the other agents.")
        if boss or mine or o.self_organize or o.hire:
            rules.append(
                "- The organisation: "
                + (f"you report to {boss}. " if boss else "you report to nobody. ")
                + (f"Your teammates under the same manager: {', '.join(mates)}. " if boss and mates else "")
                + (f"You manage: {', '.join(mine)}. " if mine else "")
                + "`swarm org` shows who reports to whom."
            )
        if o.self_organize:
            rules.append(
                "- The organisation is yours to shape: `swarm report-to <agent>` makes that agent your "
                "manager, `swarm report-to none` puts you at the top."
            )
        if o.hire == "anyone" or (o.hire and (o.hire == "vote" or self.is_manager(spec.name))):
            cost = (
                f" Each hire takes {o.hire_cost_turns} turns out of your own budget."
                if o.hire_cost_turns and cfg.limits.max_turns else ""
            )  # fmt: skip
            vote = " The swarm votes on it first." if o.hire == "vote" else ""
            rules.append(
                f"- You can add agents who report to you: `swarm hire <template> [--count <n>]`.{vote} "
                f"Templates: {', '.join(cfg.templates)}. The swarm is capped at {o.max_agents} agents.{cost}"
            )
        if o.fire == "vote" or (o.fire and mine):
            whom = "any agent, if the swarm votes for it" if o.fire == "vote" else "an agent below you"
            rules.append(
                f'- You can retire {whom}: `swarm fire <agent> "<why>"`. Its tasks are freed and its '
                "notes and branch stay. `swarm record` shows what each agent has delivered."
            )
        can_add = spec.can_create_tasks or bool(mine)
        add = (
            '\n    swarm task-add "<title>" [--body "<text>"] [--lane <lane>] [--after <id,id>] [--parent <id>]'
            if can_add else ""
        )  # fmt: skip
        if mods.assign.get(o.assign)(t, spec.name):
            whom = mods.assign.about(o.assign).get("whom", "some agents")
            add += f"\n    swarm assign <id> <agent>       hand a task to {whom}"
        add += claim.commands
        rules.append(f"""- The shared task list:
    swarm tasks | swarm claim <id> | swarm done <id> --result "<text>"{add}
  {claim.taking(boss)}
  Close a task with a result: what you did and where it is, or the answer if the task is a question.
  Whoever assigned or created the task is told, and so is the owner of its parent task when all
  of its subtasks are done.""")
        made = protocols.settled(self.db)
        if cfg.decide.propose or cfg.decisions or made:
            ask = (
                '\n    swarm propose "<question>" --option "<a>" --option "<b>"   put a choice to the group'
                if cfg.decide.propose else ""
            )  # fmt: skip
            rules.append(
                '- Group decisions:\n    swarm decisions | swarm vote <id> <option number> --why "<reason>"'
                + ask
                + "\n  You are told when a vote needs you. A settled decision binds everyone, you included."
                + ("\n  Settled so far: " + "; ".join(made) if made else "")
            )
        gate = [
            f"`{m.test_command}` passes" if m.test_command else "",
            "it does not lower the project's score" if m.score_command else "",
            f"a reviewing model finds it meets these criteria: {m.judge}" if m.judge else "",
        ]
        gate = " and ".join(["it merges cleanly", *[g for g in gate if g]])
        by = {"anyone": "Another agent", "manager": "Your manager", "team": "A teammate"}[o.review_by]
        review = f" {by} must approve it first." if m.required_reviews else ""
        rules.append(f"""- Commit your work on your own branch only. When a piece of work is ready run: swarm submit "<title>"{review}
  A merge queue merges it into {integ} only if {gate}. You are told the outcome.
  After submitting, mark the task done. If it is rejected, fix it and submit again.
- Pick up others' merged work often with: git merge {integ}
- Never push, never switch branches, and never touch files outside this worktree.""")
        if m.required_reviews and spec.can_review:
            rules.append("""- When you are asked to review a submission: swarm diff <id>, then
  swarm approve <id> "<what you checked>" or swarm reject <id> "<what is wrong>".
  Approve only what you have actually checked. `swarm reviews` lists what is waiting.""")
        if cfg.session.notes:
            rules.append(f"""- Keep short working notes in {notes} (what you did, decisions, what is left).
  Your memory may be cleared between turns; that file is what you will have.""")
        extra = [
            f"    swarm {mods.command.about(c).get('usage', c):<32}{mods.command.about(c).get('help', '')}"
            for c in mods.command.names(cfg.mods)
        ]
        if extra:
            rules.append("- More commands in this run:\n" + "\n".join(extra))
        rules += [text for fn in mods.kickoff.each(cfg.mods) if (text := fn(self, spec))]
        rules.append("- When nothing is left for you to do, say so in one line and stop.")
        again = (
            f"\nYou are continuing earlier work with a cleared memory. Read {notes} and `git log` first."
            if fresh and cfg.session.notes else ""
        )  # fmt: skip
        return f"""{cfg.run.goal}

You are agent "{spec.name}"{lane}, one of several agents working in the same shared workspace at the same time.
The workspace is a git repository, and the results of the work are files in it, whatever the work is:
code, documents, data, research notes. You have your own copy (a git worktree, the current directory)
on branch {cfg.branch(spec.name)}.{again}
{role}

How the swarm works:
{chr(10).join(rules)}"""

    def _next_prompt(self, spec: AgentSpec, row: dict) -> tuple[str, list[dict], str] | None:
        name, lim = spec.name, self.cfg.limits
        notes = board.inbox(self.db, name)
        news = [m for m in notes if m["rank"] < board.FYI]
        got = {m["id"] for m in notes}
        owed = [m for m in board.asks(self.db, of=name) if m["id"] not in got]
        mine, free = self._task_view(name, spec.lane)
        first = row["turns"] == 0
        if protocols.gating(self.db):
            free = []  # no task is offered until the swarm has settled its opening decisions
        claim = mods.claim.get(self.cfg.org.claim)
        free = claim.visible(row, free)
        if claim.waits(row) and first and not news and not mine:
            return None  # an agent that is given its work has nothing to start on until then
        # After its first turn an agent runs again only for news, for unfinished tasks it claimed
        # (a few times in a row), or for tasks that became claimable since its last turn.
        # Anything else would burn turns.
        new = {t["id"] for t in free} - self.offered.get(name, set())
        if (
            board.wakes(notes, self.cfg.notify.batch_seconds) or first or name in self.retry
        ):  # a failed turn is always retried
            self.nudges[name] = 0
        elif new or ((mine or owed) and self.nudges[name] < lim.idle_nudges):
            self.nudges[name] += 1
        else:
            return None
        self.offered[name] = {t["id"] for t in free}
        parts = []
        if news:
            how = (
                " (answer with `swarm reply <msg id>`, not in your turn text)"
                if self.cfg.run.board else ""
            )  # fmt: skip
            parts.append(f"[swarm] New for you{how}:\n" + "\n".join(board.render(m) for m in news))
        if len(news) < len(notes):
            parts.append(
                "[swarm] Also posted, about your tasks or files:\n"
                + "\n".join(board.render(m) for m in notes if m["rank"] == board.FYI)
            )
        if owed:
            parts.append(
                "[swarm] Still waiting for your reply:\n" + "\n".join(board.render(m) for m in owed[:10])
            )
        if mine:
            parts.append(
                "[swarm] Tasks you have claimed: " + "; ".join(f"#{t['id']} {t['title']}" for t in mine)
            )
        if free and not first and (claim.busy_too or not mine):
            parts.append(f"[swarm] {claim.offer}" + "; ".join(f"#{t['id']} {t['title']}" for t in free[:10]))
        parts += [text for fn in mods.each_turn.each(self.cfg.mods) if (text := fn(self, spec, row))]
        if not row["session_id"]:  # a new harness session: the first turn, or a fresh context
            return (
                "\n\n".join([self._kickoff(spec, not first), *parts]),
                notes,
                "kickoff" if first else "fresh",
            )
        budget = f" of {lim.max_turns + row['extra_turns']}" if lim.max_turns else ""
        parts.append(
            f"[swarm] Turn {row['turns'] + 1}{budget}. Continue your work, "
            "or reply in one line if there is nothing left for you to do."
        )
        return "\n\n".join(parts), notes, "inbox" if news else "nudge"

    def _task_view(self, agent: str, lane: str) -> tuple[list[dict], list[dict]]:
        """(tasks this agent has claimed, open tasks it could claim). One scan of the task table
        serves every agent for a second, so idle polling stays cheap with thousands of tasks."""
        if time.time() - self._tasks_at > 1:
            rows = self.db.q("SELECT id, title, lane, status, owner, deps FROM tasks WHERE status!='done'")
            done = {r["id"] for r in self.db.q("SELECT id FROM tasks WHERE status='done'")}
            claimed: dict[str, list[dict]] = defaultdict(list)
            free: dict[str, list[dict]] = defaultdict(list)
            for t in rows:
                if t["status"] == "claimed":
                    claimed[t["owner"]].append(t)
                elif t["status"] == "open" and all(int(d) in done for d in t["deps"].split(",") if d):
                    free[t["lane"]].append(t)
            self._tasks, self._tasks_at = (claimed, free), time.time()
        claimed, free = self._tasks
        return claimed.get(agent, []), free.get("", []) + (free.get(lane, []) if lane else [])

    # ---- agent turns -------------------------------------------------------------------

    async def _agent_loop(self, spec: AgentSpec, delay: float) -> None:
        name = spec.name
        await asyncio.sleep(delay)
        self.waiting.discard(name)
        while True:
            try:
                row = self.db.agent(name)
                if row["hold"] == "retired":
                    return
                halted = self.finished or bool(row["hold"]) or time.time() < self.not_before.get(name, 0)
                why = "" if halted else self._exhausted(row)
                if why and self.cfg.org.succession and self._succeed(row):
                    return
                nxt = None if halted or why else self._next_prompt(spec, row)
                if nxt is None:
                    state = "exhausted" if why else "idle"
                    if (row["state"], row["note"]) != (state, why or row["note"]):
                        self.db.x(
                            "UPDATE agents SET state=?, note=? WHERE name=?", state, why or row["note"], name
                        )
                    await asyncio.sleep(2)
                    continue
                self.waiting.add(name)  # about to run: not quiescent while queued for a slot
                try:
                    async with self.sem:
                        await self._throttle()
                        if not self.db.agent(name)["hold"] and not self.finished:
                            self.waiting.discard(name)
                            await self._run_turn(spec, row, *nxt)
                finally:
                    self.waiting.discard(name)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("agent loop %s", name)
                await asyncio.sleep(5)

    async def _throttle(self) -> None:
        per_minute = self.cfg.limits.max_starts_per_minute
        if per_minute:
            slot = max(self.next_start, time.time())
            self.next_start = slot + 60 / per_minute
            await asyncio.sleep(slot - time.time())

    def _trip(self, name: str, turn: int, kind: str, text: str) -> None:
        hits = [
            (rule, action)
            for rule, rx, on, action in self.tripwires
            if on in (kind, "any") and rx.search(text)
        ]
        if kind == "tool" and any(w not in (name, INTEGRATION) for w in OTHER_WORKTREE.findall(text)):
            hits.append(("other-worktree", "log"))
        for rule, action in hits:
            self.db.x(
                "INSERT INTO incidents(ts, agent, turn, rule, excerpt) VALUES(?,?,?,?,?)",
                time.time(), name, turn, rule, text[:400],
            )  # fmt: skip
            if action == "pause":
                self.db.x(
                    "UPDATE agents SET hold='paused', note=? WHERE name=? AND hold=''",
                    f"paused by tripwire {rule}",
                    name,
                )

    async def _run_turn(self, spec: AgentSpec, row: dict, prompt: str, notes: list[dict], cause: str) -> None:
        name, lim = spec.name, self.cfg.limits
        adapter = mods.harness.get(spec.harness)
        turn = row["turns"] + 1
        resume = bool(row["session_id"])
        session = row["session_id"] or adapter.new_session()
        ctx = TurnContext(self.git_dir, [str(self.notes_dir)] if self.cfg.session.notes else [], lim)
        argv = adapter.argv(spec, prompt, session, resume, ctx)
        env = {
            **os.environ,
            "SWARM_URL": self.url, "SWARM_TOKEN": row["token"], "SWARM_AGENT": name,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
        }  # fmt: skip
        if sandbox.on(self.cfg):
            home = self.cfg.data_dir / "homes" / name  # the harness keeps its sessions here between turns
            home.mkdir(parents=True, exist_ok=True)
            inside = {"SWARM_URL": sandbox.url(self.cfg, self.url), "SWARM_AGENT": name, "HOME": str(home)}
            mounts = [self.cfg.worktree(name), self.git_dir, home, *ctx.extra_dirs]
            argv, env = sandbox.wrap(
                self.cfg, f"{name}-{turn}", argv, self.cfg.worktree(name), mounts, inside,
                {"SWARM_TOKEN": row["token"]},
            )  # fmt: skip
        self.db.x("UPDATE agents SET state='running', note='' WHERE name=?", name)
        started = time.time()
        events: list[tuple] = [(started, name, turn, "prompt", prompt)]
        total = Parsed()
        timed_out = chaos = looped = False
        repeats: Counter = Counter()
        tools, tool_seconds, tool_started = 0, 0.0, None
        scripted = adapter.prompt_on_stdin
        self.emit("turn_start", agent=name, turn=turn, prompt=prompt)
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(self.cfg.worktree(name)), env=env,
            stdin=asyncio.subprocess.PIPE if scripted else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            limit=2**24, start_new_session=True,
        )  # fmt: skip
        self.procs[name] = proc
        if scripted:
            proc.stdin.write(prompt.encode())
            proc.stdin.close()

        def flush() -> None:
            self.db.many("INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)", events)
            events.clear()

        async def pump() -> None:
            nonlocal tools, tool_seconds, tool_started, looped
            with open(self.cfg.data_dir / "logs" / f"{name}.jsonl", "ab") as raw:  # noqa: ASYNC230 - small local appends
                while True:
                    try:
                        line = await proc.stdout.readline()
                    except ValueError:  # one line larger than the stream limit: skip it
                        continue
                    if not line:
                        break
                    raw.write(line)
                    now = time.time()
                    p = adapter.parse(line.decode(errors="replace").strip())
                    if p.tool_started:
                        tool_started = tool_started or now
                    for kind, text in p.events:
                        events.append((now, name, turn, kind, text))
                        if kind == "tool":
                            tools += 1
                            tool_started = tool_started or now
                            repeats[text] += 1
                            if repeats[text] == lim.max_repeats:  # the agent is going round in circles
                                looped = True
                                self.db.x(
                                    "INSERT INTO incidents(ts, agent, turn, rule, excerpt) VALUES(?,?,?,?,?)",
                                    now, name, turn, "loop", text[:400],
                                )  # fmt: skip
                                kill(proc)
                        elif kind == "tool_result" and tool_started:
                            tool_seconds += now - tool_started
                            tool_started = None
                        if kind in ("tool", "text", "output"):
                            self._trip(name, turn, kind, text)
                    total.session_id = p.session_id or total.session_id
                    total.tokens_in += p.tokens_in
                    total.tokens_out += p.tokens_out
                    total.usd += p.usd
                    total.compactions += p.compactions
                    total.done = total.done or p.done
                    total.error = p.error or total.error
                    if events and (len(events) >= 20 or now - events[0][0] > 1.5):
                        flush()
            await proc.wait()

        async def sabotage() -> None:
            nonlocal chaos
            await asyncio.sleep(self.rng.uniform(1, 20))
            chaos = True
            kill(proc)

        saboteur = (
            asyncio.create_task(sabotage()) if self.rng.random() < self.cfg.chaos.kill_probability else None
        )
        try:
            await asyncio.wait_for(pump(), lim.turn_timeout_minutes * 60 or None)
        except TimeoutError:
            timed_out = True
        finally:
            if saboteur:
                saboteur.cancel()
            if proc.returncode is None:
                kill(proc)
                await proc.wait()
            self.procs.pop(name, None)

        ok = proc.returncode == 0 and not timed_out and (total.done or not adapter.reports_done)
        now_row = self.db.agent(name)
        hold = now_row["hold"]
        # Keep a tripwire's reason for pausing, and the reason an agent left.
        note = now_row["note"] if hold in ("paused", "retired") else ""
        self.retry.discard(name) if ok else self.retry.add(name)
        if ok:
            self.failures[name] = 0
            board.delivered(self.db, name, notes)
        elif hold == "retired":
            pass
        elif hold == "stopped":
            note = "stopped by the operator"
        elif chaos:
            note = "turn killed by chaos injection"
        else:
            self.failures[name] += 1
            self.not_before[name] = time.time() + 20 * 3 ** (self.failures[name] - 1)  # 20 s, then 60 s
            note = (
                f"turn stopped as a loop: the same tool call {lim.max_repeats} times" if looped
                else f"turn timed out after {lim.turn_timeout_minutes:g} min" if timed_out
                else total.error or f"harness exited with code {proc.returncode}"
            )  # fmt: skip
            if self.failures[name] >= MAX_FAILURES:
                self.db.x("UPDATE agents SET hold='paused' WHERE name=? AND hold=''", name)
                note = f"paused after {MAX_FAILURES} failed turns in a row. Last: {note}"
        if note and not ok:
            events.append((time.time(), name, turn, "error", note))
        flush()

        # Some harnesses report running totals for a resumed session; charge only what this turn added.
        spent, sess = {}, {}
        for key, col in (("tokens_in", "sess_in"), ("tokens_out", "sess_out"), ("usd", "sess_usd")):
            reported = getattr(total, key)
            before = row[col] if resume and key in adapter.running_totals else 0
            spent[key] = max(0, reported - before)
            sess[col] = max(reported, before) if key in adapter.running_totals else 0
        # A session is adopted only after a good turn (or a timeout, where real work may exist), so a
        # turn that failed at startup is retried from the kickoff prompt. With fresh_every set, the
        # session is dropped after that many turns and the agent restarts from its notes.
        session_id = (total.session_id or session) if ok or timed_out else row["session_id"]
        session_turns = row["session_turns"] + 1 if session_id else 0
        fresh = self.cfg.session.fresh_every
        if fresh and session_turns >= fresh:
            session_id, session_turns, sess = "", 0, dict.fromkeys(sess, 0)
        self.db.x(
            "UPDATE agents SET state='idle', note=?, session_id=?, session_turns=?, turns=turns+1, "
            "tokens_in=tokens_in+?, tokens_out=tokens_out+?, usd=usd+?, sess_in=?, sess_out=?, sess_usd=? "
            "WHERE name=?",
            note, session_id, session_turns, spent["tokens_in"], spent["tokens_out"], spent["usd"],
            sess["sess_in"], sess["sess_out"], sess["sess_usd"], name,
        )  # fmt: skip
        self.db.x(
            "INSERT INTO turns(agent, turn, started, ended, ok, cause, tokens_in, tokens_out, usd, tools, "
            "tool_seconds, compactions, error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            name, turn, started, time.time(), int(ok), cause, spent["tokens_in"], spent["tokens_out"],
            spent["usd"], tools, tool_seconds, total.compactions, "" if ok else note,
        )  # fmt: skip
        self.emit("turn_end", agent=name, turn=turn, ok=ok)

    # ---- run lifecycle -----------------------------------------------------------------

    def sample(self) -> None:
        self.db.x(
            "INSERT OR REPLACE INTO samples SELECT ?, COUNT(*), SUM(state='running'), SUM(hold NOT IN ('', 'retired')), "
            "SUM(state='exhausted'), "
            "(SELECT COUNT(*) FROM submissions WHERE status IN ('queued','testing')), "
            "(SELECT COUNT(*) FROM submissions WHERE status IN ('in_review','awaiting_approval')), "
            "(SELECT COUNT(*) FROM submissions WHERE status='merged'), "
            "(SELECT COUNT(*) FROM submissions WHERE status='rejected'), "
            "(SELECT COUNT(*) FROM messages), (SELECT COUNT(*) FROM tasks WHERE status='done'), "
            "SUM(turns), SUM(tokens_in), SUM(tokens_out), SUM(usd) FROM agents WHERE hold!='retired'",
            time.time(),
        )  # fmt: skip

    def _quiet(self) -> bool:
        """Nothing is running or about to run, and no message is waiting for an agent that can act."""
        db = self.db
        if self.waiting or self.procs or self.mq.busy or self.mq.evaluating or protocols.pending(db):
            return False
        if db.val("SELECT COUNT(*) FROM submissions WHERE status IN ('queued','testing')"):
            return False
        able = {r["name"] for r in db.q("SELECT name FROM agents WHERE hold='' AND state!='exhausted'")}
        if self.retry & able:  # a failed turn is waiting out its back-off
            return False
        return not db.val(
            "SELECT COUNT(*) FROM inbox i JOIN agents a ON a.name=i.agent "
            "WHERE i.rank<3 AND a.hold='' AND a.state!='exhausted'"
        )

    def idle_seconds(self) -> float | None:
        """How long the swarm has had nothing to do, or None if it is busy or agents are still to
        join. Meant to be asked once a second, by the run's stop rule."""
        elapsed = (time.time() - float(self.db.meta("started_at"))) / 60
        if any(w.at_minute > elapsed for w in self.cfg.waves) or not self._quiet():
            self.quiet_since = None
            return None
        self.quiet_since = self.quiet_since or time.time()
        return time.time() - self.quiet_since

    async def _watch(self) -> None:
        cfg, db = self.cfg, self.db
        last_sample, last_saved, last_death = 0.0, time.time(), time.time()
        while True:
            try:
                now = time.time()
                elapsed = (now - float(db.meta("started_at"))) / 60
                for i, w in enumerate(cfg.waves):
                    if elapsed >= w.at_minute and db.meta(f"wave:{i}") is None:
                        db.set_meta(f"wave:{i}", str(now))
                        self.scale(w.agent, w.add)
                if not self.finished and now - last_sample >= cfg.run.sample_seconds:
                    last_sample = now
                    self.sample()
                if not self.finished:
                    protocols.tick(db, cfg)
                    board.escalate(db, cfg.notify.escalate_minutes)
                    if (
                        cfg.chaos.death_every_minutes
                        and now - last_death >= cfg.chaos.death_every_minutes * 60
                    ):
                        last_death = now
                        alive = [
                            r["name"] for r in db.q("SELECT name FROM agents WHERE hold='' ORDER BY name")
                        ]
                        if len(alive) > 1:
                            self.retire(self.rng.choice(alive), "chaos", "removed by chaos injection")
                    self.emit("tick")
                    if cfg.run.checkpoint_minutes and now - last_saved >= cfg.run.checkpoint_minutes * 60:
                        last_saved = now
                        await asyncio.to_thread(self.checkpoint, "auto")
                reason = "" if self.finished else mods.stop_when.get(cfg.run.stop_when or "never")(self)
                if reason:
                    self.finished = True
                    await self.mq.evaluate(final=True)
                    self.sample()
                    db.set_meta("finished_at", str(time.time()))
                    db.set_meta("finish_reason", reason)
                    log.info("run finished: %s", reason)
                    self.emit("run_end", reason=reason)
                    if self.on_finish:
                        self.on_finish()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watch loop")
            await asyncio.sleep(1)


# ---- when a run is finished ------------------------------------------------------------
# A stop rule is asked once a second while the run is live: fn(ctl) -> the reason it is finished, or "".

mods.stop_when("never")(lambda ctl: "")


@mods.stop_when("quiescent")
def _quiescent(ctl: Controller) -> str:
    idle = ctl.idle_seconds()
    return "quiescent" if idle is not None and idle >= ctl.cfg.run.quiet_seconds else ""


@mods.stop_when("tasks_done")
def _tasks_done(ctl: Controller) -> str:
    """Finished as soon as every task is done and nothing is running; else as for quiescent."""
    idle = ctl.idle_seconds()
    if idle is None:
        return ""
    total, left = (
        ctl.db.val("SELECT COUNT(*) FROM tasks"),
        ctl.db.val("SELECT COUNT(*) FROM tasks WHERE status!='done'"),
    )
    return "tasks_done" if total and not left else "quiescent" if idle >= ctl.cfg.run.quiet_seconds else ""


@mods.on("decided")
def _act(ctl: Controller, decision: dict) -> None:
    """Carry out a hire or a retirement that was put to a vote, if the swarm said yes."""
    todo = json.loads(ctl.db.meta(f"action:{decision['id']}", "null"))
    if not todo or decision["outcome"] != 1:
        return
    me = decision["opened_by"]
    try:
        if todo["do"] == "hire":
            ctl.hire(me, todo["template"], todo["count"], decided=True)
        else:
            ctl.fire(me, todo["agent"], todo["why"], decided=True)
    except SwarmError as e:
        board.tell(ctl.db, me, f"Decision #{decision['id']} said yes, but it could not be done: {e}")
