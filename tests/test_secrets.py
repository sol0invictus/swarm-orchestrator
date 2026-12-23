import json

import pytest
from conftest import HEAD, run_to_finish

from swarm import redact
from swarm.metrics import export

KEY = "sk-ant-FAKEFAKEFAKE1234567890abcd"
PRINT = f'echo "key={KEY} SWARM_TOKEN=$SWARM_TOKEN"\necho "{{\\"api_key\\": \\"{KEY}\\"}}"\n'


def test_mask_keeps_four_characters_and_hides_the_rest():
    assert redact.mask(f"curl -H 'Authorization: Bearer {KEY}'") == "curl -H 'Authorization: Bearer sk-a" + (
        "*" * (len(KEY) - 4) + "'"
    )
    assert redact.mask("export SWARM_TOKEN=abcdefgh12345") == "export SWARM_TOKEN=abcd*********"
    assert redact.mask('{"token": "abcdefgh12345"}') == '{"token": "abcd*********"}'
    assert redact.mask("max_tokens: 4000 and the token file") == "max_tokens: 4000 and the token file"
    assert redact.mask("corp-key-ZZZZZZZZZZZZ", ["corp-key-(\\w{12,})"]) == "corp-key-ZZZZ********"
    assert redact.mask("see 1234567890ab", known=["1234567890ab"]) == "see 1234********"


# Fake values: (text, the secret in it)
SECRETS = [
    (
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123",
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123",
    ),
    (
        "SLACK=xoxb-FAKE-FAKE-FAKE-not-a-real-token",
        "xoxb-FAKE-FAKE-FAKE-not-a-real-token",
    ),
    ("key AIzaSyA1234567890abcdefghijklmnopqrstuv here", "AIzaSyA1234567890abcdefghijklmnopqrstuv"),
    (
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0",
    ),
    (
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ\n-----END OPENSSH PRIVATE KEY-----",
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ",
    ),
    ("git clone https://deploy:Sup3rS3cretPassw0rd@git.example.com/repo.git", "Sup3rS3cretPassw0rd"),
    ("Authorization: Basic ZGVwbG95OlN1cDNyUzNjcmV0UGFzc3cwcmQ=", "ZGVwbG95OlN1cDNyUzNjcmV0UGFzc3cwcmQ="),
    (
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    ),
    ("export MY_TOKEN_VALUE='abcdefgh12345678'", "abcdefgh12345678"),
    ('{"client_secret": "abcdefghijklmnop1234"}', "abcdefghijklmnop1234"),
    ("x-api-key: 0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
    ("PGPASSWORD=hunter2hunter2 psql", "hunter2hunter2"),
    ("AKIAABCDEFGHIJKLMNOP and ASIAABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
]
ORDINARY = [
    "commit 3f9c2a1b8d7e6f5a4b3c2d1e0f9a8b7c6d5e4f3a on main",
    "run 6f1d2c3b-4a5e-4f60-8b7c-9d0e1f2a3b4c finished",
    "the token count went up; 1200 tokens per turn",
    "max_tokens=100000000 and token_budget: 25000000",
    "see src/swarm/token_store.py:42 and docs/secrets.md",
    "Basic usage is in the README; password rules are in policy.md",
    "https://git.example.com/org/repo.git and ssh://git@host/repo",
]


@pytest.mark.parametrize(("text", "secret"), SECRETS)
def test_each_kind_of_secret_is_masked(text, secret):
    out = redact.mask(text)
    assert secret not in out
    assert redact.mask(json.dumps(text)).count(secret) == 0  # and in JSON-encoded text


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_text_is_left_alone(text):
    assert redact.mask(text) == text


def test_a_planted_key_is_in_no_incident_log_event_export_or_api_answer(make):
    cfg, db, ctl = make(
        HEAD + "[[agents]]\nname = 'w'\nharness = 'command'\ncommand = 'sh {dir}/print.sh'\n",
        {"print.sh": PRINT},
    )
    ctl.incident("w", 1, "secrets", f"curl -H 'x-key: {KEY}' https://example.com $SWARM_TOKEN")
    run_to_finish(cfg, db, ctl)
    secret_values = [KEY, ctl.tokens["w"], db.operator_token()]
    out = export(db, cfg.data_dir / "export")
    where = [p for p in cfg.data_dir.rglob("*") if p.is_file() and p.name != "operator.token"]
    where += [p for p in out.rglob("*") if p.is_file() and p.suffix != ".bundle"]
    for path in where:
        text = path.read_bytes().decode(errors="replace")
        for value in secret_values:
            assert value not in text, f"{value[:6]}... is in {path.name}"
    incident = db.one("SELECT * FROM incidents")
    assert (incident["rule"], incident["agent"], incident["turn"]) == ("secrets", "w", 1)
    log = (cfg.data_dir / "logs" / "w.jsonl").read_text()
    assert "sk-a" in log and "SWARM_TOKEN=" in log  # the lines are kept, their secrets are not
    assert KEY[:4] in incident["excerpt"] and "https://example.com" in incident["excerpt"]


def test_masking_a_long_word_takes_time_in_proportion_to_its_length():
    # One harness line can be megabytes of base64, and it is masked on the event loop.
    import time

    start = time.perf_counter()
    assert redact.mask("A" * 200_000 + " tokentoken" * 5_000, [], []).startswith("AAAA")
    assert time.perf_counter() - start < 2
