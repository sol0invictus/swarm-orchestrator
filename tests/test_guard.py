import json
import os
import subprocess
import sys
import tempfile

import pytest
from conftest import HEAD, WORKERS, serving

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
        env |= {"SWARM_URL": ctl.url, "SWARM_TOKEN": ctl.token("w"), "SWARM_AGENT": "w"}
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


def test_every_rule_reads_through_wrappers_shells_and_lines(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    wt, integ, own = cfg.worktree("w"), cfg.integration_branch, cfg.branch("w")

    def why(command):
        return guard.verdict({"tool_name": "Bash", "tool_input": {"command": command}}, wt, [])

    refused = [
        f"git fetch . HEAD:{integ}", f"git pull origin +HEAD:refs/heads/{integ}",
        "git -c core.hooksPath=/tmp/h commit -m x", "git -c alias.x='!sh' x", "git --config-env=core.pager=P log",
        "git --exec-path=/tmp/x status", "GIT_DIR=/elsewhere/.git git log", "GIT_SSH_COMMAND=evil git fetch",
        "sh -c 'killall claude'", "pgrep claude | xargs kill", "kill $(pgrep -f claude)", "env pkill node",
        "env -i FOO=1 rm -rf /etc/x", "timeout 10 rm /etc/x", "nohup touch /etc/x &", "xargs -n 1 rm /etc/x",
        "eval 'echo hi > /etc/x'", "echo a\ntouch /etc/x", "if true; then rm /etc/x; fi", "(cd / && rm x)",
        "D=/etc; cd $D && echo x > y", "cd $D && git commit -am x", "echo 'unterminated > /etc/x",
        "cp -t /etc a.txt", "mv --target-directory=/etc a.txt", "dd if=a of=/etc/x", "rsync -a src/ /etc/x",
    ]  # fmt: skip
    fine = [
        "git fetch", "git fetch origin main", f"git fetch . HEAD:{own}", "git -c user.name=x commit -m y",
        "GIT_EDITOR=true git rebase --continue", "git --no-pager log", "kill 123", "timeout 60 python3 -m pytest",
        "cat > notes.md <<'EOF'\nit's done\nEOF", "for f in a b; do echo $f; done", "cd src && echo x > y",
        'git commit -m "$(cat msg.txt)"', "ls 2>&1 | tail -3", "cd $D && cat a.txt",
        "cp -t build a.txt", "dd if=/dev/zero of=blank bs=1 count=1", "rsync -a /etc/hosts copy/",
    ]  # fmt: skip
    assert [c for c in refused if not why(c)] == []
    assert [(c, why(c)) for c in fine if why(c)] == []


def test_the_hook_refuses_when_it_cannot_decide(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWARM_")}
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})
    nobody = {"SWARM_GUARD_RULES": "writes,from-a-mod", "SWARM_URL": "http://127.0.0.1:9", "SWARM_TOKEN": "t"}
    for stdin, extra in (("not json", {}), (call, nobody), (call, {"SWARM_GUARD_RULES": "from-a-mod"})):
        r = subprocess.run(
            [sys.executable, "-m", "swarm.cli", "guard"], input=stdin, capture_output=True, text=True,
            check=False, cwd=cfg.worktree("w"), env={**env, **extra},
        )  # fmt: skip
        assert r.returncode == 2 and r.stderr.startswith("swarm guard: the guard could not decide"), r.stderr
        assert len(r.stderr.strip().splitlines()) == 1


@pytest.mark.parametrize(
    ("command", "ok"),
    [
        ("D=/tmp/x; mkdir -p $D && cd $D && echo a > b.txt", True),
        ('S=/tmp/x; W={here}; cd "${S}" && git -C $W status', True),
        ("D=/etc; cd $D && echo a > hosts", False),
        ("D=/etc; echo a > $D/hosts", False),
        ("D=$(mktemp -d); cd $D && echo a > b.txt", False),  # not a literal
        ("D=/tmp/x; D=/etc; cd $D && touch a", False),  # which one is not followed
        ("true || D=/tmp/x; cd $D && touch a", False),  # it may not have run
        ("D=/tmp/x true; cd $D && touch a", False),  # set for that command only
        ("for D in /etc /tmp; do cd $D && touch a; done", False),
        ("D=/tmp/x; bash -c 'cd $D && touch a'", False),  # a child shell does not have it
    ],
)
def test_a_variable_the_line_sets_to_a_literal_is_followed(tmp_path, command, ok):
    here = tmp_path / "wt"
    here.mkdir()
    said = guard.check(command.replace("{here}", str(here)), here, guard.roots(here, []))
    assert (said == "") is ok, said
