"""What an agent is told: kickoff, resume and next-turn prompts, and the tasks it may take."""

import logging
import time
from collections import defaultdict

from . import board, family, mods, org, prompts, protocols
from .config import AgentSpec
from .mergeq import PENDING
from .turns import Offer

log = logging.getLogger(__name__)


class Briefing:
    def text(self, section: str, **values) -> str:
        """One of the run's messages to agents (prompts.py), filled in; '' if the run switched it off."""
        cfg = self.cfg
        return prompts.fill(
            cfg.prompts, section, goal=cfg.run.goal, integration=cfg.integration_branch, **values
        )

    def _kickoff(self, spec: AgentSpec, fresh: bool) -> str:
        cfg, m = self.cfg, self.cfg.merge
        notes = self.notes_dir / f"{spec.name}.md"
        o, t = cfg.org, org.tree(self.db)
        boss, mine = t.get(spec.name, ""), org.reports(t, spec.name)
        dotted, dotted_mine = sorted(t.also.get(spec.name, ())), sorted(org.dotted_reports(t, spec.name))
        mates = sorted(org.team(t, spec.name) - set(dotted) - set(dotted_mine))
        claim = mods.claim.get(o.claim)
        rules = []

        def say(section: str, **values) -> str:
            return self.text(section, name=spec.name, branch=cfg.branch(spec.name), notes=notes, **values)

        def rule(section: str, **values) -> None:
            text = say(section, **values)
            if text:
                rules.append(text)

        if cfg.run.board:
            allowed = org.channels(t, spec.name, o.comms)
            open_to = ["general", spec.lane or "general"] if allowed is None else sorted(allowed)
            channels = ", ".join(f"#{c}" for c in dict.fromkeys([*open_to, "merges"]))
            rule(
                "board", channels=channels, max_post_chars=cfg.limits.max_post_chars,
                working_minutes=f"{cfg.notify.working_minutes:g}",
            )  # fmt: skip
            now = board.digest(self.db, None if allowed is None else open_to, cfg.notify.working_minutes)
            if now:
                rule("board-now", digest="\n".join("    " + line for line in now.splitlines()))
            if allowed is not None:
                where = f", by DM or in {channels}." if allowed else ", by DM. There are no shared channels."
                rule("board-limited", who=mods.comms.about(o.comms).get("who", "some agents"), where=where)
        else:
            rule("board-off")
        if boss or mine or dotted or dotted_mine or o.self_organize or o.hire:
            reporting = (
                (f"you report to {boss}. " if boss else "you report to nobody. ")
                + (f"Your teammates under the same manager: {', '.join(mates)}. " if boss and mates else "")
                + (f"You manage: {', '.join(mine)}. " if mine else "")
                + (
                    f"You also report, by a dotted line, to {', '.join(dotted)}: they may assign you tasks in their lane. "
                    if dotted
                    else ""
                )
                + (
                    f"By a dotted line you also work with: {', '.join(dotted_mine)}: you may assign them tasks in your lane. "
                    if dotted_mine
                    else ""
                )
            )
            rule("org", reporting=reporting)
        if o.self_organize:
            rule("self-organize")
        if o.hire and not mods.hire.get(o.hire)(self, spec.name):
            cost = (
                f" Each hire takes {o.hire_cost_turns} turns out of your own budget."
                if o.hire_cost_turns and cfg.limits.max_turns else ""
            )  # fmt: skip
            rule(
                "hire", hire_vote=" The swarm votes on it first." if mods.hire.about(o.hire).get("vote") else "",
                templates=", ".join(cfg.templates), max_agents=o.max_agents, hire_cost=cost,
            )  # fmt: skip
        s = cfg.spawn
        if (
            s.who
            and int(self.db.meta("depth") or 0) < s.max_depth
            and not mods.hire.get(s.who)(self, spec.name)
        ):
            budget = (
                " Its cost comes out of this run's own limit: say --usd." if cfg.limits.max_run_usd else ""
            )
            rule("spawn", templates=", ".join(cfg.templates), max_agents=s.max_agents, spawn_budget=budget)
        if related := family.kin(self.db):
            rule("runs", kin=", ".join(f"{k.name} ({k.relation}, {k.state})" for k in related))
        if o.fire and mods.fire.get(o.fire)(self, spec.name):
            rule("fire", fire_whom=mods.fire.about(o.fire).get("whom", "some agents"))
        can_add = spec.can_create_tasks or bool(mine)
        add = (
            '\n    swarm task-add "<title>" [--body "<text>"] [--lane <lane>] [--after <id,id>] [--parent <id>]'
            if can_add else ""
        )  # fmt: skip
        if mods.assign.get(o.assign)(t, spec.name):
            whom = mods.assign.about(o.assign).get("whom", "some agents")
            add += f"\n    swarm assign <id> <agent>       hand a task to {whom}"
        rule(
            "tasks",
            closing=self.text("closing") if m.done_when_merged else "",
            task_commands=add + claim.commands,
            taking=claim.taking(boss),
        )
        made = protocols.settled(self.db)
        if cfg.decide.propose or cfg.decisions or made:
            ask = (
                '\n    swarm propose "<question>" --option "<a>" --option "<b>"   put a choice to the group (--open: voters add options)'
                if cfg.decide.propose else ""
            )  # fmt: skip
            rule(
                "decisions", propose_command=ask,
                settled="\n  Settled so far: " + "; ".join(made) if made else "",
            )  # fmt: skip
        gate = [
            f"`{m.test_command}` passes" if m.test_command else "",
            "it does not lower the project's score" if m.score_command else "",
            f"a reviewing model finds it meets these criteria: {m.judge}" if m.judge else "",
        ]
        by = {
            "anyone": "Another agent",
            "manager": "Your manager",
            "team": "A teammate",
            "independent": "A reviewer on another model",
        }[o.review_by]
        after = "" if m.done_when_merged else "\n  After submitting, mark the task done."
        rule(
            "submit", after=after, review=f" {by} must approve it first." if m.required_reviews else "",
            gate=" and ".join(["it merges cleanly", *[g for g in gate if g]]),
        )  # fmt: skip
        if self._guarded(spec):
            rule("guard")
        if m.required_reviews and spec.can_review:
            rule("review")
        if spec.can_verify and cfg.run.stop_when == "verified":
            rule("verify")
        if cfg.session.notes:
            rule("notes")
        extra = [
            f"    swarm {mods.command.about(c).get('usage', c):<32}{mods.command.about(c).get('help', '')}"
            for c in mods.command.names(cfg.mods)
            if not mods.command.about(c).get("operator")
        ]
        if extra:
            rule("commands", commands="\n".join(extra))
        rules += [text for fn in mods.kickoff.each(cfg.mods, self.mod_failed) if (text := fn(self, spec))]
        rule("stop")
        again = say("fresh") if fresh and cfg.session.notes else ""
        intro = say(
            "intro", in_lane=f' in lane "{spec.lane}"' if spec.lane else "", fresh="\n" + again if again else "",
            role="\n\n".join(p for p in (cfg.lanes.get(spec.lane, ""), spec.prompt) if p),
        )  # fmt: skip
        return "\n".join(x for x in (intro, self._resume(spec), *rules) if x)

    def _resume(self, spec: AgentSpec) -> str:
        """For a fresh session or a successor: the last `notes_chars` of the agent's notes, its claimed tasks
        and the asks waiting on it or asked by it."""
        notes, cap = self.notes_dir / f"{spec.name}.md", self.cfg.session.notes_chars
        text = notes.read_text(errors="replace").strip() if self.cfg.session.notes and notes.exists() else ""
        cut = f", the first {len(text) - cap} characters left out" if cap and len(text) > cap else ""
        tasks = [f"#{t['id']} {t['title']}" for t in self._task_view(spec.name, spec.lane)[0]]
        asks = board.asks(self.db, of=spec.name) + board.asks(self.db, by=spec.name)
        open_ = [f"task {t}" for t in tasks] + [
            f"ask {m['id']} ({m['kind']}): {m['body'][:100]}" for m in asks
        ]
        if not text and not open_:
            return ""
        return self.text(
            "resume", name=spec.name, notes=notes, text=(text[-cap:] if cap else text) or "(none)", cut=cut,
            open="\n".join(f"- {o}" for o in open_) or "nothing",
        )  # fmt: skip

    def token(self, name: str) -> str:
        """The agent's token. It is made when it is first needed in this process and lives only here and
        in the agent's environment; the database keeps its hash, so a restart gives every agent a new one."""
        if name not in self.tokens:
            self.tokens[name] = self.db.issue_token(name)
        return self.tokens[name]

    def _guarded(self, spec: AgentSpec) -> bool:
        """The guard is on and this agent's harness can run it (guard.py)."""
        return self.cfg.sandbox.guard and getattr(mods.harness.get(spec.harness), "guards", False)

    def _next_prompt(self, spec: AgentSpec, row: dict) -> Offer | None:
        """The turn this agent is due now, or None. Asking changes nothing: what the offer showed is
        recorded only when its turn starts (`_offered`)."""
        name, lim, rt = spec.name, self.cfg.limits, self.runtime[spec.name]
        notes = board.inbox(self.db, name)
        news = [m for m in notes if m["rank"] < board.FYI]
        got = {m["id"] for m in notes}
        owed = [m for m in board.asks(self.db, of=name) if m["id"] not in got]
        mine, free = self._task_view(name, spec.lane)
        marks = ",".join("?" * len(PENDING))
        queued = {
            r["task"]
            for r in self.db.q(
                f"SELECT task FROM submissions WHERE agent=? AND status IN ({marks})", name, *PENDING
            )
        }
        todo = [t for t in mine if t["id"] not in queued]  # the rest only wait for the merge queue
        first = row["turns"] == 0
        if protocols.gating(self.db):
            free = []  # no task is offered until the swarm has settled its opening decisions
        claim = mods.claim.get(self.cfg.org.claim)
        free = claim.visible(row, free)
        if claim.waits(row) and first and not news and not mine:
            return None  # an agent that is given its work has nothing to start on until then
        free = free if first or self._may_take(row, claim, mine) else []  # only what it could act on counts
        # After its first turn an agent runs again only for news, for unfinished tasks it claimed
        # (a few times in a row), or for tasks that became claimable since its last turn.
        # Anything else would burn turns.
        shown = frozenset(t["id"] for t in free)
        woken = any(fn(self, spec, row) for fn in mods.wake.each(self.cfg.mods, self.mod_failed))
        if (
            board.wakes(notes, self.cfg.notify.batch_seconds) or first or row["retry"] or woken
        ):  # a failed turn is always retried
            nudges = 0
        elif shown - rt.offered or ((todo or owed) and rt.nudges < lim.idle_nudges):
            nudges = rt.nudges + 1
        else:
            return None
        parts = []
        if news:
            how = (
                " (answer with `swarm reply <msg id>`, not in your turn text)"
                if self.cfg.run.board else ""
            )  # fmt: skip
            parts.append(f"[swarm] New for you{how}:\n" + "\n".join(board.render(m) for m in news))
        if len(news) < len(notes):
            parts.append(
                "[swarm] Also posted, nothing to answer:\n"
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
        if free and not first:
            parts.append(f"[swarm] {claim.offer}" + "; ".join(f"#{t['id']} {t['title']}" for t in free[:10]))
        parts += [
            text
            for fn in mods.each_turn.each(self.cfg.mods, self.mod_failed)
            if (text := fn(self, spec, row))
        ]
        if not row["session_id"]:  # a new harness session: the first turn, or a fresh context
            parts, cause = [self._kickoff(spec, not first), *parts], "kickoff" if first else "fresh"
        else:
            budget = f" of {lim.max_turns + row['extra_turns']}" if lim.max_turns else ""
            parts.append(self.text("continue", name=name, turn=row["turns"] + 1, budget=budget))
            cause = "inbox" if news else "nudge"
        prompt = "\n\n".join(parts)
        for fn in mods.prompt.each(self.cfg.mods, self.mod_failed):
            prompt = fn(self, spec, prompt, cause) or prompt  # a mod that failed changes nothing
        return Offer(prompt, notes, cause, shown, nudges)

    def _may_take(self, row: dict, claim, mine: list[dict]) -> bool:
        """This agent could claim (or bid on) an open task now."""
        cap = self.cfg.limits.max_claimed_tasks
        return (claim.busy_too or not mine) and not (cap and len(mine) >= cap)

    def idle_with_work(self) -> list[str]:
        """Agents that are idle, free to act and could take an open task, for `status` to show. The
        turn loop wakes each of them once per task, so one that stays here has not taken it up."""
        claim, out = mods.claim.get(self.cfg.org.claim), []
        if protocols.gating(self.db) or self.finished:
            return out
        for row in self.db.q("SELECT * FROM agents WHERE state='idle' AND hold='' AND turns>0"):
            mine, free = self._task_view(row["name"], row["lane"])
            if claim.visible(row, free) and self._may_take(row, claim, mine):
                out.append(row["name"])
        return out

    def _task_view(self, agent: str, lane: str) -> tuple[list[dict], list[dict]]:
        """(tasks this agent has claimed, open tasks it could claim). One scan of the task table
        serves every agent for a second, so idle polling stays cheap with thousands of tasks."""
        if time.monotonic() - self._tasks_at > 1:
            rows = self.db.q("SELECT id, title, lane, status, owner, deps FROM tasks WHERE status!='done'")
            done = {r["id"] for r in self.db.q("SELECT id FROM tasks WHERE status='done'")}
            claimed: dict[str, list[dict]] = defaultdict(list)
            free: dict[str, list[dict]] = defaultdict(list)
            for t in rows:
                if t["status"] == "claimed":
                    claimed[t["owner"]].append(t)
                elif t["status"] == "open" and all(int(d) in done for d in t["deps"].split(",") if d):
                    free[t["lane"]].append(t)
            self._tasks, self._tasks_at = (claimed, free), time.monotonic()
        claimed, free = self._tasks
        return claimed.get(agent, []), free.get("", []) + (free.get(lane, []) if lane else [])
