"""A guardrail for agents' tool calls: refuse, before it runs, what would write outside the agent's
worktree or move branches that are not its own.

The guard is a tripwire for an honest agent's mistakes, not a security boundary: it reads the words of
a command, so anything that hides a write from those words (a script, an interpreter such as
`python -c`, `sed -i`, `tar -C`, `find -delete`, a variable or a command substitution) gets past it, and
containing an agent is the job of the OS sandbox (`[sandbox] kind`, see sandbox.py).

Every rule judges the same list of simple commands (`commands`): the line is split at `;`, `&&`, `|`,
newlines and the like, wrappers such as `env`, `sudo`, `nohup`, `timeout` and `xargs` are taken off, and
the string of `sh -c`/`bash -c`/`eval` is read as commands too. A line the guard cannot read is refused.
A variable that the line itself set to a literal (`D=/tmp/x; cd $D`) is read as that value. After a `cd`
it still cannot follow, it refuses relative writes and git, which it can no longer place. Claude Code and
Codex agents get it as a PreToolUse hook that runs `swarm guard`; Codex also keeps its own sandbox mode."""

import json
import os
import re
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import mods

GRAMMAR = {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
# A wrapper runs the command after it; these are its options that take a value.
WRAPPERS = {
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"}, "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir"}, "nice": {"-n"}, "nohup": set(), "time": set(),
    "command": set(), "builtin": set(), "exec": {"-a"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "xargs": {"-n", "-I", "-L", "-P", "-d", "-E", "-s", "-a", "-J", "-R"}, "stdbuf": {"-i", "-o", "-e"},
}  # fmt: skip
POSITIONAL = {"timeout": 1}  # `timeout 10 cmd`
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&"}
READ_REDIRECTS = {"<", "<<", "<<-", "<<<", "<>", "<&"}
PUNCTUATION = "();<>|&\n"
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*\n).*?\n[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL)
DEPTH = 8  # `sh -c` inside `sh -c` ... a line deeper than this is not read

WRITERS = {
    "rm",
    "rmdir",
    "mv",
    "tee",
    "touch",
    "mkdir",
    "chmod",
    "chown",
    "truncate",
    "ln",
    "cp",
    "install",
    "rsync",
}
LAST_ONLY = {"cp", "ln", "install", "rsync"}  # these only write their last argument
TARGET_DIR = {"cp", "mv", "ln", "install"}  # `-t DIR` / `--target-directory=DIR`: they write into DIR
GIT_NEVER = {"push", "switch", "worktree", "stash", "update-ref", "symbolic-ref"}
BRANCH_FLAGS = {"-d", "-D", "-f", "-m", "-M", "-c", "-C", "--delete", "--force", "--move", "--copy"}
GIT_PLACE_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"}
GIT_RUN_ENV = re.compile(
    r"^GIT_(CONFIG_COUNT|CONFIG_PARAMETERS|EXEC_PATH|SSH|SSH_COMMAND|ASKPASS|EXTERNAL_DIFF|PROXY_COMMAND)$"
)
# Settings under which git runs a program of the setting's choosing.
GIT_RUN_KEYS = re.compile(
    r"^(core\.(hookspath|fsmonitor|sshcommand|pager|editor|askpass|gitproxy)|sequence\.editor|pager\..+"
    r"|alias\..+|filter\..+|credential\..*|include\.path|includeif\..+|diff\.external|diff\..+\.(textconv|command)"
    r"|merge\..+\.driver|gpg\.(.+\.)?program|uploadpack\..+|remote\..+\.(uploadpack|receivepack|vcs)"
    r"|protocol\..+|ssh\..+)$",
    re.IGNORECASE,
)
KILL_BY_NAME = {"pkill", "killall", "killall5"}
FIND_PIDS = {"pgrep", "pidof"}  # `kill $(pgrep x)` and `pgrep x | xargs kill` kill by name too


class Unreadable(ValueError):
    pass


@dataclass
class Simple:
    """One simple command: its words (the program first), the assignments and wrappers in front of
    it, the files its redirections write, and where it runs (None after a `cd` that cannot be followed)."""

    words: list[str]
    cwd: Path | None
    lead: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    writes: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return Path(self.words[0]).name if self.words else ""


def _tokens(command: str) -> list[str]:
    command = HEREDOC.sub(lambda m: "<< _" + m.group(3), command.replace("\\\n", " "))
    lexer = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    try:
        return list(lexer)
    except ValueError as e:
        raise Unreadable(f"the guard cannot read this command ({e}): write it more simply") from None


def _unwrap(words: list[str], cmd: Simple) -> list[str]:
    """Take off assignments, grammar words and wrappers, keeping them in `cmd`; return the rest."""
    while words:
        word = words[0]
        if word in GRAMMAR or ASSIGNMENT.match(word):
            if ASSIGNMENT.match(word):
                k, _, v = word.partition("=")
                cmd.env[k] = v
            cmd.lead.append(words.pop(0))
        elif (wrapper := Path(word).name) in WRAPPERS:
            cmd.lead.append(words.pop(0))
            while words and words[0].startswith("-"):
                flag = words.pop(0)
                cmd.lead.append(flag)
                if flag in WRAPPERS[wrapper] and words:
                    cmd.lead.append(words.pop(0))
            for _ in range(POSITIONAL.get(wrapper, 0)):
                if words:
                    cmd.lead.append(words.pop(0))
        else:
            break
    return words


def _cd(cmd: Simple) -> Path | None:
    """Where the commands after this `cd`/`pushd` run, or None if that cannot be known."""
    args = [a for a in cmd.words[1:] if not a.startswith("-")]
    if cmd.name == "popd" or cmd.cwd is None or (args and ("$" in args[0] or "`" in args[0])):
        return None
    target = os.path.expanduser(args[0]) if args else str(Path.home())
    return Path(os.path.realpath(cmd.cwd / target))


def _expand(text: str, known: dict[str, str]) -> str:
    """`text` with the variables in `known` put in; any other stays as it is written."""
    return VARIABLE.sub(lambda m: known.get(m.group(1) or m.group(2), m.group(0)), text)


def _assign(cmd: Simple, known: dict[str, str], sure: bool) -> None:
    """Keep what a line's own assignments set. A value that is not a literal, a second and different
    one, and one that may not run (after `||`) are not known."""
    pairs = list(cmd.env.items())
    if cmd.name == "export":
        pairs = [tuple(w.split("=", 1)) for w in cmd.words[1:] if ASSIGNMENT.match(w)]
    elif cmd.name in ("for", "read", "unset", "local", "declare", "typeset", "readonly"):
        for word in cmd.words[1:]:
            known[word.partition("=")[0]] = "$?"  # set to something that is not known here
        return
    elif cmd.words:  # `D=x command` sets D for that command only
        return
    for name, value in pairs:
        literal = sure and "$" not in value and "`" not in value and known.get(name, value) == value
        known[name] = value if literal else "$?"


def commands(command: str, cwd: Path | None, depth: int = 0) -> list[Simple]:
    """Every simple command the line runs, in order, the strings of `sh -c` and `eval` included.
    Raises Unreadable for a line it cannot read."""
    if depth > DEPTH:
        raise Unreadable("the guard cannot read a command nested this deep: write it more simply")
    tokens, found = _tokens(command), []
    cmd, words, i = Simple([], cwd), [], 0
    known: dict[str, str] = {}
    sure = True  # this command runs if the line does: it does not follow `||`
    while i <= len(tokens):
        token = tokens[i] if i < len(tokens) else ";"
        target = tokens[i + 1] if i + 1 < len(tokens) else ""
        if token in WRITE_REDIRECTS:
            if not (token == ">&" and (target.isdigit() or target == "-")):
                cmd.writes.append(target)
            i += 2
            continue
        if token in READ_REDIRECTS:
            words.append(target)
            i += 2
            continue
        if not set(token) <= set(PUNCTUATION):
            words.append(token)
            i += 1
            continue
        cmd.words = _unwrap(words, cmd)
        if cmd.words or cmd.writes:
            inner = _inner(cmd, depth)  # as written: a child shell does not have this line's variables
            cmd.words = [_expand(w, known) for w in cmd.words]
            cmd.writes = [_expand(w, known) for w in cmd.writes]
            found += [cmd, *inner]
        cmd.env = {k: _expand(v, known) for k, v in cmd.env.items()}
        _assign(cmd, known, sure)
        sure = token != "||"
        if cmd.name in ("cd", "pushd", "popd"):
            cwd = _cd(cmd)
        cmd, words, i = Simple([], cwd), [], i + 1
    return found


def _inner(cmd: Simple, depth: int) -> list[Simple]:
    """The commands a shell's `-c` string or `eval` runs."""
    args = cmd.words[1:]
    if cmd.name == "eval":
        return commands(" ".join(args), cmd.cwd, depth + 1)
    if cmd.name in SHELLS:
        at = next(
            (i for i, a in enumerate(args) if a.startswith("-") and not a.startswith("--") and "c" in a), -1
        )
        if at >= 0 and at + 1 < len(args):
            return commands(args[at + 1], cmd.cwd, depth + 1)
    return []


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


def inside(path: str, here: Path | None, allowed: list[Path]) -> bool:
    """True if `path` is in an allowed folder, or cannot be judged (a variable or a substitution). A
    relative path is outside when `here` is unknown."""
    if "$" in path or "`" in path or path.startswith("/dev/"):
        return True
    path = os.path.expanduser(path)
    if here is None and not os.path.isabs(path):
        return False
    full = Path(os.path.realpath((here or Path("/")) / path))
    return any(full == root or root in full.parents for root in allowed)


def _git_ask(here: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(here), *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else ""


def _git(cmd: Simple, allowed: list[Path]) -> str:
    here, args = cmd.cwd, cmd.words[1:]
    if place := GIT_PLACE_ENV & set(cmd.env):
        return f"git may only act on your own worktree: do not set {min(place)}"
    if run := [k for k in cmd.env if GIT_RUN_ENV.match(k)]:
        return f"setting {run[0]} makes git run other programs: it is not allowed"
    while args and args[0].startswith("-"):  # options before the subcommand
        flag = args.pop(0)
        value = flag.partition("=")[2] if "=" in flag else ""
        name = flag.partition("=")[0]
        if name in ("-C", "--git-dir", "--work-tree"):
            target = value or (args.pop(0) if args else "")
            if name != "-C" or not inside(target, here, allowed):
                return "git may only act on your own worktree"
            here = Path(os.path.realpath((here or Path("/")) / os.path.expanduser(target)))
        elif name in ("-c", "--config-env"):
            key = (value or (args.pop(0) if args else "")).partition("=")[0]
            if GIT_RUN_KEYS.match(key):
                return f"`git -c {key}` makes git run another program: it is not allowed"
        elif name == "--exec-path" and value:
            return "`git --exec-path=` makes git run other programs: it is not allowed"
    if here is None:
        return "the guard cannot tell which repository this git command acts on: cd to a literal path first"
    sub, rest = (args[0], args[1:]) if args else ("", [])
    names = [a for a in rest if not a.startswith("-")]
    if sub in GIT_NEVER:
        return f"`git {sub}` is not allowed: stay on your own branch, and hand work in with `swarm submit`"
    if sub == "branch" and BRANCH_FLAGS & set(rest):
        return "deleting, moving or forcing branches is not allowed"
    if sub == "checkout" and "--" not in rest:
        flags = {"-b", "-B", "--detach", "--orphan"} & set(rest)
        if flags or (names and _git_ask(here, "rev-parse", "-q", "--verify", f"refs/heads/{names[0]}")):
            return "switching branches is not allowed: stay on your own branch"
    if sub in ("fetch", "pull"):
        own = _git_ask(here, "symbolic-ref", "-q", "HEAD")
        for spec in names[1:]:
            dst = spec.lstrip("+").partition(":")[2]
            if (
                ":" in spec
                and "://" not in spec
                and dst
                and dst not in (own, own.removeprefix("refs/heads/"))
            ):
                return f"`git {sub}` into {dst} moves a ref that is not your branch: fetch without `:<ref>`"
    if sub == "config" and len(names) > 1 and not {"--get", "--get-all", "--list", "-l"} & set(rest):
        return "changing git's configuration is not allowed"
    if sub == "remote" and names and names[0] in ("add", "remove", "rm", "rename", "set-url"):
        return "changing git's remotes is not allowed"
    return ""


def _written(cmd: Simple) -> list[str]:
    """The paths a writer program writes, by its arguments."""
    args = cmd.words[1:]
    paths = [a for a in args if not a.startswith("-")]
    if cmd.name in TARGET_DIR:
        named = [a.partition("=")[2] for a in args if a.startswith("--target-directory=")]
        named += [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-t"]
        if named:
            return named
    if cmd.name == "dd":
        return [a[3:] for a in args if a.startswith("of=")]
    return paths[-1:] if cmd.name in LAST_ONLY else paths if cmd.name in WRITERS else []


def _writes(cmd: Simple, allowed: list[Path]) -> str:
    paths = [a for a in cmd.words[1:] if not a.startswith("-")]
    written = cmd.writes + _written(cmd)
    moved = paths[:1] if cmd.name in ("cd", "pushd") else []
    for path in [*written, *moved]:
        if inside(path, cmd.cwd, allowed):
            continue
        if cmd.cwd is None and not os.path.isabs(os.path.expanduser(path)):
            return "the guard cannot tell where this runs after that `cd`: cd to a literal path first"
        if path in moved:
            return "leaving your worktree is not allowed: work inside it"
        return "that would write outside your worktree: work inside it"
    return ""


def check(command: str, cwd: Path, allowed: list[Path], rule: str = "") -> str:
    """Why this shell command is refused, or '' if it may run. `rule` limits it to the built-in rule
    "writes" or "git"."""
    try:
        found = commands(command, cwd)
    except Unreadable as e:
        return str(e)
    for cmd in found:
        if rule in ("", "writes") and (why := _writes(cmd, allowed)):
            return why
        if rule in ("", "git") and cmd.name == "git" and (why := _git(cmd, allowed)):
            return why
    return ""


def executed(command: str) -> str:
    """The command's words that would run: a `swarm` command keeps its subcommand, not its quoted text."""
    try:
        found = commands(command, None)
    except Unreadable:
        return command
    return (
        " ; ".join(" ".join(c.lead + (c.words[:2] if c.name == "swarm" else c.words)) for c in found)
        or command
    )


def worktree(cwd: Path) -> Path:
    """The worktree an agent in `cwd` belongs to. A harness keeps the directory an agent moved into
    between commands, so the current directory is not the worktree once the agent has used `cd`."""
    top = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    return Path(os.environ.get("SWARM_WORKTREE") or top.stdout.strip() or cwd)


TOOLS = {"Bash", "shell", "shell_command", "exec_command", "local_shell"}  # Claude Code's and Codex's names
PATCH_FILES = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)


def command_of(call: dict) -> str | None:
    """The shell command a tool call runs, or None if it is not a shell call."""
    if call.get("tool_name") not in TOOLS:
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
    try:
        names = {c.name for c in commands(command_of(call) or "", cwd)}
    except Unreadable as e:
        return str(e)
    if names & KILL_BY_NAME or ("kill" in names and names & FIND_PIDS):
        return "killing processes by name or pattern is not allowed: it can stop other agents' work"
    return ""


def _words(call: dict, cwd: Path) -> list[tuple[str, Path | None]]:
    """What a tool call names, each with where it is read from: the words of a shell command, or the
    paths a file tool is given."""
    if (command := command_of(call)) is None:
        args = call.get("tool_input") or {}
        paths = [str(args[k]) for k in ("file_path", "notebook_path", "path") if args.get(k)]
        return [(p, cwd) for p in paths + written_files(call)]
    return [(w, c.cwd) for c in commands(command, cwd) for w in [*c.lead, *c.words, *c.writes]]


@mods.guard("data")
def data(call: dict, allowed: list[Path], cwd: Path) -> str:
    """The run's data folder (its database, the other agents' worktrees) is closed: it is neither read
    nor written, except the agent's own folders in it. Needs `SWARM_DATA_DIR`, which the controller sets."""
    if not os.environ.get("SWARM_DATA_DIR"):
        return ""
    closed = Path(os.path.realpath(os.environ["SWARM_DATA_DIR"]))
    try:
        named = _words(call, cwd)
    except Unreadable as e:
        return str(e)
    for word, here in named:
        word = os.path.expanduser(word.partition("=")[2] or word)
        if "$" in word or "`" in word or not word.strip("-") or (here is None and not os.path.isabs(word)):
            continue
        full = Path(os.path.realpath((here or Path("/")) / word))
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
