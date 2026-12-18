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

PREFIXES = {"sudo", "command", "exec", "time", "nohup", "env", "nice", "then", "do", "else", "!", "{", "("}
ENDS = {";", "&&", "||", "|", "&", ";;", "|&", ")", "}"}
REDIRECTS = {">", ">>", ">|", "&>", "&>>"}
WRITERS = {"rm", "rmdir", "mv", "tee", "touch", "mkdir", "chmod", "chown", "truncate", "ln", "cp", "install"}
LAST_ONLY = {"cp", "ln", "install"}  # these only write their last argument
GIT_NEVER = {"push", "switch", "worktree", "stash", "update-ref", "symbolic-ref"}
BRANCH_FLAGS = {"-d", "-D", "-f", "-m", "-M", "-c", "-C", "--delete", "--force", "--move", "--copy"}


def roots(cwd: Path, extra: list[str]) -> list[Path]:
    """Where an agent may write: its worktree, the folders it was given, and scratch space. A scratch
    folder that holds the worktree itself does not count, or it would open the other agents' copies."""
    here = Path(os.path.realpath(cwd))
    scratch = [Path(os.path.realpath(p)) for p in ("/tmp", "/var/folders", tempfile.gettempdir())]
    return [here, *(Path(os.path.realpath(p)) for p in extra), *(p for p in scratch if p not in here.parents)]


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


def check(command: str, cwd: Path, allowed: list[Path]) -> str:
    """Why this shell command is refused, or '' if it may run."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return ""  # not something this can read; the harness's own rules still apply
    here, words, out = cwd, [], "that would write outside your worktree: work inside it"
    for i, token in enumerate([*tokens, ";"]):
        if token in REDIRECTS:
            if i + 1 < len(tokens) and not inside(tokens[i + 1], here, allowed):
                return out
        elif token not in ENDS:
            words.append(token)
            continue
        while words and (words[0] in PREFIXES or ("=" in words[0] and not words[0].startswith("-"))):
            words.pop(0)
        name, args = (Path(words[0]).name, words[1:]) if words else ("", [])
        paths = [a for a in args if not a.startswith("-")]
        if name == "cd" and paths:
            if not inside(paths[0], here, allowed):
                return "leaving your worktree is not allowed: work inside it"
            here = Path(os.path.realpath(here / os.path.expanduser(paths[0])))
        elif name == "git":
            why = _git(words, here, allowed)
            if why:
                return why
        elif name in ("bash", "sh", "zsh") and "-c" in args and args.index("-c") + 1 < len(args):
            why = check(args[args.index("-c") + 1], here, allowed)
            if why:
                return why
        elif name in WRITERS and not all(
            inside(p, here, allowed) for p in (paths[-1:] if name in LAST_ONLY else paths)
        ):
            return out
        words = []
    return ""


def verdict(call: dict, cwd: Path, extra: list[str]) -> str:
    """Why a tool call is refused, or ''. `call` is what Claude Code hands a PreToolUse hook."""
    allowed, args = roots(cwd, extra), call.get("tool_input") or {}
    if call.get("tool_name") == "Bash":
        return check(str(args.get("command") or ""), cwd, allowed)
    path = args.get("file_path") or args.get("notebook_path")
    if path and not inside(str(path), cwd, allowed):
        return "that file is outside your worktree: work inside it"
    return ""


def settings() -> str:
    """Claude Code settings that run the guard before every command and file write."""
    hook = {"type": "command", "command": "swarm guard"}
    watch = {"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit", "hooks": [hook]}
    return json.dumps({"hooks": {"PreToolUse": [watch]}})
