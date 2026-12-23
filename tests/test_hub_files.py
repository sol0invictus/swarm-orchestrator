import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest
import uvicorn
from conftest import free_port, wait_for

from swarm.hub import Hub, create_hub

BASE = (
    '[run]\nname = "draft"\nrepo = "workspace"\nquiet_seconds = 2\n[limits]\nmax_turns = 1\n'
    '[[agents]]\nname = "w"\nharness = "command"\ncommand = "cat > /dev/null"\n'
)
STUDY = '[study]\nname = "shapes"\nbase = "swarm.toml"\nclone_repo = false\n[[variants]]\nname = "a"\n'


@pytest.fixture
def hub(tmp_path):
    project = tmp_path / "essays"
    project.mkdir()
    (project / "swarm.toml").write_text(BASE)
    port = free_port()
    hub = Hub(tmp_path / "home", f"http://127.0.0.1:{port}")
    hub.add(str(project))
    server = uvicorn.Server(uvicorn.Config(create_hub(hub), port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    wait_for(lambda: server.started)

    def call(method, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {hub.token}", "Content-Type": "application/json"},
        )  # fmt: skip
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    call.project = project
    call.id = hub.projects()[0]["id"]
    yield hub, call
    server.should_exit = True
    thread.join()


def test_a_config_is_read_created_from_the_starter_and_edited(hub):
    _, call = hub
    base = f"/api/hub/projects/{call.id}/files"
    assert call("GET", f"{base}/swarm.toml") == (200, {"text": BASE})
    assert call("POST", f"{base}/second.toml", {"new": True}) == (200, {"kind": "config"})
    assert 'name = "new-run"' in (call.project / "second.toml").read_text()
    edited = BASE.replace("draft", "edited")
    assert call("POST", f"{base}/swarm.toml", {"text": edited}) == (200, {"kind": "config"})
    assert (call.project / "swarm.toml").read_text() == edited
    names = [c["name"] for c in call("GET", "/api/hub/projects")[1][0]["configs"]]
    assert sorted(names) == ["edited", "new-run"]


def test_a_bad_file_is_refused_and_nothing_is_written(hub):
    _, call = hub
    base = f"/api/hub/projects/{call.id}/files"
    code, body = call("POST", f"{base}/swarm.toml", {"text": "[run\nname="})
    assert code == 400 and "not valid TOML" in body["detail"]
    code, body = call("POST", f"{base}/swarm.toml", {"text": BASE + "[bogus]\n"})
    assert code == 400 and "the config: unknown key 'bogus'" in body["detail"]
    assert call("POST", f"{base}/swarm.toml", {"text": "x = 1"})[1]["detail"].startswith("neither")
    assert (call.project / "swarm.toml").read_text() == BASE
    assert "already exists" in call("POST", f"{base}/swarm.toml", {"new": True, "text": BASE})[1]["detail"]
    assert "no other.toml" in call("POST", f"{base}/other.toml", {"text": BASE})[1]["detail"]
    assert call("POST", f"{base}/swarm.toml", {})[1]["detail"] == "an edit needs the new text"
    for bad in (".check.toml", "notes.txt"):
        assert call("GET", f"{base}/{bad}")[0] == 400


def test_a_goal_is_planned_into_a_new_config(hub, monkeypatch):
    _, call = hub
    asked = []

    def propose(goal, out, repo, harness, model, agents, max_turns, *rest):
        asked.append((goal, out.name, harness))
        out.write_text(BASE.replace("draft", "planned"))
        return "proposed"

    monkeypatch.setattr("swarm.plan.propose", propose)
    base = f"/api/hub/projects/{call.id}/files"
    assert call("POST", f"{base}/plan.toml", {"new": True, "goal": "write a guide"}) == (
        200,
        {"kind": "config"},
    )
    assert asked == [("write a guide", "plan.toml", "claude")]
    assert "goal makes a new config" in call("POST", f"{base}/swarm.toml", {"goal": "x"})[1]["detail"]


def test_a_study_is_started_from_the_hub_and_reports(hub):
    h, call = hub
    base = f"/api/hub/projects/{call.id}/files"
    assert (
        call(
            "POST",
            f"{base}/missing-base.toml",
            {"new": True, "text": STUDY.replace("swarm.toml", "none.toml")},
        )[0]
        == 400
    )
    assert call("POST", f"{base}/study.toml", {"new": True, "text": STUDY}) == (200, {"kind": "study"})
    assert call("POST", "/api/hub/studies", {"project": call.id, "file": "swarm.toml"})[0] == 400
    assert call("POST", "/api/hub/studies", {"project": call.id, "file": "study.toml"})[0] == 200
    assert (
        "already running"
        in call("POST", "/api/hub/studies", {"project": call.id, "file": "study.toml"})[1]["detail"]
    )
    wait_for(lambda: h.studies[(call.id, "shapes")].poll() is not None)
    (study,) = call("GET", "/api/hub/projects")[1][0]["studies"]
    assert study["running"] is False and study["report"] is True
    assert "Study shapes" in h.study_report(call.id, "shapes")


def test_a_running_study_is_known_from_disk_to_a_new_hub(hub, tmp_path):
    h, call = hub
    base = f"/api/hub/projects/{call.id}/files"
    call("POST", f"{base}/study.toml", {"new": True, "text": STUDY})
    pidfile = call.project / ".swarm" / "studies" / "shapes" / "study.pid"
    pidfile.parent.mkdir(parents=True)
    pidfile.write_text(str(os.getpid()))  # a live process, as if an earlier hub had started the study
    again = Hub(h.file.parent, h.url)
    assert again.projects()[0]["studies"][0]["running"] is True
    with pytest.raises(ValueError, match="already running"):
        again.start_study(call.id, "study.toml")
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    pidfile.write_text(str(gone.pid))
    assert again.projects()[0]["studies"][0]["running"] is False


def test_a_planned_file_that_fails_the_check_is_removed(hub, monkeypatch):
    _, call = hub
    monkeypatch.setattr("swarm.plan.propose", lambda goal, out, *rest: out.write_text("x = 1\n"))
    code, body = call("POST", f"/api/hub/projects/{call.id}/files/plan.toml", {"new": True, "goal": "g"})
    assert code == 400 and body["detail"].startswith("neither")
    assert not (call.project / "plan.toml").exists()
    assert not (call.project / ".check.toml").exists()
