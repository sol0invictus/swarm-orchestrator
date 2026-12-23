"""Extension points. Everything a run can do differently is registered here, the built-in choices
included, so a mod is on the same footing as the code that ships.

A mod is a Python file or module named in `[run] mods`. Importing it registers its parts with the
decorators below. What it registers is used only by runs that name the mod, so one process (the
hub, a study) can hold runs with different mods.

Named choices, picked in the config by name:

    @mods.harness("aider")            class with new_session, argv, parse     agents: harness
    @mods.claim("lottery")            class like protocols.Claim              org.claim
    @mods.decision_rule("two-thirds", how="...")   fn(d, cast, tally)         decide.rule
    @mods.stop_when("score-reached")  fn(ctl) -> reason or ""                 run.stop_when
    @mods.comms("pairs", who="...")   fn(tree, agent) -> (reach, channels)    org.comms
    @mods.assign("peers", whom="...") fn(tree, agent) -> set of agents        org.assign
    @mods.review_by("senior")         fn(tree, author, reviewers, models) -> list  org.review_by
    @mods.notify("digest")            fn(agent, author, channel, direct) -> bool   notify.policy
    @mods.sandbox("bwrap")            fn like sandbox.docker                  sandbox.kind
    @mods.recall("embed", how="...")  fn(query, docs) -> the matching docs, best first   session.recall
    @mods.guard("no-secrets")         fn(call, roots, cwd) -> why refused, or ""   sandbox.guard_rules
    @mods.judge("rubric")             fn(ctl, diff, criteria, subs) -> (accept, why)   merge.judge_kind
    @mods.gate("lint")                async fn(mq, candidate) -> why or ""    merge.checks, merge.steps
                                      (mergeq.Candidate: start, sha, subs; mq.run(command, sha) runs a
                                      command on an export of a commit)
    @mods.hire("seniors", vote=False) fn(ctl, me) -> why me may not hire, or ""   org.hire
    @mods.fire("peers", whom="...")   fn(ctl, me) -> the agents me may retire     org.fire
                                      (vote=True puts a hire or a retirement to the swarm first)
    @mods.voters("managers")          fn(tree, opener) -> who votes           decide.voters
    @mods.action("retire")            fn(ctl, agent, rule, text)              tripwires: action
    mods.kind("risk")(None)           a kind of board note, `swarm post --kind risk`
    @mods.tool("standups")            fn(run, ...) -> text or data; an MCP tool, typed by its signature and
                                      described by its docstring. A name the swarm already has (`status`,
                                      `say`, `wait`, ...) is replaced; `mods.tool.get(name, ())` is the
                                      swarm's own, to wrap. The operator's `swarm wait|set|link|command` use them too.

Parts that are on in every run that names the mod:

    @mods.on("turn_end")              fn(ctl, **what happened); see EVENTS
    @mods.rule("post")                fn(ctl, me, **the action) -> why the agent may not, or "", or a dict of
                                      replacement values for the action's arguments; see ACTIONS
    @mods.kickoff                     fn(ctl, spec) -> text added to an agent's instructions
    @mods.each_turn                   fn(ctl, spec, row) -> text added to every turn's prompt
    @mods.prompt                      fn(ctl, spec, prompt, cause) -> the prompt to send instead
    @mods.wake                        fn(ctl, spec, row) -> true to give an idle agent a turn now
    @mods.budget                      fn(ctl, row) -> why this agent may run no more turns, or ""
    @mods.busy                        fn(ctl) -> true while the mod has work going, so the run is not quiet
    @mods.env                         fn(ctl, spec) -> variables added to the agent's environment
    @mods.check                       fn(cfg) -> what is wrong with the config, or ""
    mods.section("standup", "text with {{placeholders}}")   an instruction of the mod's own, which
                                      `[run] prompts` can replace; `ctl.text("standup", ...)` fills it in
    mods.secret(r"corp-key-([a-z0-9]{12,})")   a pattern for values that are masked in incidents, logs and exports
    @mods.metrics                     fn(db) -> numbers added to the run's metrics
    @mods.api                         fn(app, ctx) adds HTTP routes; ctx has cfg, db, ctl, who, operator
    @mods.command("standup", usage="standup <text>", help="...")   fn(ctl, me, args) -> text
                                      agents run it as `swarm standup ...`
                                      (operator=True: only the operator may run it; `swarm command`)
    @mods.panel("standups", title="Standups")   fn(ctl) -> HTML for a dashboard tab
    mods.table("CREATE TABLE IF NOT EXISTS ...", name="standups", times=["ts"])

A function a mod registers runs behind one boundary (Hook.each): if it raises, its answer is taken
as none (no text, no vote, not busy), the first failure of each mod at each point is logged with its
traceback and recorded as an incident of the run, and later ones are only counted. A `check` that
raises refuses the config.

A mod is known by its resolved path (or its module name), so two projects may each have a
`standup.py`; a file that changed since it was loaded is loaded again. A named choice has one
owner in a process, which may hold several runs: a second mod that registers a name another mod
already provides is refused, naming that mod's file.

A mod reads its own settings from `cfg.mod.get("<its name>", {})`, the `[mod.<name>]` table. What it
must remember while a run is live goes in `ctl.state`, a dict of the run's own, not in a global:
one process can hold several runs. `swarm mods [files]` lists every part and who provides it."""

import hashlib
import importlib
import importlib.util
import json
import logging
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)
CORE = "swarm"  # the owner of everything that ships
BUILT_IN = (
    "harness",
    "board",
    "org",
    "protocols",
    "sandbox",
    "guard",
    "controller",
    "upkeep",
    "memory",
    "lessons",
    "learn",
    "mergeq",
    "reviewing",
    "gatejudge",
    "mcp_server",
)  # modules that register parts
EVENTS = {
    "run_start": "ctl",
    "run_end": "ctl, reason",
    "tick": "ctl; about once a second while the run is live",
    "turn_start": "ctl, agent, turn, prompt",
    "turn_end": "ctl, agent, turn, ok",
    "message": "ctl, message; every post and DM, system messages included",
    "task_added": "ctl, task",
    "task_claimed": "ctl, task; taken, assigned or won",
    "task_done": "ctl, task",
    "submitted": "ctl, submission",
    "withdrawn": "ctl, submission",
    "reviewed": "ctl, submission, reviewer, approve",
    "merged": "ctl, submission",
    "rejected": "ctl, submission",
    "verified": "ctl, agent, ok, sha",
    "decided": "ctl, decision",
    "agent_joined": "ctl, agent, by",
    "agent_left": "ctl, agent, by, why",
    "incident": "ctl, agent, rule, excerpt; a tripwire, a loop, a stall, a refused tool call",
    "setting": "ctl, key, was, now; the operator changed a limit of the running run",
    "overlap": "ctl, paths, agents; two agents with tasks have changed the same files, told once per pair and tasks",
}
# What an agent can do that a rule may refuse or change, with what the rule is told about it. Rules are not
# asked about the operator.
ACTIONS = {
    "post": "channel, body, kind, thread; DMs and replies too",
    "task_add": "title, body, lane",
    "claim": "task",
    "assign": "task, to",
    "done": "task, result",
    "bid": "task, turns",
    "propose": "question, options",
    "vote": "decision, choice",
    "report_to": "boss",
    "hire": "template, count",
    "fire": "agent, why",
    "submit": "title",
    "review": "submission, approve, comment",
    "verify": "ok, text",
}

_loading = CORE  # the mod whose import is running
_loaded: dict[
    str, float
] = {}  # mod key (its resolved path, or its module name) -> the file's mtime when loaded
_parts: list["Registry | Hook | Store"] = []
_failures: Counter[tuple[str, str]] = Counter()  # (mod, hook) -> how often it raised, in this process


def label(owner: str) -> str:
    """How a mod is named to people: a file by its stem, a module by its last part."""
    return Path(owner).stem if "/" in owner else owner.rsplit(".", 1)[-1]


class ModError(ValueError):
    pass


class Registry:
    """The named choices for one setting. A class is registered as one instance of it. With `override`, a
    name another mod or the swarm provides may be registered again: in a run, the one listed last wins
    (the swarm's own comes first), so a mod replaces a built-in or wraps it (`get(name, ())` is the built-in)."""

    def __init__(self, what: str, override: bool = False):
        self.what, self.override, self.stack = what, override, {}
        _parts.append(self)

    @property
    def items(self) -> dict:
        return {name: stack[-1] for name, stack in self.stack.items()}

    def __call__(self, name: str, **about):
        def add(thing):
            stack = self.stack.setdefault(name, [])
            stack[:] = [item for item in stack if item[0] != _loading]
            if stack and not self.override:  # one process may hold several runs: a name has one owner
                raise ModError(f"{self.what} {name!r} is already provided by {stack[-1][0]}")
            stack.append((_loading, thing() if isinstance(thing, type) else thing, about))
            return thing

        return add

    def _pick(self, name: str, active: tuple[str, ...] | None) -> tuple:
        stack = self.stack[name]
        if active is None:
            return stack[-1]
        listed = [item for item in stack if item[0] in (CORE, *active)]
        if not listed:
            raise KeyError(name)
        return max(listed, key=lambda item: active.index(item[0]) if item[0] in active else -1)

    def names(self, active: tuple[str, ...]) -> list[str]:
        return [n for n, stack in self.stack.items() if any(item[0] in (CORE, *active) for item in stack)]

    def get(self, name: str, active: tuple[str, ...] | None = None):
        return self._pick(name, active)[1]

    def about(self, name: str, active: tuple[str, ...] | None = None) -> dict:
        return self._pick(name, active)[2]

    def owner(self, name: str, active: tuple[str, ...] | None = None) -> str:
        return self._pick(name, active)[0]

    def check(self, name: str, active: tuple[str, ...]) -> None:
        if name not in self.names(active):
            raise ModError(f"{self.what} must be one of: {', '.join(self.names(active))}")

    def forget(self, owner: str) -> None:
        self.stack = {
            n: kept for n, stack in self.stack.items() if (kept := [i for i in stack if i[0] != owner])
        }


class Hook:
    """Functions that all run at one point. They are only reached through `each`, which guards them."""

    def __init__(self, name: str):
        self.name, self.fns = name, []
        _parts.append(self)

    def __call__(self, fn):
        self.fns.append((_loading, fn))
        return fn

    def each(self, active: tuple[str, ...], failed: Callable[[str, bool], None] | None = None) -> list:
        """The run's functions at this point, each guarded: one that raises returns None. `failed(text,
        first)` hears of every failure; `first` is true for the first of that mod at this point."""
        return [self._guarded(owner, fn, failed) for owner, fn in self.fns if owner in (CORE, *active)]

    def _guarded(self, owner: str, fn, failed) -> Callable:
        def call(*args, **kw):
            try:
                return fn(*args, **kw)
            except Exception as e:
                text = f"mod {label(owner)} failed in {self.name}: {type(e).__name__}: {e}"
                _failures[owner, self.name] += 1
                n = _failures[owner, self.name]
                if n == 1:
                    log.exception("%s; its answer is ignored", text)
                elif str(n).rstrip("0") == "1":  # 10, 100, 1000 ... times
                    log.warning("%s (%d times now)", text, n)
                if failed:
                    failed(text, n == 1)
                return None

        return call

    def forget(self, owner: str) -> None:
        self.fns = [item for item in self.fns if item[0] != owner]


class Store(Hook):
    """Things a mod declares (tables, sections, secret patterns), not functions: `each` gives them as they are."""

    def each(self, active: tuple[str, ...]) -> list:
        return [thing for owner, thing in self.fns if owner in (CORE, *active)]


harness = Registry("harness")
claim = Registry("[org] claim")
decision_rule = Registry("rule")
stop_when = Registry("[run] stop_when")
comms = Registry("[org] comms")
assign = Registry("[org] assign")
review_by = Registry("[org] review_by")
notify = Registry("notify policy")
sandbox = Registry("[sandbox] kind")
guard = Registry("[sandbox] guard_rules")
gate = Registry("[merge] steps")
judge = Registry("[merge] judge_kind")
recall = Registry("[session] recall")
hire = Registry("[org] hire")
fire = Registry("[org] fire")
voters = Registry("[decide] voters")
action = Registry("action")
kind = Registry("kind of note")
command = Registry("command")
tool = Registry("MCP tool", override=True)
panel = Registry("panel")
kickoff, each_turn, metrics, api = Hook("kickoff"), Hook("each_turn"), Hook("metrics"), Hook("api")
prompt, wake, budget, busy, env, check = (
    Hook(n) for n in ("prompt", "wake", "budget", "busy", "env", "check")
)
_events = {event: Hook(f"on {event}") for event in EVENTS}
_rules = {act: Hook(f"rule {act}") for act in ACTIONS}
_tables, _sections, _secrets = Store("table"), Store("section"), Store("secret")


def on(event: str) -> Hook:
    if event not in _events:
        raise ModError(f"no event {event!r}; the events are: {', '.join(EVENTS)}")
    return _events[event]


def handlers(event: str, active: tuple[str, ...], failed=None) -> list:
    return _events[event].each(active, failed)


def rule(act: str) -> Hook:
    if act not in _rules:
        raise ModError(f"no action {act!r}; the actions are: {', '.join(ACTIONS)}")
    return _rules[act]


def rules(act: str, active: tuple[str, ...], failed=None) -> list:
    return _rules[act].each(active, failed)


def section(name: str, text: str) -> None:
    """An instruction of the mod's own (see prompts.py), which a run's `[run] prompts` can replace."""
    _sections((name, text.strip("\n")))


def secret(pattern: str) -> None:
    """A pattern for a value that must never be stored (see redact.py); its last group is the value."""
    _secrets(pattern)


def secrets(active: tuple[str, ...]) -> list[str]:
    return _secrets.each(active)


def sections(active: tuple[str, ...]) -> dict[str, str]:
    return dict(_sections.each(active))


def describe(active: tuple[str, ...]) -> str:
    """Every extension point with what is registered on it, and by whom when it is a mod."""

    def name(owner: str, what: str) -> str:
        return what if owner == CORE else f"{what} ({label(owner)})"

    def fns(hook: Hook) -> str:
        used = [(o, fn) for o, fn in hook.fns if o in (CORE, *active)]
        return ", ".join(name(o, getattr(fn, "__name__", "") or str(fn)) for o, fn in used)

    parts = {k: v for k, v in globals().items() if isinstance(v, Registry | Hook) and not k.startswith("_")}
    lines = [
        f"{key}: " + ", ".join(name(part.owner(n, active), n) for n in part.names(active))
        for key, part in parts.items() if isinstance(part, Registry)
    ]  # fmt: skip
    lines += [f"{key}: {fns(part)}" for key, part in parts.items() if isinstance(part, Hook) and fns(part)]
    lines += [f"on {event}: {fns(hook)}" for event, hook in _events.items() if fns(hook)]
    lines += [f"rule {act}: {fns(hook)}" for act, hook in _rules.items() if fns(hook)]
    lines += [f"table: {name(o, t['name'])}" for o, t in _tables.fns if o in active]
    lines += [f"section: {name(o, s[0])}" for o, s in _sections.fns if o in active]
    return "\n".join(lines)


def table(sql: str, name: str, times: list[str] | None = None) -> None:
    """A table of the mod's own in the run's database. `times` are its timestamp columns, which a
    fork shifts along with everything else."""
    _tables({"sql": sql, "name": name, "times": times or []})


def tables(active: tuple[str, ...]) -> list[dict]:
    return _tables.each(active)


def activate(specs: list[str], base: Path) -> tuple[str, ...]:
    """Load the mods a config names (file paths relative to `base`) and return their keys: resolved
    paths for files, which is what the run's manifest records, and module names."""
    for module in BUILT_IN:
        importlib.import_module(f"swarm.{module}")
    return tuple(_load(spec, base) for spec in specs)


def _load(spec: str, base: Path) -> str:
    global _loading
    is_file = spec.endswith(".py") or "/" in spec
    key = str((base / spec).resolve()) if is_file else spec
    if key == CORE:
        raise ModError(f"mod {spec}: the name {CORE!r} is the swarm's own")
    try:
        mtime = Path(key).stat().st_mtime if is_file else 0.0
    except OSError as e:
        raise ModError(f"mod {spec} could not be loaded: {e.strerror}: {key}") from None
    if _loaded.get(key) == mtime:
        return key
    for part in _parts:  # a file that changed: what its old version registered goes
        part.forget(key)
    _loading = key
    try:
        if is_file:
            unique = f"swarm_mod_{Path(key).stem}_{hashlib.sha1(key.encode()).hexdigest()[:8]}"
            module_spec = importlib.util.spec_from_file_location(unique, key)
            module = importlib.util.module_from_spec(module_spec)
            sys.modules[module_spec.name] = module
            module_spec.loader.exec_module(module)
        else:
            importlib.import_module(key)
    except Exception as e:
        for part in _parts:
            part.forget(key)
        raise ModError(f"mod {spec} could not be loaded: {type(e).__name__}: {e}") from e
    finally:
        _loading = CORE
    _loaded[key] = mtime
    return key


def loaded() -> tuple[str, ...]:
    """Every mod this process has loaded, in the order it loaded them."""
    return tuple(_loaded)


def of(db) -> tuple[str, ...]:
    """The mods of the run in this database, loading them if this process has not yet: reports and
    exports of a finished run need them too."""
    if db.mods is None:
        specs = json.loads(db.meta("manifest", "{}")).get("config", {}).get("run", {}).get("mods", [])
        try:
            db.mods = activate(specs, Path("/"))
        except ModError as e:
            log.warning("continuing without this run's mods: %s", e)
            db.mods = ()
    return db.mods
