"""One agent's turn loop: running a turn, accounting, tripwires and failures."""

import asyncio
import logging
import os
import re
import sys
import time
from collections import Counter, deque
from pathlib import Path

from . import board, gitview, guard, mods, pricing, protocols, sandbox
from .config import AgentSpec
from .harness import Failure, Parsed, TurnContext
from .mergeq import INTEGRATION, SwarmError, kill, stop

log = logging.getLogger(__name__)


MAX_FAILURES = 3
OTHER_WORKTREE = re.compile(r"/worktrees/([a-z_][a-z0-9_-]*)")


class Turns:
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
                        protocols.recount(self.db)
                    await asyncio.sleep(2 * self.cfg.limits.poll_seconds)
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
        """Space turn starts by `max_starts_per_minute`, and hold every start while a rate limit is waited out."""
        per_minute = self.cfg.limits.max_starts_per_minute
        slot = max(self.next_start, time.time())
        if per_minute:
            self.next_start = slot + 60 / per_minute
        if slot > time.time():
            await asyncio.sleep(slot - time.time())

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
            return await asyncio.to_thread(gitview.prepare, self.cfg, name)
        except SwarmError as e:
            kept = await asyncio.to_thread(gitview.discard, self.cfg, name)
            self.incident(
                name,
                turn,
                "diverged",
                f"the view was not brought up to date ({e}); its work is kept in {kept}",
            )
            return await asyncio.to_thread(gitview.prepare, self.cfg, name)

    async def _run_turn(self, spec: AgentSpec, row: dict, prompt: str, notes: list[dict], cause: str) -> None:
        name, lim = spec.name, self.cfg.limits
        adapter = mods.harness.get(spec.harness)
        turn = row["turns"] + 1
        resume = bool(row["session_id"])
        session = row["session_id"] or adapter.new_session()
        dirs = [str(self.notes_dir)] if self.cfg.session.notes else []
        views = sandbox.on(self.cfg)  # a sandboxed agent works in a git repository of its own
        wt = await self._view(name, turn) if views else self.cfg.worktree(name)
        ctx = TurnContext(str(wt / ".git") if views else self.git_dir, dirs, lim, self._guarded(spec))
        argv = adapter.argv(spec, prompt, session, resume, ctx)
        more = {k: str(v) for fn in mods.env.each(self.cfg.mods) for k, v in (fn(self, spec) or {}).items()}
        token = self.token(name)
        env = {
            **os.environ, **more,
            "SWARM_URL": self.url, "SWARM_TOKEN": token, "SWARM_AGENT": name,
            "SWARM_DATA_DIR": str(self.cfg.data_dir),
            "SWARM_GUARD_DIRS": os.pathsep.join(dirs), "SWARM_GUARD_RULES": ",".join(self.cfg.sandbox.guard_rules),
            "SWARM_WORKTREE": str(wt),
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
        }  # fmt: skip
        if sandbox.on(self.cfg):
            home = self.cfg.data_dir / "homes" / name  # the harness keeps its sessions here between turns
            home.mkdir(parents=True, exist_ok=True)
            inside = {
                **more, "SWARM_URL": sandbox.url(self.cfg, self.url), "SWARM_AGENT": name, "HOME": str(home),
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
                self.retry.add(name)
                self.not_before[name] = time.time() + 60
                self.db.x("UPDATE agents SET state='idle', note='no host is up' WHERE name=?", name)
                return
            inside = {
                k: v
                for k, v in env.items()
                if k.startswith("SWARM_") and k not in ("SWARM_TOKEN", "SWARM_WORKTREE")
            }
            inside["SWARM_URL"] = sandbox.url(self.cfg, self.url)
            argv = self.hosts.wrap(host, name, argv, {**more, **inside})
        started = time.time()
        self.db.x("UPDATE agents SET state='running', note='', turn_started=? WHERE name=?", started, name)
        events: list[tuple] = [(started, name, turn, "prompt", prompt)]
        total = Parsed()
        tail: deque[str] = deque(maxlen=20)  # the harness's last own lines, for telling failures apart
        chaos = looped = False
        cut = ""  # why the harness was stopped for using up a limit (not a failure of the agent)
        seen: dict[
            str, tuple[int, int]
        ] = {}  # tokens of each call so far, for harnesses that say it as they go
        charged = dict.fromkeys(("tokens_in", "tokens_out", "usd", "estimated"), 0)
        price = self.cfg.prices.get(spec.model)
        charged_at = 0.0
        repeats: Counter = Counter()
        tools, tool_seconds, tool_started = 0, 0.0, None
        scripted = adapter.prompt_on_stdin
        piped = scripted or bool(host)
        self.emit("turn_start", agent=name, turn=turn, prompt=prompt)
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(wt), env=env,
            stdin=asyncio.subprocess.PIPE if piped else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            limit=2**24, start_new_session=True,
        )  # fmt: skip
        self.procs[name] = proc
        if piped:
            if host:
                proc.stdin.write(f"{token}\n".encode())
            if scripted:
                proc.stdin.write(prompt.encode())
            proc.stdin.close()

        def flush() -> None:
            self.db.many(
                "INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)",
                [(*e[:4], self.mask(e[4])) for e in events],
            )
            events.clear()

        def charge(final: bool = False) -> None:
            """Add what this turn has used so far to the agent's totals, so limits see it as it happens."""
            nonlocal charged_at
            charged_at = time.time()
            spent, _ = self._turn_usage(adapter, row, resume, total, seen, price, final)
            if any(spent[k] != charged[k] for k in charged):
                self.db.x(
                    "UPDATE agents SET tokens_in=tokens_in+?, tokens_out=tokens_out+?, usd=usd+?, "
                    "estimated=estimated OR ? WHERE name=?",
                    *(spent[k] - charged[k] for k in ("tokens_in", "tokens_out", "usd")), spent["estimated"], name,
                )  # fmt: skip
                charged.update({k: spent[k] for k in charged})

        async def pump() -> None:
            nonlocal tools, tool_seconds, tool_started, looped, cut
            with open(self.cfg.data_dir / "logs" / f"{name}.jsonl", "ab") as raw:  # noqa: ASYNC230 - small local appends
                while True:
                    try:
                        line = await proc.stdout.readline()
                    except ValueError:  # one line larger than the stream limit: skip it
                        continue
                    if not line:
                        break
                    raw.write(self.mask(line.decode(errors="replace")).encode())
                    now = time.time()
                    p = adapter.parse(line.decode(errors="replace").strip())
                    if p.tool_started:
                        tool_started = tool_started or now
                    for kind, text in p.events:
                        events.append((now, name, turn, kind, text))
                        if kind == "output":  # the harness's own words, never the agent's tool results
                            tail.append(text)
                        if kind == "tool":
                            tools += 1
                            tool_started = tool_started or now
                            repeats[text] += 1
                            if repeats[text] == lim.max_repeats:  # the agent is going round in circles
                                looped = True
                                self.incident(name, turn, "loop", text)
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
                    total.cached_in += p.cached_in
                    total.compactions += p.compactions
                    total.done = total.done or p.done
                    total.error = p.error or total.error
                    if p.running:
                        seen[p.running[0]] = p.running[1:]
                    if (p.running or p.tokens_in or p.tokens_out or p.usd) and now - charged_at >= 2:
                        charge()
                        if not cut and (
                            cut := self._exhausted(self.db.agent(name)) or self._over_cap(charged)
                        ):
                            kill(proc)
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
            cut = f"turn timed out after {lim.turn_timeout_minutes:g} min"
            self.incident(name, turn, "timeout", cut)
        finally:
            if saboteur:
                saboteur.cancel()
            await stop(proc)
            self.procs.pop(name, None)
        if host:
            await self.hosts.collect(host, name, turn)
        if views:
            try:
                await asyncio.to_thread(gitview.collect, self.cfg, name)
            except SwarmError as e:
                self.incident(name, turn, "diverged", f"the branch in the sandbox was not taken: {e}")

        ok = proc.returncode == 0 and not cut and (total.done or not adapter.reports_done)
        now_row = self.db.agent(name)
        hold = now_row["hold"]
        # Keep a tripwire's reason for pausing, and the reason an agent left.
        note = now_row["note"] if hold in ("paused", "retired") else ""
        self.retry.discard(name) if ok else self.retry.add(name)
        if ok:
            self.failures[name] = self.rate_hits = 0
            board.delivered(self.db, name, notes)
        elif hold == "retired":
            pass
        elif hold == "stopped":
            note = "stopped by the operator"
        elif chaos:
            note = "turn killed by chaos injection"
        elif cut:  # it ran out of time or budget: what it did is kept, and it is no failure
            note = cut
        else:
            note = (
                f"turn stopped as a loop: the same tool call {lim.max_repeats} times" if looped
                else total.error or f"harness exited with code {proc.returncode}"
            )  # fmt: skip
            failure = Failure()
            if not looped and hasattr(adapter, "classify"):
                failure = adapter.classify(f"{total.error}\n" + "\n".join(tail))
            if failure.kind == "login":
                note = f"not logged in to {spec.harness}: log in again, then `swarm resume all`. Last: {note}"
                self.pause_run(name, turn, note)
            elif failure.kind == "rate":
                self.back_off(name, turn, failure.wait, note)
            else:
                self.failures[name] += 1
                self.not_before[name] = time.time() + 20 * 3 ** (self.failures[name] - 1)  # 20 s, then 60 s
                if self.failures[name] >= MAX_FAILURES:
                    self.db.x("UPDATE agents SET hold='paused' WHERE name=? AND hold=''", name)
                    self.failure_paused.add(name)
                    note = f"paused after {MAX_FAILURES} failed turns in a row. Last: {note}"
        if note and not ok:
            events.append((time.time(), name, turn, "error", note))
        flush()

        charge(final=True)
        spent, sess = self._turn_usage(adapter, row, resume, total, seen, price, final=True)
        # A session is adopted only after a good turn (or a timeout, where real work may exist), so a
        # turn that failed at startup is retried from the kickoff prompt. With fresh_every set, the
        # session is dropped after that many turns and the agent restarts from its notes.
        session_id = (total.session_id or session) if ok or cut else row["session_id"]
        session_turns = row["session_turns"] + 1 if session_id else 0
        fresh = self.cfg.session.fresh_every
        if fresh and session_turns >= fresh:
            session_id, session_turns, sess = "", 0, dict.fromkeys(sess, 0)
        self.db.x(
            "UPDATE agents SET state='idle', note=?, session_id=?, session_turns=?, turns=turns+1, "
            "turn_started=NULL, sess_in=?, sess_out=?, sess_cached=?, sess_usd=? WHERE name=?",
            note, session_id, session_turns, *sess.values(), name,
        )  # fmt: skip
        self.db.x(
            "INSERT INTO turns(agent, turn, started, ended, ok, cause, tokens_in, tokens_out, usd, tools, "
            "tool_seconds, compactions, error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            name, turn, started, time.time(), int(ok), cause, spent["tokens_in"], spent["tokens_out"],
            spent["usd"], tools, tool_seconds, total.compactions, "" if ok else note,
        )  # fmt: skip
        self.emit("turn_end", agent=name, turn=turn, ok=ok)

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

    # ---- run lifecycle -----------------------------------------------------------------
