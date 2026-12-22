from conftest import run_to_finish
from test_swarm import HEAD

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
