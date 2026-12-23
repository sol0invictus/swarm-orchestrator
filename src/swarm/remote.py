"""Run agent turns on other machines (`sandbox.kind = "ssh"`).

The controller's repository is the remote. Around each turn it pushes the agent's branch and the
integration branch to a bare repository on the agent's host, the turn runs in a worktree there, and
the agent's branch is fetched back, fast-forward only. Nothing on the host needs to reach this
machine's disk; the agent reaches the swarm API at `sandbox.host`. The merge gate stays here.

A host name goes on ssh's command line and the remote folder into a script there, so both are checked
first: a name like `-oProxyCommand=...` or a folder with quotes in it would run commands here or there.
Plain `ssh` always runs without prompts and with a connect timeout, so a host cannot hang the driver."""

import asyncio
import os
import re
import shlex
import time
import zlib
from pathlib import Path

from . import family
from .errors import SwarmError
from .mergeq import git

DOWN_SECONDS = 300  # a host that failed is left alone this long
HOST = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@%:-]*$")  # [user@]host, never an option
FOLDER = re.compile(r"^[A-Za-z0-9_./-]+$")
NO_PROMPT = {"BatchMode": "yes", "ConnectTimeout": "10"}


def ssh_argv(command: str) -> list[str]:
    """`sandbox.ssh` as argv; plain ssh gets the NO_PROMPT options it does not set itself."""
    argv = shlex.split(command)
    if argv and Path(argv[0]).name == "ssh":
        given = command.lower()
        argv += [a for k, v in NO_PROMPT.items() if k.lower() not in given for a in ("-o", f"{k}={v}")]
    return argv


async def run(argv: list[str], stdin: bytes | None = None, env: dict | None = None) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    out, _ = await proc.communicate(stdin)
    return proc.returncode, out


class Hosts:
    def __init__(self, ctl) -> None:
        self.ctl, self.cfg = ctl, ctl.cfg
        self.down: dict[str, float] = {}  # host -> when it may be tried again
        if self.cfg.sandbox.kind == "ssh":
            if bad := [h for h in self.cfg.sandbox.hosts if not HOST.match(h)]:
                raise SwarmError(f"sandbox.hosts: {bad[0]!r} is not a host name ([user@]host)")
            if not FOLDER.match(self.cfg.sandbox.remote_dir):
                raise SwarmError("sandbox.remote_dir may hold only letters, digits and _ . / -")
        self.ssh_argv = ssh_argv(self.cfg.sandbox.ssh)

    def pick(self, name: str) -> str | None:
        """The agent's own host, or the next one that is up. The hash is stable, so an agent keeps its
        host (and its harness session there) from turn to turn."""
        hosts = self.cfg.sandbox.hosts
        first = zlib.crc32(name.encode()) % len(hosts)
        now = time.time()
        return next((h for h in hosts[first:] + hosts[:first] if self.down.get(h, 0) <= now), None)

    def fail(self, name: str, turn: int, host: str, why: str) -> None:
        self.down[host] = time.time() + DOWN_SECONDS
        self.ctl.incident(
            name,
            turn,
            "host-down",
            f"{host}: {why.strip()[-250:]} (uncommitted work left there is not copied)",
        )

    def base(self) -> str:
        return f"{self.cfg.sandbox.remote_dir}/{self.cfg.run.name}"

    async def ssh(self, host: str, script: str, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        command = f"sh -c {shlex.quote(script)} sh {' '.join(map(shlex.quote, args))}"
        return await run([*self.ssh_argv, host, command], stdin)

    async def git(self, *args: str) -> tuple[int, bytes]:
        env = {**os.environ, "GIT_SSH_COMMAND": shlex.join(self.ssh_argv)}
        return await run(["git", *args], env=env)

    async def reach(self, name: str, turn: int, tool: str) -> str | None:
        """A host with this agent's work and the integration branch on it, and `tool` installed; None if
        every host is down. A host that fails is skipped and reported."""
        while host := self.pick(name):
            why = await self._send(host, name, tool)
            if not why:
                return host
            self.fail(name, turn, host, why)
        return None

    def _others(self) -> list[str]:
        """The branches of the runs this run started, which its agents may merge."""
        repo = self.cfg.run.repo
        return [
            b for b in family.branches(self.ctl.db)
            if git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{b}", check=False)
        ]  # fmt: skip

    async def _send(self, host: str, name: str, tool: str) -> str:
        cfg, R = self.cfg, self.base()
        rc, out = await self.ssh(
            host,
            'for c in git swarm "$1"; do command -v "$c" >/dev/null || { echo "$c is not installed"; exit 1; }; done; '
            f'mkdir -p "{R}" && {{ [ -d "{R}/repo.git" ] || git init -q --bare "{R}/repo.git"; }}',
            tool,
        )  # fmt: skip
        if rc:
            return out.decode(errors="replace")
        branch, integ = cfg.branch(name), cfg.integration_branch
        rc, out = await self.git(
            "-C", str(cfg.run.repo), "push", "-q", f"{host}:{R}/repo.git",
            f"+{branch}:refs/swarm/{name}", f"+{integ}:refs/swarm/integ",
            *(f"+{b}:refs/heads/{b}" for b in self._others()),  # the runs this run started
        )  # fmt: skip
        if rc:
            return out.decode(errors="replace")
        notes = self.ctl.notes_dir / f"{name}.md"
        rc, out = await self.ssh(
            host,
            f'set -e; R=$(cd "{R}" && pwd); W="$R/wt/{name}"; '
            f'[ -d "$W" ] || git -C "$R/repo.git" worktree add -q -B {shlex.quote(branch)} "$W" refs/swarm/{name}; '
            f'git -C "$R/repo.git" branch -qf {shlex.quote(integ)} refs/swarm/integ; '
            f'(cd "$W" && git merge -q --ff-only refs/swarm/{name}); '
            f'mkdir -p {shlex.quote(str(self.ctl.notes_dir))}; cat > {shlex.quote(str(notes))}',
            stdin=notes.read_bytes() if notes.exists() else b"",
        )  # fmt: skip
        return "" if not rc else out.decode(errors="replace")

    def wrap(self, host: str, name: str, argv: list[str], env: dict[str, str]) -> list[str]:
        """The command that runs `argv` in the agent's worktree on `host`. The agent's token is read
        from the first line of stdin, so it is on no command line."""
        script = (
            f'cd "{self.base()}/wt/{name}" && read -r SWARM_TOKEN && export SWARM_TOKEN SWARM_WORKTREE="$PWD" && '
            + "".join(f"export {k}={shlex.quote(v)}; " for k, v in env.items())
            + 'exec "$@"'
        )
        return [
            *self.ssh_argv, host,
            f"sh -c {shlex.quote(script)} sh {' '.join(map(shlex.quote, argv))}",
        ]  # fmt: skip

    async def collect(self, host: str, name: str, turn: int) -> None:
        """Bring the agent's commits and notes back from `host`."""
        wt, R = Path(self.cfg.worktree(name)), self.base()
        rc, out = await self.git("-C", str(wt), "fetch", "-q", f"{host}:{R}/repo.git", self.cfg.branch(name))
        if rc:
            return self.fail(name, turn, host, out.decode(errors="replace"))
        rc, out = await self.git("-C", str(wt), "merge", "-q", "--ff-only", "FETCH_HEAD")
        if rc:
            self.ctl.incident(
                name, turn, "diverged", f"the branch on {host} was not taken: {out.decode()[-250:]}"
            )
        notes = self.ctl.notes_dir / f"{name}.md"
        rc, out = await self.ssh(host, '[ -s "$1" ] && cat "$1"; true', str(notes))
        if not rc and out:
            notes.write_bytes(out)
