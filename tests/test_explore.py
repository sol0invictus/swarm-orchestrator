import json
import subprocess
import sys

import pytest

from swarm import cli, explore, mods, plan
from swarm.config import Limits
from swarm.harness import Claude, Codex, Command, Parsed, TurnContext

SEEN = []  # (spec, ctx, prompt) of every turn the stand-in planner was given


def answer(title="edit {title}"):
    return json.dumps(
        {
            "name": "tides",
            "agents": [{"name": "writer", "prompt": "Write."}, {"name": "checker", "can_verify": True}],
            "tasks": [{"title": title}],
        }
    )


class StandIn(Command):
    """A planner that opens a file of the workspace, where the real one would use its Read tool."""

    guards = True

    def check(self, spec):
        return ""

    def argv(self, spec, prompt, session, resume, ctx):
        SEEN.append((spec, ctx, prompt))
        script = 'cat > /dev/null; cat NOTES.txt >> /dev/null; printf \'%s\' "$ANSWER" | sed "s/{title}/$(cat NOTES.txt)/"'
        return ["bash", "-c", script]

    def parse(self, line):
        return Parsed(events=[("text", line)])


mods.harness("stand-in-planner")(StandIn)


@pytest.fixture
def book(tmp_path, monkeypatch):
    repo = tmp_path / "book"
    repo.mkdir()
    (repo / "NOTES.txt").write_text("chapter-three")
    (repo / "README.md").write_text("A book")
    for args in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-qm", "notes")):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    monkeypatch.setenv("ANSWER", answer())
    SEEN.clear()
    return repo


def test_the_planner_is_one_read_only_guarded_turn_in_the_workspace(book):
    plan_ = explore.ask("stand-in-planner", "m", "THE ASK", book, 0.5)
    assert plan_["tasks"] == [{"title": "edit chapter-three"}]  # it read a file of the workspace
    spec, ctx, prompt = SEEN[0]
    assert ctx.guard and ctx.limits.max_usd_per_turn == 0.5
    assert prompt.startswith("THE ASK") and "only read" in prompt
    assert spec.allowed_tools == ["Read", "Glob", "Grep"] and spec.sandbox == "read-only"


def test_the_adapters_give_it_no_way_to_write(tmp_path):
    ctx = TurnContext("", [], Limits(max_usd_per_turn=0.5), guard=True)
    argv = Claude().argv(explore.spec("claude", "sonnet"), "p", "s", False, ctx)
    assert argv[argv.index("--allowedTools") + 1] == "Read,Glob,Grep"
    assert "Bash" in argv[argv.index("--disallowedTools") + 1] and "--settings" in argv
    assert argv[argv.index("--max-budget-usd") + 1] == "0.5"
    argv = Codex().argv(explore.spec("codex", ""), "p", "", False, ctx)
    assert 'sandbox_mode="read-only"' in argv and "--dangerously-bypass-hook-trust" in argv


def test_a_planner_that_does_not_answer_with_json_is_an_error(book, monkeypatch):
    monkeypatch.setenv("ANSWER", "I looked around.")
    with pytest.raises(ValueError, match="planner did not return JSON"):
        explore.ask("stand-in-planner", "", "ask", book, 1)


def test_a_planner_that_runs_out_of_time_is_an_error(book, monkeypatch):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired("x", 1)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(ValueError, match="within 7 seconds"):
        explore.ask("stand-in-planner", "", "ask", book, 1, timeout=7)


def test_propose_explores_when_asked_or_when_the_workspace_is_big(book, monkeypatch):
    def one_call(*a):
        raise AssertionError("the one-call planner was used")

    monkeypatch.setattr("swarm.judge.ask", one_call)
    for kw in ({"explore": True}, {"explore_over": 1}):
        out = book.parent / f"{len(SEEN)}.toml"
        plan.propose("Finish", out, "book", "stand-in-planner", "", 4, 10, **kw)
        assert "edit chapter-three" in out.read_text()
    assert len(SEEN) == 2


def test_propose_stays_with_one_call_for_a_small_workspace(book, monkeypatch):
    monkeypatch.setattr("swarm.judge.ask", lambda h, m, prompt: json.loads(answer("edit NOTES.txt")))
    out = book.parent / "swarm.toml"
    plan.propose("Finish", out, "book", "stand-in-planner", "", 4, 10, explore_over=5)
    assert SEEN == [] and "edit NOTES.txt" in out.read_text()


def test_go_and_plan_take_the_options(book, monkeypatch):
    seen = []
    monkeypatch.setattr(plan, "propose", lambda *a: seen.append(a) or "ok")
    monkeypatch.setattr("swarm.cliutil.serve", lambda a, headless: None)
    (book / "x.toml").write_text("")
    for cmd, extra in (("plan", []), ("go", ["--yes", "--explore-over", "9"])):
        argv = ["swarm", cmd, "Finish", "--out", str(book / "x.toml"), "--explore", "--explore-usd", "2"]
        monkeypatch.setattr(sys, "argv", argv + extra)
        cli.main()
    assert [a[7:] for a in seen] == [(True, 0, 2.0), (True, 9, 2.0)]
