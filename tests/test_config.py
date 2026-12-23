import json

import pytest
from conftest import HEAD, WORKERS

from swarm import mods, plan
from swarm.config import AgentSpec, ConfigError, Limits, load, parse_override
from swarm.harness import TurnContext


def test_harness_parsers_read_usage_sessions_and_tools():
    claude, codex = mods.harness.get("claude"), mods.harness.get("codex")
    p = claude.parse(
        '{"type":"assistant","session_id":"s1","message":{"content":[{"type":"text","text":"hi"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
    )
    assert p.session_id == "s1" and p.events == [("text", "hi"), ("tool", 'Bash {"command": "ls"}')]
    p = claude.parse(
        '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.5,"session_id":"s1","usage":{"input_tokens":4,"cache_creation_input_tokens":10,"cache_read_input_tokens":100,"output_tokens":7}}'
    )
    assert (p.done, p.tokens_in, p.tokens_out, p.usd) == (True, 114, 7, 0.5)
    p = claude.parse('{"type":"result","is_error":true,"result":"Failed to authenticate","session_id":"s1"}')
    assert not p.done and p.error == "Failed to authenticate"
    assert claude.parse('{"type":"system","subtype":"compact_boundary","session_id":"s1"}').compactions == 1

    assert codex.parse('{"type":"thread.started","thread_id":"t1"}').session_id == "t1"
    assert codex.parse(
        '{"type":"item.started","item":{"type":"command_execution","command":"ls"}}'
    ).tool_started
    p = codex.parse(
        '{"type":"item.completed","item":{"type":"command_execution","command":"ls","aggregated_output":"a"}}'
    )
    assert p.events == [("tool", "ls"), ("tool_result", "a")]
    p = codex.parse(
        '{"type":"turn.completed","usage":{"input_tokens":9,"cached_input_tokens":5,"output_tokens":2}}'
    )
    assert (p.done, p.tokens_in, p.tokens_out) == (True, 9, 2)
    assert (
        codex.parse('{"type":"turn.failed","error":{"message":"rate limit"}}').error
        == '{"message": "rate limit"}'
    )
    assert claude.parse("not json").events == [("output", "not json")]
    spec = AgentSpec("a", "claude", extra_args=["--mcp-config", "tools.json"])
    ctx = TurnContext("/repo/.git", [], Limits())
    assert claude.argv(spec, "go", "s1", False, ctx)[-2:] == ["--mcp-config", "tools.json"]
    assert codex.argv(spec, "go", "", False, ctx)[-3:] == ["--mcp-config", "tools.json", "go"]


def test_overrides_templates_and_validation(make, tmp_path):
    make(HEAD + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "true"\ncount = 3\n')
    cfg = load(tmp_path / "swarm.toml", {"limits.max_turns": 7, "agents.w.count": 2, "merge.batch_size": 4})
    assert [a.name for _, a in cfg.initial_agents()] == ["w1", "w2"]
    assert (cfg.limits.max_turns, cfg.merge.batch_size) == (7, 4)
    assert [a.name for a in cfg.expand("w", 3, 2)] == ["w3", "w4"]
    assert parse_override("limits.max_usd=2.5") == ("limits.max_usd", 2.5)
    assert parse_override("run.goal=fix the bug") == ("run.goal", "fix the bug")
    assert parse_override('agents.w.allowed_tools=["Read"]') == ("agents.w.allowed_tools", ["Read"])
    with pytest.raises(ConfigError, match="no agent template"):
        load(tmp_path / "swarm.toml", {"agents.nobody.count": 1})
    with pytest.raises(
        ConfigError, match=r"\[limits\]: unknown key 'max_turnz' \(did you mean 'max_turns'\?\)"
    ):
        load(tmp_path / "swarm.toml", {"limits.max_turnz": 1})
    # A folder that does not exist yet becomes an empty workspace; one with files but no git is refused.
    fresh = load(tmp_path / "swarm.toml", {"run.repo": "fresh"})
    assert (tmp_path / "fresh" / ".git").is_dir() and fresh.run.repo == str((tmp_path / "fresh").resolve())
    (tmp_path / "loose").mkdir()
    (tmp_path / "loose" / "notes.txt").write_text("x")
    with pytest.raises(ConfigError, match="not a git repo"):
        load(tmp_path / "swarm.toml", {"run.repo": "loose"})


def test_a_run_can_replace_or_switch_off_what_agents_are_told(make, tmp_path):
    (tmp_path / "ours.md").write_text(
        "A comment.\n\n## stop\n\n## submit\n- Hand work in with swarm submit; it lands on {{integration}}.\n"
    )
    cfg, db, ctl = make(HEAD.replace("[run]", '[run]\nprompts = "ours.md"') + WORKERS.format(n=1))
    told = ctl._kickoff(ctl.specs["w"], False)
    assert "it lands on swarm/t/main." in told and "A merge queue merges it" not in told
    assert "When nothing is left" not in told and "swarm claim <id>" in told  # the rest is as built in
    plain = load(tmp_path / "swarm.toml", {"run.prompts": ""})
    assert (
        plain.prompts_sha != cfg.prompts_sha
        and json.loads(db.meta("manifest"))["prompts_sha"] == cfg.prompts_sha
    )
    for text, why in (
        ("## nonsense\nx\n", "no section 'nonsense'"),
        ("## stop\n{{digest}}\n", "cannot use digest"),
    ):
        (tmp_path / "bad.md").write_text(text)
        with pytest.raises(ConfigError, match=why):
            load(tmp_path / "swarm.toml", {"run.prompts": "bad.md"})


def test_plan_writes_a_config_from_a_goal(tmp_path, monkeypatch):
    answer = {
        "name": "wordcount", "test_command": "python3 -m unittest -q",
        "agents": [
            {"name": "builder", "count": 2, "prompt": 'Write the tool. Use "plain" Python.'},
            {"name": "checker", "prompt": "Run the tests against the goal.", "can_verify": True},
        ],
        "tasks": [{"title": "write wordcount.py", "body": "count(text)"}, {"title": "write tests", "deps": [1]}],
    }  # fmt: skip
    asked = []
    monkeypatch.setattr("swarm.judge.ask", lambda harness, model, prompt: asked.append(prompt) or answer)
    out = tmp_path / "swarm.toml"
    said = plan.propose("Build a word-count tool", out, "work", "codex", "", 4, 12)
    assert "2 x builder, 1 x checker; 2 tasks; at most 36 turns" in said and "Nothing has started" in said
    assert "Build a word-count tool" in asked[0] and "2 to 4 agents" in asked[0]
    cfg = load(out)
    assert cfg.run.stop_when == "verified" and cfg.templates["checker"].can_verify
    assert cfg.templates["builder"].prompt == 'Write the tool. Use "plain" Python.'
    assert cfg.templates["builder"].harness == "codex" and cfg.limits.max_turns == 12
    assert cfg.tasks[1]["deps"] == [1] and cfg.merge.test_command == "python3 -m unittest -q"
    with pytest.raises(ValueError, match="already exists"):
        plan.propose("again", out, "work", "codex", "", 4, 12)
