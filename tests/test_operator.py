"""What the operator does to a run: compact answers, waiting, live limits, one-time links, code version."""

import json
import time
import urllib.error
import urllib.request

import pytest
from conftest import serving
from test_mcp import IDLE, hub_home  # noqa: F401

from swarm import board, metrics
from swarm import mcp_server as m


def test_limits_change_live_and_other_settings_are_refused_with_the_reason(make):
    cfg, db, ctl = make(IDLE)
    with serving(cfg, db, ctl) as (call, _):
        _, done = call("human", "POST", "/api/set", {"setting": "limits.max_run_minutes=720"})
        assert (done["was"], done["now"], cfg.limits.max_run_minutes) == (0, 720, 720)
        assert db.one("SELECT data FROM events WHERE kind='setting'")
        for bad, why in (
            ("run.name=x", "only limits"),
            ("limits.nope=1", "[limits]: unknown key 'nope'"),
            ("limits.max_turns=many", "max_turns must be a whole number, not 'many'"),
        ):
            code, answer = call("human", "POST", "/api/set", {"setting": bad})
            assert code == 400 and why in answer["detail"]


def test_a_dashboard_link_works_once_and_gives_the_token_only_in_exchange(make):
    cfg, db, ctl = make(IDLE)
    with serving(cfg, db, ctl) as (call, _):
        code = call("human", "POST", "/api/link", {})[1]["code"]
        url = f"http://127.0.0.1:{cfg.run.port}/api/exchange"

        def exchange():
            req = urllib.request.Request(url, data=json.dumps({"code": code}).encode(), method="POST")
            req.add_header("Content-Type", "application/json")
            return json.load(urllib.request.urlopen(req))

        assert exchange() == {"token": db.operator_token()}
        with pytest.raises(urllib.error.HTTPError) as e:
            exchange()
        assert e.value.code == 401


def test_the_code_version_is_recorded_and_a_change_on_resume_is_announced(make):
    cfg, db, ctl = make(IDLE)
    db.set_meta("code_version", "0.0.1+old")
    with serving(cfg, db, ctl) as (call, _):
        assert (
            call("human", "GET", "/api/state")[1]["run"]["code_version"]
            == db.meta("code_version")
            != "0.0.1+old"
        )
        summary = metrics.compute(db)["summary"]
        assert summary["code_version"] == db.meta("code_version")
        assert db.meta("code_version") in metrics.report_html(metrics.compute(db), "t")
        said = [x["body"] for x in db.q("SELECT body FROM messages WHERE channel='general'")]
        assert any("resumed on different code: 0.0.1+old" in x for x in said)


def test_status_tasks_and_submissions_are_compact_and_wait_returns_on_events(make, tmp_path, hub_home):  # noqa: F811
    cfg, db, ctl = make(IDLE)
    with serving(cfg, db, ctl) as (_call, _):
        m.http(*m.hub(), "POST", "/api/hub/projects", {"path": str(tmp_path)})
        goal = cfg.run.goal
        assert m.status("served")["state"] == "running (served outside the hub)"
        assert m.status("served")["goal"] == goal.strip().split("\n")[0]
        m.add_task("served", "First", body="a long body\nover lines")
        assert m.tasks("served") == [{"id": 1, "status": "open", "title": "First"}]
        assert m.tasks("served", id=1)["body"].startswith("a long body")
        assert m.status("served")["unfinished_tasks"] == [{"id": 1, "owner": "", "title": "First"}]

        db.x(
            "INSERT INTO submissions(ts, agent, title, status, reason, detail) VALUES(?,?,?,?,?,?)",
            time.time(), "quiet", "Work", "rejected", "review", "not enough",
        )  # fmt: skip
        db.x(
            "INSERT INTO reviews(ts, sub, reviewer, verdict, comment) VALUES(?,?,?,?,?)",
            time.time(),
            1,
            "r",
            "reject",
            "add a test",
        )
        assert m.submissions("served") == [{"id": 1, "agent": "quiet", "title": "Work", "status": "rejected"}]
        full = m.submissions("served", id=1)
        assert full["detail"] == "not enough" and full["reviews"][0]["comment"] == "add a test"

        assert m.wait("served", "merged", timeout=0.01)["event"] == "timeout"
        board.post(db, "quiet", "general", "@human which one?", kind="question")
        assert m.wait("served", "needs-operator", timeout=1)["event"] == "needs-operator"
