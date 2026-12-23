"""Agents in the run: registering, the org chart, hiring, firing, succession and budgets."""

import json
import logging
import shutil
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from . import board, change, family, mods, org, protocols
from .config import AgentSpec
from .db import LOGS
from .errors import SwarmError
from .mergeq import INTEGRATION, git
from .plants import stand_ins
from .proc import terminate

log = logging.getLogger(__name__)


class Lifecycle:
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
            spec.name, template, spec.harness, spec.model, spec.lane, "",
            json.dumps(asdict(spec)), spec.notify or self.cfg.notify.policy, boss or "", time.time(),
        )  # fmt: skip
        if new:
            self._org_change(spec.name, boss or "", by)
            self.emit("agent_joined", agent=spec.name, by=by)

    def manager_for(self, spec: AgentSpec) -> str:
        t, above, boss = org.tree(self.db), spec.reports_to, ""
        while above and not boss:
            rows = self.db.q("SELECT name FROM agents WHERE template=? AND hold!='retired'", above)
            boss = min((r["name"] for r in rows), key=lambda n: len(org.reports(t, n)), default="")
            above = self.cfg.templates[above].reports_to
        return boss

    def link_dotted(self, names: list[str]) -> None:
        """Give each agent its dotted-line managers: from each `also_reports_to` template, its agent with
        the fewest dotted reports. A template with no agents adds none. Run once all of `names` exist."""
        for name in names:
            row, found = self.db.agent(name), []
            spec = self.cfg.templates.get(row["template"])
            for template in [] if row["also"] or not spec else spec.also_reports_to:
                t = org.tree(self.db)
                rows = self.db.q("SELECT name FROM agents WHERE template=? AND hold!='retired'", template)
                found += sorted((r["name"] for r in rows), key=lambda n: (len(org.dotted_reports(t, n)), n))[
                    :1
                ]
                self.db.x("UPDATE agents SET also=? WHERE name=?", ",".join(found), name)

    def checkpoint(self, label: str = "") -> dict:
        """Save the run as it stands, so it can be forked from here later (see fork.py). One at a
        time: two at once would take the same number."""
        with self.saving:
            cfg, db = self.cfg, self.db
            number = int(db.meta("checkpoints", "0")) + 1
            db.set_meta("checkpoints", str(number))
            out = cfg.data_dir / "checkpoints" / f"{number:03d}"
            out.mkdir(parents=True)
            now = time.time()
            db.x("VACUUM INTO ?", str(out / "swarm.db"))  # a consistent copy, taken while the run goes on
            marks = _trim_logs(out / "swarm.db")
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
                git(
                    cfg.run.repo, "update-ref", f"refs/swarm-checkpoints/{cfg.run.name}/{number}/{agent}", sha
                )
            info = {
                "id": number, "ts": now, "label": label, "refs": refs, "marks": marks,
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
        """Move an agent under another manager ('' = to the top) while the run is live. The check for a
        loop and the move are one transaction, so two moves at once cannot make one."""
        with change.atomic(self.db):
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

    def pause_run(self, name: str, turn: int, why: str) -> None:
        """The harness is not signed in: every further turn would fail, so hold every agent and tell the operator."""
        self.db.x("UPDATE agents SET hold='paused', held_by='login', note=? WHERE hold=''", why)
        self.incident(name, turn, "login", why)
        board.post(self.db, "swarm", "general", f"@human the run is paused: {why}")

    def back_off(self, name: str, turn: int, reset: float, why: str) -> float:
        """A rate limit or an unreachable API: wait for the reset the harness named, or for growing waits (30 s, 60 s, ... 15 min),
        and hold every turn start meanwhile, since the limit is the account's. It is not the agent's failure.
        Returns the time before which this agent's next turn does not start."""
        self.rate_hits += 1
        wait = min(reset or 30 * 2 ** (self.rate_hits - 1), 6 * 3600 if reset else 900)
        self.next_start = max(self.next_start, time.monotonic() + wait)
        self.incident(name, turn, "rate-limit", f"waiting {wait:.0f} s: {why}")
        return time.time() + wait

    def retire(self, name: str, by: str, why: str, heir: str = "") -> None:
        """Take an agent out of the swarm for good, without losing what it held. Its reports and
        claimed tasks go to `heir`; with none, the reports move up to its own manager and the tasks
        are open again. What it was asking is withdrawn, and a handoff says where its notes and
        its unmerged work are. All of it is one transaction: if a step fails, nothing has changed."""
        cfg, db = self.cfg, self.db
        with change.atomic(db):
            row = db.agent(name)
            if not row or row["hold"] == "retired":
                return
            mine, now = org.reports(org.tree(db), name), time.time()
            db.x("UPDATE agents SET hold='retired', retired=?, note=? WHERE name=?", now, why[:300], name)
            for report in mine:
                self.set_boss(report, heir or row["boss"], by)
            held = db.q("SELECT id, title FROM tasks WHERE status='claimed' AND owner=?", name)
            for t in held:
                board.transition(db, t["id"], "assign" if heir else "release", "swarm", to=heir)
            db.x(
                f"UPDATE messages SET answered=?, answered_by='swarm' WHERE author=? AND {board.is_ask(db)} "
                "AND answered IS NULL",
                now, name,
            )  # fmt: skip
            db.x("DELETE FROM inbox WHERE agent=?", name)
            protocols.recount(db)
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
            change.later(db, "agent_left", agent=name, by=by, why=why)
        if (rt := self.runtime.get(name)) and rt.proc:
            terminate(rt.proc)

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
        """An agent adds agents under itself, if the run's `[org] hire` policy lets it (mods.hire).
        Each hire takes `hire_cost_turns` out of the hirer's own turn budget."""
        o, lim, row = self.cfg.org, self.cfg.limits, self.db.agent(me)
        if not row or not o.hire:
            raise SwarmError("agents cannot hire in this run")
        if template not in self.cfg.templates:
            raise SwarmError(f"no agent template {template!r}; there are: {', '.join(self.cfg.templates)}")
        why = mods.hire.get(o.hire)(self, me)
        if why:
            raise SwarmError(why)
        with self.growing:  # the cap is checked and the agents added as one step
            size = self.db.val("SELECT COUNT(*) FROM agents WHERE hold!='retired'")
            if count < 1 or size + count > o.max_agents:
                raise SwarmError(f"the swarm has {size} agents and is capped at {o.max_agents}")
            cost = o.hire_cost_turns * count if lim.max_turns else 0
            left = lim.max_turns + row["extra_turns"] - row["turns"]
            if cost and cost > left:
                raise SwarmError(f"hiring {count} costs {cost} of your own turns, and you have {left} left")
            if mods.hire.about(o.hire).get("vote") and not decided:
                question = f"Hire {count} more {template} agent(s), reporting to {me}?"
                return {
                    "decision": self._put(me, question, {"do": "hire", "template": template, "count": count})
                }
            if cost and not self.db.x(  # a compare-and-set: two hires at once cannot spend the same turns
                "UPDATE agents SET extra_turns=extra_turns-? WHERE name=? AND ?<=?+extra_turns-turns",
                cost, me, cost, lim.max_turns,
            )[1]:  # fmt: skip
                raise SwarmError(
                    f"hiring {count} costs {cost} of your own turns, and you no longer have them"
                )
            return {"added": self.scale(template, count, boss=me, by=me)}

    def fire(self, me: str, name: str, why: str, decided: bool = False) -> dict:
        """An agent retires another, if the run's `[org] fire` policy lets it (mods.fire)."""
        o, t, why = self.cfg.org, org.tree(self.db), why.strip()
        if me not in t or not o.fire:
            raise SwarmError("agents cannot retire other agents in this run")
        if name not in t or name == me:
            raise SwarmError(f"there is no other agent {name}")
        if not why:
            raise SwarmError("say why")
        about = mods.fire.about(o.fire)
        if name not in mods.fire.get(o.fire)(self, me):
            raise SwarmError(
                f"you can only retire {about.get('whom', 'some agents')}: `swarm org` shows them"
            )
        if about.get("vote") and not decided:
            question = f"Retire {name} from the swarm? {me}'s reason: {why}"
            return {"decision": self._put(me, question, {"do": "fire", "agent": name, "why": why})}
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
        with self.growing:  # two at once would pick the same new names
            have = self.db.val("SELECT COUNT(*) FROM agents WHERE template=?", template)
            taken = set(stand_ins(self.db).values()) | {
                r["name"] for r in self.db.q("SELECT name FROM agents")
            }
            added: list[AgentSpec] = []
            while len(added) < count:
                have += 1
                added += [e for e in self.cfg.expand(template, have, 1) if e.name not in taken]
            self._worktrees([spec.name for spec in added])
            for i, spec in enumerate(added):
                self._register(template, spec, boss, by)
                self.specs[spec.name] = spec
                self._launch(spec.name, i * self.cfg.run.stagger_seconds)
            self.link_dotted([s.name for s in added])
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
        if lim.max_run_usd and self.db.totals()["usd"] + family.reserved(self.db) >= lim.max_run_usd:
            return "run cost limit reached"
        return next(
            (why for fn in mods.budget.each(self.cfg.mods, self.mod_failed) if (why := fn(self, row))), ""
        )


def _trim_logs(path: Path) -> dict[str, int]:
    """Drop the log tables' rows from a checkpoint's copy of the database, and return how many
    rows (by last rowid) each had."""
    con = sqlite3.connect(path)
    try:
        marks = {t: con.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {t}").fetchone()[0] for t in LOGS}
        for t in LOGS:
            con.execute(f"DELETE FROM {t}")
        con.commit()
        con.execute("VACUUM")
    finally:
        con.close()
    return marks
