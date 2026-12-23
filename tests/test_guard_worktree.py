import json
import os
import subprocess
import sys

from conftest import HEAD, WORKERS

from swarm import guard, mods
from swarm.config import AgentSpec, Limits
from swarm.harness import TurnContext


def test_the_guard_refuses_what_leaves_the_worktree(make, tmp_path):
    cfg, _, ctl = make(HEAD + "[sandbox]\nguard = true\n" + WORKERS.format(n=2))
    wt, notes = cfg.worktree("w1"), str(ctl.notes_dir)
    allowed = guard.roots(wt, [notes])
    refused = [
        "git push origin HEAD", "git switch main", "git checkout main", "git checkout -b mine", "git stash",
        "git branch -D swarm/t/w2", f"git -C {cfg.worktree('w2')} commit -am x", "git config user.name evil",
        "git worktree add ../x", "echo hi > ../w2/a.txt", "cd .. && rm -rf w2", f"rm -rf {cfg.run.repo}",
        "true; cp a.txt ~/a.txt", 'bash -c "git push"', "FOO=1 sudo tee /etc/hosts", "git remote add o url",
        'echo "unterminated',
    ]  # fmt: skip
    fine = [
        "git status && git add -A && git commit -m 'x y'", "git merge swarm/t/main", "git checkout -- a.txt",
        "git checkout a.txt", "git branch", "git config user.name", "echo hi > a.txt", "mkdir -p src && cd src",
        f"echo note >> {notes}/w1.md", "cat /etc/hosts | head > /dev/null", "python3 -m pytest 2>&1 | tail",
        "cp /etc/hosts hosts.txt", "rm -rf build/ dist", "ls > $OUT",
    ]  # fmt: skip
    assert [c for c in refused if not guard.check(c, wt, allowed)] == []
    assert [(c, guard.check(c, wt, allowed)) for c in fine if guard.check(c, wt, allowed)] == []
    outside = {"tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "x.txt")}}
    assert "outside your worktree" in guard.verdict(outside, wt, [notes])
    assert guard.verdict({"tool_name": "Edit", "tool_input": {"file_path": str(wt / "a.txt")}}, wt, []) == ""

    # Claude Code is given the guard as a hook, and a refusal exits 2 with the reason.
    argv = mods.harness.get("claude").argv(
        AgentSpec("w", "claude"), "go", "s", False, TurnContext("/repo/.git", [], Limits(), True)
    )
    hook = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"][0]
    assert hook["hooks"][0]["command"] == "swarm guard" and "Bash" in hook["matcher"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWARM_")}
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}})
    r = subprocess.run(
        [sys.executable, "-m", "swarm.cli", "guard"],
        input=call,
        check=False,
        capture_output=True,
        text=True,
        cwd=wt,
        env=env,
    )
    assert r.returncode == 2 and "swarm guard: `git push` is not allowed" in r.stderr
    (wt / "sub").mkdir()  # an agent that moved into a subfolder still has its whole worktree
    for command, code in (("cd .. && touch b.txt", 0), ("cd ../.. && touch b.txt", 2)):
        call = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        r = subprocess.run(
            [sys.executable, "-m", "swarm.cli", "guard"],
            input=call,
            check=False,
            capture_output=True,
            text=True,
            cwd=wt / "sub",
            env=env,
        )
        assert r.returncode == code, (command, r.stderr)
    assert "refused before they run" not in ctl._kickoff(
        ctl.specs["w1"], False
    )  # scripted agents have no hook
