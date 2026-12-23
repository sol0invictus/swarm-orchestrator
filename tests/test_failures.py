import json
import os
import time

import pytest
from conftest import NEVER, serving

from swarm import mods, runend

REAL_ERRORS = {  # what `claude -p` and `codex exec` print when a turn fails, and what it means
    "login": [
        "Invalid API key · Please run /login",
        "OAuth token has expired. Please run /login",
        'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}',
        "unexpected status 401 Unauthorized: Missing bearer or basic authentication in header",
        "Your access token could not be refreshed. Please log out and sign in again.",
        "Not logged in. Run `codex login`",
    ],
    "rate": [
        "Claude AI usage limit reached|{epoch}",
        'API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}',
        'API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}',
        "stream error: exceeded retry limit, last status: 429 Too Many Requests",
        "You've hit your usage limit. Try again in 3 hours 20 minutes.",
        "getaddrinfo ENOTFOUND api.anthropic.com",
        "API Error: Unable to connect to API (ECONNREFUSED)",
        "request failed: read ECONNRESET",
        "curl: (6) Could not resolve host: api.openai.com",
    ],
    "": ["Error: boom", "API Error: 400 invalid_request_error", "harness exited with code 1"],
}  # fmt: skip


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_harness_adapters_tell_failures_apart(harness):
    adapter = mods.harness.get(harness)
    for kind, texts in REAL_ERRORS.items():
        assert [adapter.classify(t).kind for t in texts] == [kind] * len(texts)
    assert 7100 < adapter.classify(REAL_ERRORS["rate"][0].format(epoch=int(time.time()) + 7200)).wait <= 7200
    assert adapter.classify(REAL_ERRORS["rate"][4]).wait == 3 * 3600 + 20 * 60


FAILING = """
[[agents]]
name = "a"
harness = "command"
command = "echo '{error}'; exit 1"
[[agents]]
name = "b"
harness = "command"
command = "sleep 30"
"""


def failing_run(make, error: str):
    return make(NEVER + FAILING.replace("{error}", error))


def wait_for(cond, timeout: float = 30):
    deadline = time.time() + timeout
    while not cond() and time.time() < deadline:
        time.sleep(0.1)
    assert cond()


def test_an_expired_login_pauses_the_whole_run_at_once(make):
    cfg, db, ctl = failing_run(make, "Invalid API key · Please run /login")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM agents WHERE hold='paused'") == 2)
        time.sleep(1)
    assert db.val("SELECT turns FROM agents WHERE name='a'") == 1  # no turn was burned after it
    assert "log in again" in db.agent("b")["note"]
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule='login' AND agent='a'") == 1
    assert "the run is paused" in db.val("SELECT body FROM messages WHERE channel='general' ORDER BY id DESC")


def test_a_rate_limit_backs_off_without_counting_as_a_failure(make):
    cfg, db, ctl = failing_run(make, f"Claude AI usage limit reached|{int(time.time()) + 3600}")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM incidents WHERE rule='rate-limit'") == 1)
        time.sleep(1)
    a = db.agent("a")
    assert a["hold"] == "" and a["failures"] == 0
    assert a["turns"] == 1  # it waits for the reset, no retry
    assert 3500 < a["not_before"] - time.time() <= 3600 and 3500 < ctl.next_start - time.monotonic() <= 3600


def test_a_rate_limit_without_a_reset_time_backs_off_with_growing_waits(make):
    _, _, ctl = failing_run(make, "x")
    waits = []
    for _ in range(3):
        ctl.next_start = 0
        ctl.back_off("a", 1, 0, "429")
        waits.append(round(ctl.next_start - time.monotonic()))
    assert waits == [30, 60, 120]


def test_a_network_failure_backs_off_and_does_not_pause(make):
    cfg, db, ctl = failing_run(make, "getaddrinfo ENOTFOUND api.anthropic.com")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM incidents WHERE rule='rate-limit'") == 1)
    assert db.agent("a")["hold"] == "" and db.agent("a")["failures"] == 0
    assert 25 < ctl.next_start - time.monotonic() <= 30


def test_a_run_whose_agents_are_failure_paused_does_not_finish_unverified(make):
    cfg, db, ctl = failing_run(make, "Invalid API key · Please run /login")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM agents WHERE hold='paused'") == 2)
        assert "failure" in {b.kind for b in runend.pending(ctl)}
        ctl.idle_seconds = lambda: 9999.0  # as if the swarm had been quiet for hours
        assert mods.stop_when.get("verified")(ctl) == ""
        held_by_operator = "UPDATE agents SET held_by='operator'"  # the same quiet swarm is then finished
        db.x(held_by_operator)
        assert mods.stop_when.get("verified")(ctl) == "unverified"


def test_other_failures_are_retried_and_pause_after_three(make):
    cfg, db, ctl = failing_run(make, "Error: boom")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1)
    assert db.agent("a")["failures"] == 1 and 15 < db.agent("a")["not_before"] - time.time() <= 20
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule IN ('login', 'rate-limit')") == 0


FAKE_CLAUDE = """#!/bin/bash
[ "$1" = "--version" ] && echo "fake" && exit 0
echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"curl localhost/login"}}]}}'
echo '{"type":"user","message":{"content":[{"type":"tool_result","content":"HTTP/1.1 401 Unauthorized  GET /login"}]}}'
echo '{"type":"result","is_error":true,"result":%s}'
exit 1
"""


def fake_claude(make, tmp_path, monkeypatch, error: str):
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / "claude"
    exe.write_text(FAKE_CLAUDE % json.dumps(json.dumps(error)))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    return make(NEVER + '[[agents]]\nname = "a"\nharness = "claude"\n')


def test_what_the_agent_saw_never_decides_what_the_failure_was(make, tmp_path, monkeypatch):
    cfg, db, ctl = fake_claude(make, tmp_path, monkeypatch, "Error: boom")  # tool output says 401 and /login
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1)
    assert db.agent("a")["hold"] == "" and db.agent("a")["failures"] == 1
    assert db.val("SELECT COUNT(*) FROM incidents") == 0


def test_a_failed_claude_turn_that_says_login_pauses_the_run(make, tmp_path, monkeypatch):
    cfg, db, ctl = fake_claude(make, tmp_path, monkeypatch, "Invalid API key · Please run /login")
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["hold"] == "paused")
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule='login'") == 1
