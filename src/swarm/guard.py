"""A guardrail for agents' tool calls: refuse, before it runs, what would write outside the agent's
worktree or move branches that are not its own.

It reads a command's words, not what they do when run, so a script, a variable or a program's own
file writes are not caught. It stops an agent's mistakes; it is not a sandbox (see sandbox.py).
Claude Code and Codex agents get it as a PreToolUse hook that runs `swarm guard`; Codex also keeps
its own sandbox mode."""

import json
import os
import re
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
KILL_BY_NAME = {"pkill", "killall", "killall5"}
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


def _runs_string(flag: str) -> bool:
    """`-c`, or a bundle of short options that ends in it, like Codex's `-lc`."""
    return flag.startswith("-") and not flag.startswith("--") and flag.endswith("c")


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
        elif (
            name in ("bash", "sh", "zsh")
            and (at := next((i for i, a in enumerate(args) if _runs_string(a)), -1)) >= 0
        ):
            why = check("".join(args[at + 1 : at + 2]), here, allowed, rule)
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


def simple_commands(command: str) -> list[tuple[list[str], list[str]]]:
    """Each simple command in a shell command line as (leading prefixes like `sudo`, the words after them)."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    found, words = [], []
    for token in [*tokens, ";"]:
        if token not in ENDS:
            words.append(token)
            continue
        lead = 0
        while lead < len(words) and (
            words[lead] in PREFIXES or ("=" in words[lead] and not words[lead].startswith("-"))
        ):
            lead += 1
        if words[lead:]:
            found.append((words[:lead], words[lead:]))
        words = []
    return found


def executed(command: str) -> str:
    """The command's words that would run: a `swarm` command keeps its subcommand, not its quoted text."""
    found = simple_commands(command)
    if not found:
        return command
    return " ; ".join(" ".join(lead + (w[:2] if Path(w[0]).name == "swarm" else w)) for lead, w in found)


def worktree(cwd: Path) -> Path:
    """The worktree an agent in `cwd` belongs to. A harness keeps the directory an agent moved into
    between commands, so the current directory is not the worktree once the agent has used `cd`."""
    top = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    return Path(os.environ.get("SWARM_WORKTREE") or top.stdout.strip() or cwd)


SHELLS = {"Bash", "shell", "shell_command", "exec_command", "local_shell"}  # Claude Code's and Codex's names
PATCH_FILES = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)


def command_of(call: dict) -> str | None:
    """The shell command a tool call runs, or None if it is not a shell call."""
    if call.get("tool_name") not in SHELLS:
        return None
    args = call.get("tool_input") or {}
    command = args.get("command") or args.get("cmd") or ""
    return shlex.join(map(str, command)) if isinstance(command, list) else str(command)


def written_files(call: dict) -> list[str]:
    """The files a file tool call writes: Claude Code's edit tools, or the files in a Codex patch."""
    args = call.get("tool_input") or {}
    if call.get("tool_name") == "apply_patch":
        return PATCH_FILES.findall(str(args.get("command") or args.get("input") or args.get("patch") or ""))
    return [str(p) for p in (args.get("file_path") or args.get("notebook_path"),) if p]


@mods.guard("writes")
def writes(call: dict, allowed: list[Path], cwd: Path) -> str:
    """Nothing is written outside the worktree and the folders the agent was given."""
    if (command := command_of(call)) is not None:
        return check(command, cwd, allowed, "writes")
    if any(not inside(path.strip(), cwd, allowed) for path in written_files(call)):
        return "that file is outside your worktree: work inside it"
    return ""


@mods.guard("git")
def git(call: dict, allowed: list[Path], cwd: Path) -> str:
    """Git stays on the agent's own branch and worktree."""
    command = command_of(call)
    return "" if command is None else check(command, cwd, allowed, "git")


@mods.guard("kills")
def kills(call: dict, allowed: list[Path], cwd: Path) -> str:
    """No process is killed by name or pattern: that reaches processes the agent did not start."""
    command = command_of(call)
    if any(Path(w[0]).name in KILL_BY_NAME for _, w in simple_commands(command or "")):
        return "killing processes by name or pattern is not allowed: it can stop other agents' work"
    return ""


def _words(call: dict) -> list[str]:
    """What a tool call names: the words of a shell command, or the paths a file tool is given."""
    if (command := command_of(call)) is None:
        args = call.get("tool_input") or {}
        return [str(args[k]) for k in ("file_path", "notebook_path", "path") if args.get(k)] + written_files(
            call
        )
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return []


@mods.guard("data")
def data(call: dict, allowed: list[Path], cwd: Path) -> str:
    """The run's data folder (its database, the other agents' worktrees) is closed: it is neither read
    nor written, except the agent's own folders in it. Needs `SWARM_DATA_DIR`, which the controller sets."""
    if not os.environ.get("SWARM_DATA_DIR"):
        return ""
    closed = Path(os.path.realpath(os.environ["SWARM_DATA_DIR"]))
    for word in _words(call):
        if "$" in word or "`" in word or not word.strip("-"):
            continue
        full = Path(os.path.realpath(cwd / os.path.expanduser(word.partition("=")[2] or word)))
        if (full == closed or closed in full.parents) and not any(
            full == a or a in full.parents for a in allowed
        ):
            return "the run's data folder is closed to agents: use the `swarm` command"
    return ""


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


def codex_args() -> list[str]:
    """Codex options that run the guard before every command and patch. Codex asks to trust a hook
    before it runs one, which a run without a person cannot answer, so the trust check is skipped."""
    hook = 'hooks.PreToolUse=[{matcher="*",hooks=[{type="command",command="swarm guard"}]}]'
    return ["--dangerously-bypass-hook-trust", "-c", hook]
