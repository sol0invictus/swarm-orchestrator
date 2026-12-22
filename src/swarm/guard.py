"""A guardrail for agents' tool calls: refuse, before it runs, what would write outside the agent's
worktree or move branches that are not its own.

It reads a command's words, not what they do when run, so a script, a variable or a program's own
file writes are not caught. It stops an agent's mistakes; it is not a sandbox (see sandbox.py).
Claude Code agents get it as a PreToolUse hook that runs `swarm guard`. Codex confines writes with
its own sandbox mode."""

import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

from . import mods

PREFIXES = {"sudo", "command", "exec", "time", "nohup", "env", "nice", "then", "do", "else", "!", "{", "("}
ENDS = {";", "&&", "||", "|", "&", ";;", "|&", ")", "}"}
REDIRECTS = {">", ">>", ">|", "&>", "&>>"}
WRITERS = {"rm", "rmdir", "mv", "tee", "touch", "mkdir", "chmod", "chown", "truncate", "ln", "cp", "install"}
LAST_ONLY = {"cp", "ln", "install"}  # these only write their last argument
GIT_NEVER = {"push", "switch", "worktree", "stash", "update-ref", "symbolic-ref"}
BRANCH_FLAGS = {"-d", "-D", "-f", "-m", "-M", "-c", "-C", "--delete", "--force", "--move", "--copy"}


def scratch() -> list[str]:
    """Folders that ordinary tool use writes to: the system temp dir and the caches of uv, pip and npm."""
    home, env = Path.home(), os.environ
    caches = [env.get(k) for k in ("UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache")]
    return [
        "/tmp", "/var/folders", tempfile.gettempdir(), *filter(None, caches),
        *(str(home / d) for d in (".cache/uv", ".cache/pip", ".npm", "Library/Caches/uv", "Library/Caches/pip")),
    ]  # fmt: skip


def roots(cwd: Path, extra: list[str]) -> list[Path]:
    """Where an agent may write: its worktree, the folders it was given, and scratch space. A scratch
    folder that holds the worktree itself does not count, or it would open the other agents' copies."""
    here = Path(os.path.realpath(cwd))
    spare = [Path(os.path.realpath(p)) for p in scratch()]
    return [here, *(Path(os.path.realpath(p)) for p in extra), *(p for p in spare if p not in here.parents)]


def inside(path: str, here: Path, allowed: list[Path]) -> bool:
    """True if `path` is in an allowed folder, or cannot be judged (a variable or a substitution)."""
    if "$" in path or "`" in path or path.startswith("/dev/"):
        return True
    full = Path(os.path.realpath(here / os.path.expanduser(path)))
    return any(full == root or root in full.parents for root in allowed)


def _is_branch(name: str, here: Path) -> bool:
    cmd = ["git", "-C", str(here), "rev-parse", "-q", "--verify", f"refs/heads/{name}"]
    return subprocess.run(cmd, capture_output=True, check=False).returncode == 0


def _git(words: list[str], here: Path, allowed: list[Path]) -> str:
    args = words[1:]
    while args and args[0].startswith("-"):  # options before the subcommand
        flag = args.pop(0)
        if flag in ("-C", "--git-dir", "--work-tree") or flag.startswith(("--git-dir=", "--work-tree=")):
            target = flag.partition("=")[2] or (args.pop(0) if args else "")
            if flag != "-C" or not inside(target, here, allowed):
                return "git may only act on your own worktree"
        elif flag == "-c" and args:
            args.pop(0)
    sub, rest = (args[0], args[1:]) if args else ("", [])
    names = [a for a in rest if not a.startswith("-")]
    if sub in GIT_NEVER:
        return f"`git {sub}` is not allowed: stay on your own branch, and hand work in with `swarm submit`"
    if sub == "branch" and BRANCH_FLAGS & set(rest):
        return "deleting, moving or forcing branches is not allowed"
    if sub == "checkout" and "--" not in rest:
        flags = {"-b", "-B", "--detach", "--orphan"} & set(rest)
        if flags or (names and _is_branch(names[0], here)):
            return "switching branches is not allowed: stay on your own branch"
    if (
        sub == "config"
        and names
        and not {"--get", "--get-all", "--list", "-l"} & set(rest)
        and len(names) > 1
    ):
        return "changing git's configuration is not allowed"
    if sub == "remote" and names and names[0] in ("add", "remove", "rm", "rename", "set-url"):
        return "changing git's remotes is not allowed"
    return ""


def check(command: str, cwd: Path, allowed: list[Path], rule: str = "") -> str:
    """Why this shell command is refused, or '' if it may run. `rule` limits it to the built-in rule
    "writes" or "git"."""
    want = rule in ("", "writes")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return ""  # not something this can read; the harness's own rules still apply
    here, words, out = cwd, [], "that would write outside your worktree: work inside it"
    for i, token in enumerate([*tokens, ";"]):
        if token in REDIRECTS:
            if want and i + 1 < len(tokens) and not inside(tokens[i + 1], here, allowed):
                return out
        elif token not in ENDS:
            words.append(token)
            continue
        while words and (words[0] in PREFIXES or ("=" in words[0] and not words[0].startswith("-"))):
            words.pop(0)
        name, args = (Path(words[0]).name, words[1:]) if words else ("", [])
        paths = [a for a in args if not a.startswith("-")]
        if name == "cd" and paths:
            if want and not inside(paths[0], here, allowed):
                return "leaving your worktree is not allowed: work inside it"
            here = Path(os.path.realpath(here / os.path.expanduser(paths[0])))
        elif name == "git":
            why = _git(words, here, allowed) if rule in ("", "git") else ""
            if why:
                return why
        elif name in ("bash", "sh", "zsh") and "-c" in args and args.index("-c") + 1 < len(args):
            why = check(args[args.index("-c") + 1], here, allowed, rule)
            if why:
                return why
        elif (
            name in WRITERS
            and want
            and not all(inside(p, here, allowed) for p in (paths[-1:] if name in LAST_ONLY else paths))
        ):
            return out
        words = []
    return ""


def worktree(cwd: Path) -> Path:
    """The worktree an agent in `cwd` belongs to. A harness keeps the directory an agent moved into
    between commands, so the current directory is not the worktree once the agent has used `cd`."""
    top = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    return Path(os.environ.get("SWARM_WORKTREE") or top.stdout.strip() or cwd)


@mods.guard("writes")
def writes(call: dict, allowed: list[Path], cwd: Path) -> str:
    """Nothing is written outside the worktree and the folders the agent was given."""
    args = call.get("tool_input") or {}
    if call.get("tool_name") == "Bash":
        return check(str(args.get("command") or ""), cwd, allowed, "writes")
    path = args.get("file_path") or args.get("notebook_path")
    return (
        "that file is outside your worktree: work inside it"
        if path and not inside(str(path), cwd, allowed)
        else ""
    )


@mods.guard("git")
def git(call: dict, allowed: list[Path], cwd: Path) -> str:
    """Git stays on the agent's own branch and worktree."""
    if call.get("tool_name") != "Bash":
        return ""
    return check(str((call.get("tool_input") or {}).get("command") or ""), cwd, allowed, "git")


def apply(call: dict, allowed: list[Path], cwd: Path, rules: list[str]) -> str:
    """Why the named rules refuse a tool call, or ''. A name this process does not know is skipped."""
    for name in rules:
        if name in mods.guard.items and (why := mods.guard.get(name)(call, allowed, cwd)):
            return why
    return ""


def unknown(rules: list[str]) -> list[str]:
    """The rules a mod provides: only the controller, which has loaded the mod, can apply them."""
    return [name for name in rules if name not in mods.guard.items]


def verdict(
    call: dict, cwd: Path, extra: list[str], root: Path | None = None, rules: list[str] | None = None
) -> str:
    """Why a tool call is refused, or ''. `call` is what Claude Code hands a PreToolUse hook; `cwd` is
    where the command would run and `root` the agent's worktree (`cwd`, if not given). `rules` names the
    guard rules to apply (all built-in ones if not given)."""
    return apply(call, roots(root or cwd, extra), cwd, mods.guard.names(()) if rules is None else rules)


def settings() -> str:
    """Claude Code settings that run the guard before every command and file write."""
    hook = {"type": "command", "command": "swarm guard"}
    watch = {"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit", "hooks": [hook]}
    return json.dumps({"hooks": {"PreToolUse": [watch]}})
