import json

from conftest import serving

MOD = """
from swarm import mods


@mods.rule("post")
def reroute(ctl, me, channel, body, **_):
    if channel == "general" and body.startswith("ops:"):
        return {"channel": "ops", "body": body[4:].strip()}
    return ""


@mods.rule("post")
def tag(ctl, me, channel, body, **_):
    return {"body": body + " [seen " + channel + "]"} if channel == "ops" else ""


@mods.rule("done")
def wrong(ctl, me, **_):
    return {"nothing": 1}
"""
TOML = """
[run]
name = "t"
repo = "repo"
port = {port}
stop_when = "never"
mods = ["{dir}/changer.py"]
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 2
"""


def test_a_rule_can_change_an_action(make, tmp_path):
    (tmp_path / "changer.py").write_text(MOD)
    cfg, db, ctl = make(TOML)
    with serving(cfg, db, ctl) as (call, _):
        # Rules run in order and each sees the previous one's changes; the caller uses the result.
        said = call("w1", "POST", "/api/messages", {"channel": "general", "body": "ops: disk full"})
        assert said[0] == 200
        m = db.one("SELECT channel, body FROM messages WHERE id=?", said[1]["id"])
        assert (m["channel"], m["body"]) == ("ops", "disk full [seen ops]")
        # The change is in the event log. The operator is not asked, so is never changed.
        logged = json.loads(db.one("SELECT data FROM events WHERE kind='rule'")["data"])
        assert logged["post"]["channel"] == ["general", "ops"]
        call("human", "POST", "/api/messages", {"channel": "general", "body": "ops: hi"})
        assert db.one("SELECT channel FROM messages ORDER BY id DESC")["channel"] == "general"
        assert db.val("SELECT COUNT(*) FROM events WHERE kind='rule'") == 1
        # A value the action does not have is a mistake in the rule, and refuses the action.
        task = call("human", "POST", "/api/tasks", {"title": "t"})[1]["id"]
        call("w2", "POST", f"/api/tasks/{task}/claim")
        code, err = call("w2", "POST", f"/api/tasks/{task}/done", {"result": "x"})
        assert code == 400 and "nothing" in err["detail"]
