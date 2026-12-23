import json
import os

import pytest
from conftest import NEVER, serving, swarm
from test_failures import wait_for

from swarm import mods
from swarm.config import ConfigError
from swarm.harness import Parsed
from swarm.metrics import compute, report_html

CODEX = """#!/bin/bash
[ "$1" = "--version" ] && echo "fake" && exit 0
echo '{"type":"thread.started","thread_id":"t1"}'
echo '{"type":"turn.completed","usage":{"input_tokens":1000000,"cached_input_tokens":400000,"output_tokens":100000}}'
"""
STREAM = [  # what `claude -p --output-format stream-json` prints when it compacts the context twice
    {"type": "system", "subtype": "init", "session_id": "s1"},
    {
        "type": "system",
        "subtype": "compact_boundary",
        "session_id": "s1",
        "compact_metadata": {"trigger": "auto"},
    },
    {
        "type": "system",
        "subtype": "compact_boundary",
        "session_id": "s1",
        "compact_metadata": {"trigger": "manual"},
    },
    {"type": "result", "total_cost_usd": 0.1, "usage": {"input_tokens": 10, "output_tokens": 5}},
]
CLAUDE_COMPACTS = '#!/bin/bash\n[ "$1" = "--version" ] && echo fake && exit 0\n' + "".join(
    f"echo '{json.dumps(ev)}'\n" for ev in STREAM
)
CLAUDE_EXPENSIVE = """#!/bin/bash
[ "$1" = "--version" ] && echo "fake" && exit 0
echo '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":1000000,"output_tokens":0},"content":[{"type":"text","text":"x"}]}}'
sleep 60
"""
PRICE = '[prices."gpt-x"]\ninput = 2\ncached_input = 0.5\noutput = 8\n'


def agent(harness: str, model: str = "gpt-x") -> str:
    return f'[[agents]]\nname = "a"\nharness = "{harness}"\nmodel = "{model}"\n'


def fake(tmp_path, monkeypatch, name: str, script: str) -> None:
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / name
    exe.write_text(script)
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")


LIMIT = "[limits]\nmax_usd = 5\n"


def test_a_dollar_limit_for_a_harness_without_cost_needs_a_price_for_its_model(make):
    with pytest.raises(ConfigError, match=r"gpt-x.*\[prices\.\"gpt-x\"\]"):
        make(NEVER + LIMIT + agent("codex"))


@pytest.mark.parametrize(
    "toml",
    [
        LIMIT + agent("claude"),  # Claude Code reports its cost
        LIMIT + PRICE + agent("codex"),
        agent("codex"),  # no dollar limit, no price needed
    ],
)
def test_a_config_that_needs_no_more_prices_loads(make, toml):
    cfg, _, _ = make(NEVER + toml)
    assert cfg.templates["a"]


def test_a_price_without_a_cached_rate_charges_cached_input_as_input(make):
    cfg, _, _ = make(NEVER + '[prices."m"]\ninput = 3\noutput = 9\n' + agent("claude", "m"))
    assert cfg.prices["m"].cached_input is None


def test_codex_cost_is_tokens_times_price_and_marked_estimated(make, tmp_path, monkeypatch):
    fake(tmp_path, monkeypatch, "codex", CODEX)
    cfg, db, ctl = make(NEVER + PRICE + agent("codex"))
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1, 90)
    row = db.agent("a")
    assert (row["usd"], row["estimated"]) == (
        pytest.approx(600000 * 2e-6 + 400000 * 0.5e-6 + 100000 * 8e-6),
        1,
    )
    assert db.totals()["usd_estimated"] == pytest.approx(2.2)
    m = compute(db)
    assert m["summary"]["usd_estimated"] == pytest.approx(2.2) and m["per_agent"][0]["usd_estimated"]
    assert "~2.2" in report_html(m, "t")


def test_a_resumed_codex_turn_is_charged_only_what_it_added(make):
    cfg, _, ctl = make(NEVER + PRICE + agent("codex"))
    codex = mods.harness.get("codex")
    row = {"sess_in": 1000000, "sess_out": 100000, "sess_cached": 400000, "sess_usd": 0}
    total = Parsed(tokens_in=1500000, tokens_out=100000, cached_in=900000)  # the thread's totals so far
    spent, sess = ctl._turn_usage(codex, row, True, total, {}, cfg.prices["gpt-x"])
    assert (spent["tokens_in"], spent["tokens_out"]) == (500000, 0)
    assert spent["usd"] == pytest.approx(500000 * 0.5e-6) and spent["estimated"] == 1  # all of it cached
    assert sess["sess_cached"] == 900000


def test_a_model_with_no_price_has_an_unknown_cost_not_0(make, tmp_path, monkeypatch):
    fake(tmp_path, monkeypatch, "codex", CODEX)
    cfg, db, ctl = make(NEVER + agent("codex", "other"))
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1, 90)
    assert (db.agent("a")["usd"], db.agent("a")["estimated"]) == (0, 0)
    m = compute(db)
    assert m["summary"]["usd"] is None and m["per_agent"][0]["usd"] is None
    assert '<td class="">usd</td><td class="n">unknown</td>' in report_html(m, "t")
    shown = swarm("status", cfg.data_dir, env={**os.environ, "SWARM_HOME": str(tmp_path / "home")})
    assert "  usd            unknown (no price for a model whose harness reports no cost)" in shown.stdout


def test_a_turn_is_stopped_by_its_own_spend_from_live_usage(make, tmp_path, monkeypatch):
    fake(tmp_path, monkeypatch, "claude", CLAUDE_EXPENSIVE)  # one call of 1M input tokens, then silence
    toml = (
        NEVER
        + "[limits]\nmax_usd_per_turn = 5\n"
        + '[prices."m"]\ninput = 10\noutput = 10\n'
        + agent("claude", "m")
    )
    cfg, db, ctl = make(toml)
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] >= 1, 90)  # turns end fast: more may pass between two looks
    turn = db.one("SELECT * FROM turns ORDER BY id")
    assert turn["error"] == "turn cost cap reached ($5)" and turn["usd"] == pytest.approx(10)
    assert db.agent("a")["failures"] == 0 and db.agent("a")["estimated"] == 1  # no cost came from Claude Code


def test_the_cap_counts_only_the_turn_not_the_resumed_session(make, tmp_path, monkeypatch):
    fake(
        tmp_path, monkeypatch, "claude", CLAUDE_COMPACTS
    )  # total_cost_usd 0.1 every turn: a session total of 0.1
    cfg, db, ctl = make(NEVER + "[limits]\nmax_usd_per_turn = 0.05\n" + agent("claude", "m"))
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] >= 2, 90)
    assert db.agent("a")["usd"] == pytest.approx(0.1)  # the second turn added nothing to the session total


def test_claude_code_compact_boundary_events_are_counted(make, tmp_path, monkeypatch):
    adapter = mods.harness.get("claude")
    assert [adapter.parse(json.dumps(ev)).compactions for ev in STREAM] == [0, 1, 1, 0]
    fake(tmp_path, monkeypatch, "claude", CLAUDE_COMPACTS)
    cfg, db, ctl = make(NEVER + agent("claude", "m"))
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1, 90)
    assert db.val("SELECT compactions FROM turns") == 2 and compute(db)["summary"]["compactions"] == 2
