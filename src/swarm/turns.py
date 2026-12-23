"""One agent's turn loop: when a turn starts, running it, and deciding how it ended.

A turn's end is one decision, `classify`, from what the harness did and what the swarm did to it;
`Turns._settle` then writes that outcome: the note, the failure streak, the back-off and the turn row."""

import asyncio
import logging
import math
import os
import re
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from . import board, family, gitview, guard, mods, pricing, protocols, sandbox
from .config import AgentSpec
from .errors import SwarmError
from .harness import Failure, Parsed, TurnContext
from .mergeq import INTEGRATION
from .proc import exited, forget, lines, record, spawn, stop, terminate

log = logging.getLogger(__name__)


MAX_FAILURES = 3
OTHER_WORKTREE = re.compile(r"/worktrees/([a-z_][a-z0-9_-]*)")


@dataclass
class Runtime:
    """What only the process driving the run knows of one agent; a restart starts it afresh."""

    loop: asyncio.Task | None = None
    proc: asyncio.subprocess.Process | None = None  # the turn's harness, while one runs
    busy: bool = False  # its staggered start is still to come, it is queued for a turn slot, or its turn runs
    offered: frozenset[int] = frozenset()  # the open tasks its last turn was shown
    nudges: int = 0  # "continue" prompts in a row with nothing new


class AgentLog:
    """An agent's raw log, appended to. Past `cap` bytes it becomes `<name>.1`, replacing the one before."""

    def __init__(self, path: Path, cap: float):
        self.path, self.cap = path, cap
        self.file = open(path, "ab")  # noqa: SIM115 - closed by close()

    def write(self, data: bytes) -> None:
        if self.cap and self.file.tell() >= self.cap:
            self.file.close()
            self.path.replace(self.path.with_name(self.path.name + ".1"))
            self.file = open(self.path, "ab")  # noqa: SIM115
        self.file.write(data)

    def close(self) -> None:
        self.file.close()


class Offer(NamedTuple):
    """A turn an agent is due: what it is told, and what starting it records."""

    prompt: str
    notes: list[dict]  # the messages it delivers
    cause: str  # kickoff | fresh | inbox | nudge
    tasks: frozenset[int]  # the open tasks it shows
    nudges: int  # the agent's nudge count once it starts


@dataclass(frozen=True)
class Outcome:
    """How a turn ended. status is ok | cut (a limit was used up: its work is kept, no failure) |
    stopped | retired | chaos | failed. A failed turn's `failure` is login | rate | timeout | spawn |
    loop | error, and `wait` the seconds to the reset a rate limit named."""

    status: str
    note: str = ""
    failure: str = ""
    wait: float = 0


@dataclass
class Turn:
    """One turn while it runs: what the harness reported, and why the swarm stopped it, if it did."""

    name: str
    number: int
    cause: str
    started: float
    events: list[tuple] = field(default_factory=list)
    total: Parsed = field(default_factory=Parsed)
    tail: deque = field(default_factory=lambda: deque(maxlen=20))  # the harness's own last lines
    seen: dict[str, tuple[int, int]] = field(default_factory=dict)  # tokens of each call so far
    charged: dict = field(
        default_factory=lambda: dict.fromkeys(("tokens_in", "tokens_out", "usd", "estimated"), 0)
    )
    charged_at: float = 0.0
    tools: int = 0
    tool_seconds: float = 0.0
    session: str = ""  # the harness session the turn ran in
    rc: int | None = None
    halted: Outcome | None = None  # the first reason the swarm stopped the harness

    def halt(self, outcome: Outcome, proc: asyncio.subprocess.Process | None) -> None:
        if self.halted is None:
            self.halted = outcome
        if proc:
            terminate(proc)


def classify(t: Turn, hold: str, adapter, harness: str, run: str) -> Outcome:
    """The one decision on how a turn ended."""
    if t.rc == 0 and not t.halted and (t.total.done or not adapter.reports_done):
        return Outcome("ok")
    if hold == "retired":
        return Outcome("retired")
    if hold == "stopped":
        return Outcome("stopped", "stopped by the operator")
    if t.halted:
        return t.halted
    note = t.total.error or f"harness exited with code {t.rc}"
    said = (
        adapter.classify(f"{t.total.error}\n" + "\n".join(t.tail))
        if hasattr(adapter, "classify")
        else Failure()
    )
    if said.kind == "login":
        return Outcome(
            "failed",
            f"not logged in to {harness}: log in again, then `swarm resume {run}`. Last: {note}",
            "login",
        )
    if said.kind == "rate":
        return Outcome("failed", note, "rate", said.wait)
    return Outcome("failed", note, "error")


class Turns:
    async def _agent_loop(self, spec: AgentSpec, delay: float) -> None:
        name, rt = spec.name, self.runtime[spec.name]
        await asyncio.sleep(delay)
        rt.busy = False
        while True:
            try:
                row = self.db.agent(name)
                if row["hold"] == "retired":
                    return
                halted = self.finished or bool(row["hold"]) or time.time() < row["not_before"]
                why = "" if halted else self._exhausted(row)
                if why and self.cfg.org.succession and self._succeed(row):
                    return
                offer = None if halted or why else self._next_prompt(spec, row)
                if offer is None:
                    state = "exhausted" if why else "idle"
                    if (row["state"], row["note"]) != (state, why or row["note"]):
                        self.db.x(
                            "UPDATE agents SET state=?, note=? WHERE name=?", state, why or row["note"], name
                        )
                        protocols.recount(self.db)
                    await asyncio.sleep(2 * self.cfg.limits.poll_seconds)
                    continue
                rt.busy = True  # not quiescent from here until the turn has been settled
                try:
                    await self._take_slot()
                    try:
                        await self._throttle()
                        row = self.db.agent(name)
                        if not (row["hold"] or self.finished or time.time() < row["not_before"]):
                            self._offered(name, offer)
                            await self._run_turn(spec, row, offer)
                    finally:
                        await self._give_slot()
                finally:
                    rt.busy = False
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("agent loop %s", name)
                await asyncio.sleep(5)

    def _offered(self, name: str, offer: Offer) -> None:
        """A turn with this offer starts: what it showed is what the agent has been offered."""
        rt = self.runtime[name]
        rt.offered, rt.nudges = offer.tasks, offer.nudges

    async def _take_slot(self) -> None:
        """Wait for one of `max_parallel` turn slots. The limit is read each time, so a live change counts."""
        async with self.slots:
            await self.slots.wait_for(lambda: self.running < max(1, self.cfg.limits.max_parallel))
            self.running += 1

    async def _give_slot(self) -> None:
        self.running -= 1
        await self._wake_slots()

    async def _wake_slots(self) -> None:
        """Let waiting turns look at the free slots again: after a turn, and each tick (a raised limit)."""
        async with self.slots:
            self.slots.notify_all()

    async def _throttle(self) -> None:
        """Space turn starts by `max_starts_per_minute`, and hold every start while a rate limit is waited out."""
        per_minute, now = self.cfg.limits.max_starts_per_minute, time.monotonic()
        slot = max(self.next_start, now)
        if per_minute:
            self.next_start = slot + 60 / per_minute
        if slot > now:
            await asyncio.sleep(slot - now)

    def _trip(self, name: str, turn: int, kind: str, text: str) -> None:
        seen = guard.executed(text) if kind == "tool" else text
        hits = [
            (rule, action)
            for rule, rx, on, action in self.tripwires
            if on in (kind, "any") and rx.search(seen)
        ]
        if kind == "tool" and any(w not in (name, INTEGRATION) for w in OTHER_WORKTREE.findall(text)):
            hits.append(("other-worktree", "log"))
        for rule, action in hits:
            self.incident(name, turn, rule, text)
            mods.action.get(action)(self, name, rule, text)

    async def _view(self, name: str, turn: int) -> Path:
        """The agent's git view, up to date. A view that holds commits its branch cannot take is put
        aside, with its work, and made again from the branch: the agent is not stuck on it for good."""
        try:
            return await asyncio.wrap_future(
                self.offload(gitview.prepare, self.cfg, name, family.branches(self.db))
            )
        except SwarmError as e:
            kept = await asyncio.wrap_future(self.offload(gitview.discard, self.cfg, name))
            self.incident(
                name,
                turn,
                "diverged",
                f"the view was not brought up to date ({e}); its work is kept in {kept}",
            )
            return await asyncio.wrap_future(
                self.offload(gitview.prepare, self.cfg, name, family.branches(self.db))
            )

    async def _command(self, spec: AgentSpec, row: dict, turn: int, prompt: str) -> tuple | None:
        """(argv, env, worktree, host, session) for the turn, or None when no host is up to run it."""
        name, lim = spec.name, self.cfg.limits
        adapter = mods.harness.get(spec.harness)
        resume = bool(row["session_id"])
        session = row["session_id"] or adapter.new_session()
        dirs = [str(self.notes_dir)] if self.cfg.session.notes else []
        views = sandbox.on(self.cfg)  # a sandboxed agent works in a git repository of its own
        wt = await self._view(name, turn) if views else self.cfg.worktree(name)
        ctx = TurnContext(str(wt / ".git") if views else self.git_dir, dirs, lim, self._guarded(spec))
        argv = adapter.argv(spec, prompt, session, resume, ctx)
        more = {
            k: str(v)
            for fn in mods.env.each(self.cfg.mods, self.mod_failed)
            for k, v in (fn(self, spec) or {}).items()
        }
        token = self.token(name)
        env = {
            **os.environ, **more,
            "SWARM_URL": self.url, "SWARM_TOKEN": token, "SWARM_AGENT": name,
            "SWARM_DATA_DIR": str(self.cfg.data_dir),
            "SWARM_GUARD_DIRS": os.pathsep.join(dirs), "SWARM_GUARD_RULES": ",".join(self.cfg.sandbox.guard_rules),
            "SWARM_WORKTREE": str(wt), "SWARM_GATE_SECONDS": str(self.cfg.limits.test_timeout_minutes * 60),
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
        }  # fmt: skip
        if views:
            home = self.cfg.data_dir / "homes" / name  # the harness keeps its sessions here between turns
            home.mkdir(parents=True, exist_ok=True)
            inside = {
                **more, "SWARM_URL": sandbox.url(self.cfg, self.url), "SWARM_AGENT": name, "HOME": str(home),
                "SWARM_GATE_SECONDS": env["SWARM_GATE_SECONDS"],
            }  # fmt: skip
            if self.proxy:
                url = f"http://127.0.0.1:{self.proxy.sockets[0].getsockname()[1]}"
                inside |= {k: url for k in ("HTTPS_PROXY", "https_proxy")}
            if self.cfg.sandbox.kind == "os":
                inside = {**env, **inside}  # a process on this machine keeps its environment
            mounts = [wt, *([] if views else [self.git_dir]), home, *ctx.extra_dirs]
            argv, env = sandbox.wrap(
                self.cfg, f"{name}-{turn}", argv, wt, mounts, inside,
                {"SWARM_TOKEN": token},
            )  # fmt: skip
        host = ""
        if sandbox.remote(self.cfg):
            host = await self.hosts.reach(name, turn, argv[0])
            if not host:
                return None
            inside = {
                k: v
                for k, v in env.items()
                if k.startswith("SWARM_") and k not in ("SWARM_TOKEN", "SWARM_WORKTREE")
            }
            inside["SWARM_URL"] = sandbox.url(self.cfg, self.url)
            argv = self.hosts.wrap(host, name, argv, {**more, **inside})
        return argv, env, wt, host, session

    async def _run_turn(self, spec: AgentSpec, row: dict, offer: Offer) -> None:
        name, adapter = spec.name, mods.harness.get(spec.harness)
        t = Turn(name, row["turns"] + 1, offer.cause, time.time())
        self.db.x("UPDATE agents SET state='running', note='', turn_started=? WHERE name=?", t.started, name)
        log.info("turn start: %s turn %d (%s)", name, t.number, t.cause)
        try:
            try:
                command = await self._command(spec, row, t.number, offer.prompt)
            except (OSError, SwarmError) as e:
                command = None
                t.halt(Outcome("failed", f"the turn could not start: {e}", "spawn"), None)
            if command is None and not t.halted:  # no host is up: try again in a minute, it is no turn
                self.db.x(
                    "UPDATE agents SET state='idle', note='no host is up', turn_started=NULL, retry=1, "
                    "not_before=? WHERE name=?",
                    time.time() + 60, name,
                )  # fmt: skip
                return
            self.emit("turn_start", agent=name, turn=t.number, prompt=offer.prompt)
            t.events.append((t.started, name, t.number, "prompt", offer.prompt))
            if command:
                *command, t.session = command
                await self._execute(spec, row, t, offer.prompt, *command)
        except asyncio.CancelledError:  # the run is stopping: the turn is recorded as stopped
            t.halt(Outcome("stopped", "stopped with the run"), None)
            self._settle(spec, row, t, offer, t.halted)
            raise
        self._settle(
            spec,
            row,
            t,
            offer,
            classify(t, self.db.agent(name)["hold"], adapter, spec.harness, self.cfg.run.name),
        )

    async def _execute(self, spec, row, t: Turn, prompt: str, argv, env, wt, host) -> None:
        name, lim, adapter = spec.name, self.cfg.limits, mods.harness.get(spec.harness)
        price, resume = self.cfg.prices.get(spec.model), bool(row["session_id"])
        repeats: Counter = Counter()
        tool_started = None
        scripted = adapter.prompt_on_stdin
        piped = scripted or bool(host)
        try:
            proc = await spawn(
                argv, wt, env, asyncio.subprocess.PIPE if piped else asyncio.subprocess.DEVNULL
            )
        except OSError as e:
            t.halt(Outcome("failed", f"the turn could not start: {e}", "spawn"), None)
            return
        self.runtime[name].proc = proc
        if piped:
            if host:
                proc.stdin.write(f"{self.token(name)}\n".encode())
            if scripted:
                proc.stdin.write(prompt.encode())
            proc.stdin.close()

        async def pump() -> None:
            nonlocal tool_started
            raw = AgentLog(self.cfg.data_dir / "logs" / f"{name}.jsonl", lim.max_log_mb * 2**20)
            try:
                async for line in lines(proc):
                    raw.write(self.mask(line.decode(errors="replace")).encode())
                    now = time.time()
                    p = adapter.parse(line.decode(errors="replace").strip())
                    if p.tool_started:
                        tool_started = tool_started or now
                    for kind, text in p.events:
                        t.events.append((now, name, t.number, kind, text))
                        if kind == "output":  # the harness's own words, never the agent's tool results
                            t.tail.append(text)
                        if kind == "tool":
                            t.tools += 1
                            tool_started = tool_started or now
                            repeats[text] += 1
                            if repeats[text] == lim.max_repeats:  # the agent is going round in circles
                                self.incident(name, t.number, "loop", text)
                                note = f"turn stopped as a loop: the same tool call {lim.max_repeats} times"
                                t.halt(Outcome("failed", note, "loop"), proc)
                        elif kind == "tool_result" and tool_started:
                            t.tool_seconds += now - tool_started
                            tool_started = None
                        if kind in ("tool", "text", "output"):
                            self._trip(name, t.number, kind, text)
                    total = t.total
                    total.session_id = p.session_id or total.session_id
                    total.tokens_in += p.tokens_in
                    total.tokens_out += p.tokens_out
                    total.usd += p.usd
                    total.cached_in += p.cached_in
                    total.compactions += p.compactions
                    total.done = total.done or p.done
                    total.error = p.error or total.error
                    if p.running:
                        t.seen[p.running[0]] = p.running[1:]
                    if (p.running or p.tokens_in or p.tokens_out or p.usd) and now - t.charged_at >= 2:
                        self._charge(t, adapter, row, resume, price)
                        if cut := self._exhausted(self.db.agent(name)) or self._over_cap(t.charged):
                            t.halt(Outcome("cut", cut), proc)
                    if t.events and (len(t.events) >= 20 or now - t.events[0][0] > 1.5):
                        self._flush(t)
            finally:
                raw.close()
            await exited(proc)

        async def sabotage() -> None:
            await asyncio.sleep(self.rng.uniform(1, 20))
            t.halt(Outcome("chaos", "turn killed by chaos injection"), proc)

        saboteur = (
            asyncio.create_task(sabotage()) if self.rng.random() < self.cfg.chaos.kill_probability else None
        )
        # The turn's deadline: its own timeout, or the end of the run's time, whichever comes first.
        timeout = lim.turn_timeout_minutes * 60 or math.inf
        run_left = math.inf
        if lim.max_run_minutes:
            run_left = float(self.db.meta("started_at")) + lim.max_run_minutes * 60 - time.time()
        deadline = min(timeout, run_left)
        try:
            await record(self.db, proc, name)
            await asyncio.wait_for(pump(), None if deadline == math.inf else max(0.0, deadline))
        except TimeoutError:
            if run_left <= timeout:
                t.halt(Outcome("cut", "run time limit reached"), proc)
            else:
                t.halt(
                    Outcome("failed", f"turn timed out after {lim.turn_timeout_minutes:g} min", "timeout"),
                    proc,
                )
        finally:
            if saboteur:
                saboteur.cancel()
            await stop(proc)  # what the turn started in the background ends with it
            forget(self.db, proc)
            self.runtime[name].proc = None
        t.rc = proc.returncode
        if host:
            await self.hosts.collect(host, name, t.number)
        if sandbox.on(self.cfg):
            try:
                await asyncio.wrap_future(self.offload(gitview.collect, self.cfg, name))
            except SwarmError as e:
                self.incident(name, t.number, "diverged", f"the branch in the sandbox was not taken: {e}")

    def _settle(self, spec: AgentSpec, row: dict, t: Turn, offer: Offer, out: Outcome) -> None:
        """Write how the turn ended: the agent's note, failure streak and back-off, and the turn's row."""
        name, adapter = spec.name, mods.harness.get(spec.harness)
        now_row = self.db.agent(name)
        hold = now_row["hold"]
        # Why a held agent was paused (or left) is kept, unless the turn failed.
        held = now_row["note"] if hold in ("paused", "retired") else ""
        note = out.note if out.status == "failed" else held or out.note
        failures, not_before, pause = now_row["failures"], 0.0, False
        if out.status == "ok":
            failures = self.rate_hits = 0
            board.delivered(self.db, name, offer.notes)
        elif out.failure == "rate":
            not_before = self.back_off(name, t.number, out.wait, note)
        elif out.failure == "login":
            self.pause_run(name, t.number, note)
        elif out.status == "failed":
            failures += 1
            not_before = time.time() + 20 * 3 ** (failures - 1)  # 20 s, then 60 s
            if failures >= MAX_FAILURES:
                pause, note = True, f"paused after {MAX_FAILURES} failed turns in a row. Last: {note}"
        if out.failure in ("timeout", "spawn"):
            self.incident(name, t.number, out.failure, out.note)
        if out.status != "ok" and note:
            t.events.append((time.time(), name, t.number, "error", note))
        self._flush(t)
        spent, sess = self._charge(
            t, adapter, row, bool(row["session_id"]), self.cfg.prices.get(spec.model), True
        )
        # A session is adopted after a good turn, or one the swarm cut short (where real work may exist),
        # so a turn that failed at startup is retried from the kickoff prompt. With fresh_every set, the
        # session is dropped after that many turns and the agent restarts from its notes.
        kept = out.status in ("ok", "cut", "stopped") or out.failure == "timeout"
        session_id = (t.total.session_id or t.session) if kept else row["session_id"]
        session_turns = row["session_turns"] + 1 if session_id else 0
        fresh = self.cfg.session.fresh_every
        if fresh and session_turns >= fresh:
            session_id, session_turns, sess = "", 0, dict.fromkeys(sess, 0)
        ok = out.status == "ok"
        with self.db.tx():
            self.db.x(
                "UPDATE agents SET state='idle', note=?, session_id=?, session_turns=?, turns=turns+1, "
                "turn_started=NULL, sess_in=?, sess_out=?, sess_cached=?, sess_usd=?, failures=?, retry=?, "
                "not_before=? WHERE name=?",
                note, session_id, session_turns, *sess.values(), failures, int(not ok), not_before, name,
            )  # fmt: skip
            if pause:
                self.db.x("UPDATE agents SET hold='paused', held_by='failure' WHERE name=? AND hold=''", name)
            self.db.x(
                "INSERT INTO turns(agent, turn, started, ended, ok, cause, tokens_in, tokens_out, usd, tools, "
                "tool_seconds, compactions, error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                name, t.number, t.started, time.time(), int(ok), t.cause, spent["tokens_in"], spent["tokens_out"],
                spent["usd"], t.tools, t.tool_seconds, t.total.compactions, "" if ok else note,
            )  # fmt: skip
        log.info(
            "turn end: %s turn %d %s%s in %.1f s, rc %s",
            name, t.number, out.status, f" ({out.failure})" if out.failure else "", time.time() - t.started, t.rc,
        )  # fmt: skip
        self.emit("turn_end", agent=name, turn=t.number, ok=ok)

    def _flush(self, t: Turn) -> None:
        self.db.many(
            "INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)",
            [(*e[:4], self.mask(e[4])) for e in t.events],
        )
        t.events.clear()

    def _charge(
        self, t: Turn, adapter, row: dict, resume: bool, price, final: bool = False
    ) -> tuple[dict, dict]:
        """Add what the turn has used so far to the agent's totals, so limits see it as it happens.
        Returns (what the turn used, the session totals to keep)."""
        t.charged_at = time.time()
        spent, sess = self._turn_usage(adapter, row, resume, t.total, t.seen, price, final)
        if any(spent[k] != t.charged[k] for k in t.charged):
            self.db.x(
                "UPDATE agents SET tokens_in=tokens_in+?, tokens_out=tokens_out+?, usd=usd+?, "
                "estimated=estimated OR ? WHERE name=?",
                *(spent[k] - t.charged[k] for k in ("tokens_in", "tokens_out", "usd")), spent["estimated"], t.name,
            )  # fmt: skip
            t.charged.update({k: spent[k] for k in t.charged})
        return spent, sess

    def _over_cap(self, charged: dict) -> str:
        """Why a turn must stop for what it has itself spent, or ''."""
        cap = self.cfg.limits.max_usd_per_turn
        return f"turn cost cap reached (${cap:g})" if cap and charged["usd"] >= cap else ""

    @staticmethod
    def _turn_usage(
        adapter, row: dict, resume: bool, total: Parsed, seen: dict, price, final: bool = False
    ) -> tuple[dict, dict]:
        """(what this turn has used, session totals to keep). Some harnesses report running totals
        for a resumed session: charge only what this turn added. One that reports each call as it goes
        is trusted until its own end-of-turn totals arrive. Dollars the harness did not report are
        tokens x price; `estimated` says so (for a harness that reports cost, only once the turn is over)."""
        reported = {
            "tokens_in": max(total.tokens_in, sum(i for i, _ in seen.values())),
            "tokens_out": max(total.tokens_out, sum(o for _, o in seen.values())),
            "cached_in": total.cached_in,
            "usd": total.usd,
        }
        spent, sess = {}, {}
        for key, col in (
            ("tokens_in", "sess_in"),
            ("tokens_out", "sess_out"),
            ("cached_in", "sess_cached"),
            ("usd", "sess_usd"),
        ):
            before = row[col] if resume and key in adapter.running_totals else 0
            spent[key] = max(0, reported[key] - before)
            sess[col] = max(reported[key], before) if key in adapter.running_totals else 0
        priced = price and not total.usd
        if priced:
            spent["usd"] = pricing.estimate(
                price, spent["tokens_in"], spent.pop("cached_in"), spent["tokens_out"]
            )
        spent.pop("cached_in", None)
        spent["estimated"] = int(bool(priced) and (final or not getattr(adapter, "reports_cost", True)))
        return spent, sess
