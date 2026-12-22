import json
import os
import subprocess
import sys
import tempfile

import pytest
from conftest import serving
from test_swarm import HEAD, WORKERS

from swarm import guard, mods
from swarm.config import AgentSpec, ConfigError, Limits, load
from swarm.harness import TurnContext


def test_the_guard_is_on_by_default_and_its_rules_are_chosen(make, tmp_path, monkeypatch):
    mod = (
        "from swarm import mods\n\n@mods.guard('no-secrets')\n"
        "def no_secrets(call, roots, cwd):\n"
        "    return 'secrets are off limits' if 'secret' in str(call.get('tool_input')) else ''\n"
    )
    cfg, db, ctl = make(
        HEAD.replace("[run]", '[run]\nmods = ["{dir}/guardmod.py"]')
        + '[sandbox]\nguard_rules = ["git", "no-secrets"]\n'
        + '[[agents]]\nname = "w"\nharness = "claude"\n'
        + WORKERS.replace('name = "w"', 'name = "c"').format(n=1),
        {"guardmod.py": mod},
    )
    assert cfg.sandbox.guard and ctl._guarded(ctl.specs["w"])  # on, for a harness that can run it
    assert not ctl._guarded(ctl.specs["c"])  # scripted agents have no hook
    wt = cfg.worktree("w")
    push = {"tool_name": "Bash", "tool_input": {"command": "git push"}}
    leave = {"tool_name": "Bash", "tool_input": {"command": "touch /etc/x"}}
    assert (
        "not allowed" in guard.verdict(push, wt, [], rules=["git"])
        and guard.verdict(leave, wt, [], rules=["git"]) == ""
    )
    assert guard.verdict(push, wt, [], rules=["writes"]) == ""
    assert "outside your worktree" in guard.verdict(leave, wt, [])
    # Ordinary tool use is not refused: temp dir, package caches, notes.
    cache = tmp_path / "uvcache"
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))  # the worktree is not inside it
    for command in (f"touch {cache}/x", f"mkdir -p {tempfile.gettempdir()}/t", "mkdir -p ~/.npm/_cacache"):
        assert guard.verdict({"tool_name": "Bash", "tool_input": {"command": command}}, wt, []) == "", command
    # A rule a mod provides is applied by the controller, for the agent's hook.
    assert guard.unknown(["writes", "no-secrets"]) == []  # known here, because this process loaded the mod
    with pytest.raises(ConfigError, match="guard_rules must be one of"):
        load(tmp_path / "swarm.toml", {"sandbox.guard_rules": ["nope"]})
    env = {**os.environ, "SWARM_GUARD_RULES": "writes,git,no-secrets", "SWARM_WORKTREE": str(wt)}
    with serving(cfg, db, ctl):
        env |= {"SWARM_URL": ctl.url, "SWARM_TOKEN": db.agent("w")["token"], "SWARM_AGENT": "w"}
        for command, code in (("cat secret.txt", 2), ("cat notes.txt", 0)):
            call = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            r = subprocess.run(
                [sys.executable, "-m", "swarm.cli", "guard"], input=call, capture_output=True, text=True,
                check=False, cwd=wt, env=env,
            )  # fmt: skip
            assert r.returncode == code, (command, r.stderr)


def test_codex_agents_run_the_guard_as_a_hook_and_its_calls_are_judged(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    wt = cfg.worktree("w1")
    codex = mods.harness.get("codex")
    spec = AgentSpec("a", "codex")
    off = codex.argv(spec, "go", "", False, TurnContext("/repo/.git", [], Limits(), False))
    on = codex.argv(spec, "go", "", False, TurnContext("/repo/.git", [], Limits(), True))
    assert not any("hooks.PreToolUse" in a for a in off)
    hook = next(a for a in on if a.startswith("hooks.PreToolUse="))
    assert 'command="swarm guard"' in hook and "--dangerously-bypass-hook-trust" in on and on[-1] == "go"
    shell = {"tool_name": "Bash", "tool_input": {"command": "git push origin HEAD"}}
    assert "not allowed" in guard.verdict(shell, wt, [])
    listed = {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "echo hi > /etc/x"]}}
    assert "outside your worktree" in guard.verdict(listed, wt, [])
    patch = "*** Begin Patch\n*** Update File: {}\n@@\n-a\n+b\n*** End Patch\n"
    inside = {"tool_name": "apply_patch", "tool_input": {"command": patch.format("src/a.txt")}}
    outside = {"tool_name": "apply_patch", "tool_input": {"command": patch.format("/etc/hosts")}}
    assert guard.verdict(inside, wt, []) == ""
    assert "outside your worktree" in guard.verdict(outside, wt, [])
