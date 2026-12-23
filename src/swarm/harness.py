"""Harness adapters: how to start one turn of Claude Code or Codex and read its event stream.

An adapter builds the command line for a turn and turns each stdout line into transcript
events, token usage and the session id used to resume the next turn. It is a class registered
with `@mods.harness("<name>")` that has:

    new_session() -> str                 the id of a new session, or "" if the harness assigns it
    argv(spec, prompt, session, resume, ctx) -> list[str]
    parse(line) -> Parsed                one line of its output
    reports_cost                         false if the harness gives tokens but no dollars: cost is then tokens x `[prices]`
    running_totals                       which of tokens_in, tokens_out, usd it reports per session, not per turn
    binary                               the program whose version the run's manifest records, or ""
    prompt_on_stdin                      true if the prompt is piped in, not passed in argv
    reports_done                         true if `parse` says when a turn ended well; else exit code 0 is enough
    check(spec) -> str                   optional: what is wrong with an agent's settings, or ""
    guards                               optional: true if `argv` runs the guard when ctx.guard is set
    classify(text) -> Failure            what a failed turn's error and output tail mean (see Failure)
"""

import json
import re
import time
import uuid
from dataclasses import dataclass, field

from . import guard, mods
from .config import AgentSpec, Limits


@dataclass
class TurnContext:
    git_dir: str  # the repo's .git directory; worktree commits are written there
    extra_dirs: list[str]  # other directories the agent may write (its notes directory)
    limits: Limits
    guard: bool = False  # refuse commands and writes that leave the worktree (guard.py)


@dataclass
class Parsed:
    events: list[tuple[str, str]] = field(default_factory=list)  # (kind, text) for the transcript
    session_id: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cached_in: int = 0  # the part of tokens_in read from a cache
    usd: float = 0.0
    compactions: int = 0
    tool_started: bool = False  # a tool call began (for harnesses that report it only when it ends)
    done: bool = False  # the harness reported a successful end of turn
    error: str = ""
    running: tuple[str, int, int] | None = None  # (call id, tokens in, tokens out) so far in this turn


@dataclass
class Failure:
    """Why a turn failed, as far as the harness's own words say. kind is "login" (not signed in or the
    login expired: nothing will work until the operator signs in), "rate" (rate limit, usage limit or
    overloaded, or the API cannot be reached: try again later; `wait` is seconds until the reset when the output names one), or ""
    for any other failure."""

    kind: str = ""
    wait: float = 0


LOGIN = re.compile(
    r"run /login|not (?:logged|signed) in|invalid api key|authentication_error|codex login"
    r"|token (?:has )?expired|could not be refreshed|\b401\b",
    re.IGNORECASE,
)
RATE = re.compile(
    r"rate.?limit|usage limit|limit reached|too many requests|overloaded|\b429\b|\b529\b|\b503\b|try again (?:in|at)"
    r"|enotfound|econnrefused|econnreset|etimedout|eai_again|getaddrinfo|connection (?:refused|reset|error)"
    r"|could not resolve host|name or service not known|network is unreachable|unable to connect|fetch failed",
    re.IGNORECASE,
)
UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
RESET_EPOCH = re.compile(
    r"limit reached\|(\d{10})"
)  # Claude Code: "Claude AI usage limit reached|1760000000"
RESET_IN = re.compile(
    r"(?:try again|retry|resets?)(?: after)? in ((?:\d+ ?(?:second|minute|hour|day)s? ?(?:and )?)+)",
    re.IGNORECASE,
)


def classify_text(text: str) -> Failure:
    """The login check goes first: a 401 is never worth waiting out."""
    if LOGIN.search(text):
        return Failure("login")
    if not RATE.search(text):
        return Failure()
    wait = 0.0
    if m := RESET_EPOCH.search(text):
        wait = int(m.group(1)) - time.time()
    elif m := RESET_IN.search(text):
        wait = sum(int(n) * UNITS[u] for n, u in re.findall(r"(\d+) ?(second|minute|hour|day)", m.group(1)))
    return Failure("rate", max(wait, 0))


class Classifies:
    def classify(self, text: str) -> Failure:
        return classify_text(text)


def _clip(value, n: int = 1500) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= n else text[:n] + f" ... [{len(text) - n} more chars]"


def _tokens_in(usage: dict) -> int:
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return sum(usage.get(k, 0) for k in keys)


@mods.harness("claude")
class Claude(Classifies):
    binary, prompt_on_stdin, reports_done, guards = "claude", False, True, True
    running_totals = frozenset(
        {"usd"}
    )  # total_cost_usd covers the whole resumed session; tokens are per call

    def new_session(self) -> str:
        return str(uuid.uuid4())  # Claude Code lets the caller choose the session id

    def argv(self, spec: AgentSpec, prompt: str, session: str, resume: bool, ctx: TurnContext) -> list[str]:
        a = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose"]
        a += ["--resume", session] if resume else ["--session-id", session]
        a += ["--permission-mode", spec.permission_mode]
        if spec.allowed_tools:
            a += ["--allowedTools", ",".join(spec.allowed_tools)]
        if spec.model:
            a += ["--model", spec.model]
        if ctx.limits.max_usd_per_turn:
            a += ["--max-budget-usd", str(ctx.limits.max_usd_per_turn)]
        for d in ctx.extra_dirs:
            a += ["--add-dir", d]
        if ctx.guard:
            a += ["--settings", guard.settings()]
        return a + spec.extra_args

    def parse(self, line: str) -> Parsed:
        p = Parsed()
        try:
            ev = json.loads(line)
        except ValueError:
            p.events.append(("output", _clip(line)))
            return p
        kind = ev.get("type")
        p.session_id = ev.get("session_id") or ""
        if kind in ("assistant", "user"):
            if kind == "assistant" and (u := ev.get("message", {}).get("usage")):
                p.running = (ev["message"].get("id", ""), _tokens_in(u), u.get("output_tokens", 0))
            content = ev.get("message", {}).get("content", [])
            for block in content if isinstance(content, list) else []:
                t = block.get("type")
                if t == "text":
                    p.events.append(("text", block["text"]))
                elif t == "tool_use":
                    p.events.append(("tool", f"{block.get('name')} {_clip(block.get('input'), 600)}"))
                elif t == "tool_result":
                    p.events.append(("tool_result", _clip(block.get("content"))))
        elif kind == "system" and ev.get("subtype") == "compact_boundary":
            p.compactions = 1
            p.events.append(("output", "context compacted"))
        elif kind == "result":
            u = ev.get("usage") or {}
            p.tokens_in = _tokens_in(u)
            p.tokens_out = u.get("output_tokens", 0)
            p.cached_in = u.get("cache_read_input_tokens", 0)
            p.usd = ev.get("total_cost_usd") or 0.0
            if ev.get("is_error"):
                p.error = _clip(ev.get("result") or ev.get("subtype") or "error", 500)
            else:
                p.done = True
        return p


@mods.harness("codex")
class Codex(Classifies):
    binary, prompt_on_stdin, reports_done, guards = "codex", False, True, True
    reports_cost = False
    running_totals = frozenset(
        {"tokens_in", "tokens_out", "cached_in"}
    )  # usage covers the whole resumed thread

    def new_session(self) -> str:
        return ""  # Codex assigns the thread id; it arrives in the event stream

    def argv(self, spec: AgentSpec, prompt: str, session: str, resume: bool, ctx: TurnContext) -> list[str]:
        # In a worktree, commits write to the main repo's .git, and the board is on localhost,
        # so the workspace sandbox needs those writable roots and network access.
        cfg = [
            "-c", f'sandbox_mode="{spec.sandbox}"',
            "-c", "sandbox_workspace_write.network_access=true",
            "-c", f"sandbox_workspace_write.writable_roots={json.dumps([ctx.git_dir, *ctx.extra_dirs])}",
        ]  # fmt: skip
        a = (
            ["codex", "exec"]
            + (["resume", session] if resume else [])
            + ["--json", "--skip-git-repo-check"]
            + cfg
        )
        if ctx.guard:
            a += guard.codex_args()
        if spec.model:
            a += ["-m", spec.model]
        return a + spec.extra_args + [prompt]

    def parse(self, line: str) -> Parsed:
        p = Parsed()
        try:
            ev = json.loads(line)
        except ValueError:
            p.events.append(("output", _clip(line)))
            return p
        kind = ev.get("type")
        if kind == "thread.started":
            p.session_id = ev.get("thread_id") or ""
        elif kind == "item.started":
            p.tool_started = ev.get("item", {}).get("type") == "command_execution"
        elif kind == "item.completed":
            item = ev.get("item", {})
            t = item.get("type")
            if t == "agent_message":
                p.events.append(("text", item.get("text", "")))
            elif t == "command_execution":
                p.events.append(("tool", _clip(item.get("command"), 600)))
                p.events.append(("tool_result", _clip(item.get("aggregated_output", ""))))
            elif t == "error":
                p.events.append(("output", _clip(item.get("message", ""))))
            elif t != "reasoning":
                p.events.append(("tool", _clip(item, 600)))
                p.events.append(("tool_result", ""))
        elif kind == "turn.completed":
            u = ev.get("usage") or {}
            p.tokens_in = u.get("input_tokens", 0)
            p.tokens_out = u.get("output_tokens", 0)
            p.cached_in = u.get("cached_input_tokens", 0)
            p.done = True
        elif kind in ("turn.failed", "error"):
            p.error = _clip(ev.get("error") or ev.get("message") or "error", 500)
        return p


@mods.harness("command")
class Command(Classifies):
    """Runs a shell command with the prompt on stdin. For scripted tests of the plumbing."""

    binary, prompt_on_stdin, reports_done = "", True, False
    running_totals: frozenset[str] = frozenset()

    def check(self, spec: AgentSpec) -> str:
        return "" if spec.command else "the command harness needs a command"

    def new_session(self) -> str:
        return "command"

    def argv(self, spec: AgentSpec, prompt: str, session: str, resume: bool, ctx: TurnContext) -> list[str]:
        return ["bash", "-c", spec.command]

    def parse(self, line: str) -> Parsed:
        return Parsed(events=[("output", _clip(line))])
