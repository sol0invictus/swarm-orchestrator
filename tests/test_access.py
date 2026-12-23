"""Who may call what on the HTTP API, and what an agent's text becomes when it is stored."""

import json
import re
import urllib.error
import urllib.request

import pytest
from conftest import NEVER, WORKERS, serving
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute

from swarm import auth
from swarm.server import create_app

CHAIN = NEVER + '[org]\ncomms = "chain"\n' + WORKERS.format(n=2) + 'reports_to = "boss"\n'
CHAIN += '[[agents]]\nname = "boss"\nharness = "command"\ncommand = "true"\n'
CHAIN += '[[agents]]\nname = "c"\nharness = "command"\ncommand = "true"\n'


def request(cfg, method: str, path: str, token: str | None, body: dict | None = None) -> int:
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    data = json.dumps(body or {}).encode() if method != "GET" else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{cfg.run.port}{path}", method=method, data=data, headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_every_route_refuses_a_caller_without_a_token_and_an_agent_on_an_operator_route(make):
    cfg, db, ctl = make(CHAIN)
    app = create_app(cfg, db, ctl)
    routes = [
        (m, r) for r in app.routes if isinstance(r, APIRoute) and r.path not in auth.PUBLIC for m in r.methods
    ]
    with serving(cfg, db, ctl) as (call, _):
        for method, route in routes:
            path = re.sub(r"\{[^}]+\}", "1", route.path)
            assert request(cfg, method, path, None) == 401, (method, route.path)
            assert request(cfg, method, path, "not-a-token") == 401, (method, route.path)
            if auth.required(route, app.state.guards) == "operator":
                assert request(cfg, method, path, ctl.token("w1")) == 403, (method, route.path)
        # a run whose setup never finished has no operator: every caller is refused, none gets a 500
        known = db.meta("operator_hash")
        db.x("DELETE FROM meta WHERE key='operator_hash'")
        assert request(cfg, "GET", "/api/agents", "anything") == 401
        db.set_meta("operator_hash", known)
        assert call("human", "GET", "/api/state")[0] == 200 and call("w1", "GET", "/api/agents")[0] == 200
    assert len(routes) > 50 and sum(auth.required(r, app.state.guards) == "operator" for _, r in routes) > 20


def test_a_route_that_says_nothing_of_who_may_call_it_cannot_be_served(make):
    cfg, db, _ = make(CHAIN)
    g = auth.guards(db, cfg)
    app = FastAPI()

    @app.get("/api/open")
    def anybody():
        return {}

    with pytest.raises(RuntimeError, match="/api/open does not say who may call it"):
        auth.enforce(app, g)
    guarded = FastAPI()
    guarded.get("/api/mine")(lambda me=Depends(g.agent): {})
    auth.enforce(guarded, g)


def test_chain_comms_hold_for_hand_built_dm_channels(make):
    cfg, db, ctl = make(CHAIN)
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "POST", "/api/dm", {"to": "c", "body": "hi"})[0] == 400
        for channel in ("dm:c:w1", "dm:boss:c:w1", "dm:w1:w1", "dm:nobody:w1", "dm:w1:c"):
            status, said = call("w1", "POST", "/api/messages", {"channel": channel, "body": "hi"})
            assert status == 400, (channel, said)
        assert call("w1", "POST", "/api/messages", {"channel": "dm:boss:w1", "body": "hi boss"})[0] == 200
        assert call("w1", "POST", "/api/dm", {"to": "human", "body": "hi operator"})[0] == 200
    assert {m["channel"] for m in db.q("SELECT channel FROM messages WHERE author='w1'")} == {
        "dm:boss:w1",
        "dm:human:w1",
    }
    assert not db.q("SELECT 1 FROM inbox WHERE agent='c'")


def test_how_reviewers_did_on_plants_is_the_operators_alone(make):
    cfg, db, ctl = make(CHAIN)
    with serving(cfg, db, ctl) as (call, _):
        mine, theirs = call("human", "GET", "/api/records")[1], call("w1", "GET", "/api/records")[1]
    assert all("plants_caught" in r and "bad_approvals" in r for r in mine)
    assert theirs and not any("plants_caught" in r or "bad_approvals" in r for r in theirs)
    assert [r["score"] for r in theirs] == [r["score"] for r in mine]


def test_an_agents_secrets_are_masked_before_they_are_stored(make):
    cfg, db, ctl = make(CHAIN)
    key = "AKIAABCDEFGHIJKLMNOP"
    with serving(cfg, db, ctl) as (call, _):
        call("w1", "POST", "/api/messages", {"channel": "dm:boss:w1", "body": f"the key is {key}"})
        task = call("boss", "POST", "/api/tasks", {"title": f"rotate {key}", "body": f"api_key={key}"})[1][
            "id"
        ]
        call("boss", "POST", f"/api/tasks/{task}/assign", {"to": "w1"})
        call("w1", "POST", f"/api/tasks/{task}/done", {"result": f"done, it was {key}"})
        call("human", "POST", "/api/messages", {"channel": "general", "body": f"operator: {key}"})
    stored = json.dumps(
        [db.q("SELECT body FROM messages WHERE author!='human'"), db.q("SELECT * FROM tasks")]
    )
    assert key not in stored and "AKIA****" in stored
    assert (
        db.val("SELECT body FROM messages WHERE author='human'") == f"operator: {key}"
    )  # the operator's own text is theirs
