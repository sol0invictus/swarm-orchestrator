import json
import time

from conftest import free_port


def test_hub_lists_projects_and_starts_views_and_resumes_runs(tmp_path):
    import threading
    import urllib.error
    import urllib.request

    import uvicorn

    from swarm.hub import Hub, create_hub

    project = tmp_path / "essays"
    project.mkdir()
    (project / "solo.sh").write_text(
        'cat > /dev/null\n[ -f "$SWARM_AGENT.txt" ] && exit 0\nset -e\n'
        'swarm post general "hello from $SWARM_AGENT"\necho x > "$SWARM_AGENT.txt"\n'
        'git add -A && git commit -qm work && swarm submit "work by $SWARM_AGENT"\n'
    )
    (project / "swarm.toml").write_text(
        '[run]\nname = "draft"\nrepo = "workspace"\nquiet_seconds = 2\n[limits]\nmax_turns = 2\n'
        f'[[agents]]\nname = "w"\ncount = 2\nharness = "command"\ncommand = "bash {project}/solo.sh"\n'
    )
    (project / "study.toml").write_text(
        '[study]\nname = "shapes"\nbase = "swarm.toml"\n[[variants]]\nname = "a"\n'
    )
    port = free_port()

    def serve(hub):
        server = uvicorn.Server(uvicorn.Config(create_hub(hub), port=port, log_level="warning"))
        thread = threading.Thread(target=server.run)
        thread.start()
        while not server.started:
            time.sleep(0.05)
        return server, thread

    def call(method, path, body=None, token=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )  # fmt: skip
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def run_named(hub, name):
        (p,) = call("GET", "/api/hub/projects", token=hub.token)[1]
        return next(r for r in p["runs"] if r["name"] == name)

    hub = Hub(tmp_path / "home", f"http://127.0.0.1:{port}")
    server, thread = serve(hub)
    try:
        assert call("GET", "/api/hub/projects", token="wrong")[0] == 401
        assert call("POST", "/api/hub/projects", {"path": str(tmp_path / "nowhere")}, hub.token)[0] == 400
        pid = call("POST", "/api/hub/projects", {"path": str(project)}, hub.token)[1]["id"]
        (p,) = call("GET", "/api/hub/projects", token=hub.token)[1]
        assert (p["name"], p["runs"]) == ("essays", [])
        assert p["configs"] == [{"file": "swarm.toml", "name": "draft", "agents": 2}]
        assert [s["name"] for s in p["studies"]] == ["shapes"]

        # A run started from the hub: its agents reach the board through /r/<key>.
        start = {"project": pid, "config": "swarm.toml", "name": "first"}
        key = call("POST", "/api/hub/runs", start, hub.token)[1]["key"]
        assert "already has a run named first" in call("POST", "/api/hub/runs", start, hub.token)[1]["detail"]
        deadline = time.time() + 60
        while run_named(hub, "first")["state"] != "finished":
            assert time.time() < deadline, "the run did not finish"
            time.sleep(0.3)
        run = run_named(hub, "first")
        assert (run["merged"], run["agents"], run["here"]) == (2, 2, True)
        code, state = call("GET", f"/r/{key}/api/state", token=hub.token)  # the hub's token opens every run
        assert code == 200 and state["run"]["name"] == "first"
        posts = call("GET", f"/r/{key}/api/messages?channel=general", token=hub.token)[1]
        assert {m["body"] for m in posts} == {"hello from w1", "hello from w2"}
        assert call("GET", f"/r/{key}/api/state", token="wrong")[0] == 401
        assert call("GET", "/r/nope/api/state", token=hub.token)[0] == 404
        # A finished run the hub still holds can be reopened without a restart.
        assert call("POST", f"/api/hub/runs/{key}/resume", {}, hub.token)[0] == 200
        assert run_named(hub, "first")["state"] == "running"
        assert call("POST", f"/api/hub/runs/{key}/resume", {}, hub.token)[0] == 400
        deadline = time.time() + 60
        while run_named(hub, "first")["state"] != "finished":
            assert time.time() < deadline, "the reopened run did not finish"
            time.sleep(0.3)
    finally:
        server.should_exit = True
        thread.join()

    # After a restart the run is opened for viewing only, until it is resumed.
    hub = Hub(tmp_path / "home", f"http://127.0.0.1:{port}")
    server, thread = serve(hub)
    try:
        assert (run_named(hub, "first")["state"], run_named(hub, "first")["here"]) == ("finished", False)
        assert call("GET", f"/r/{key}/api/state", token=hub.token)[1]["run"]["name"] == "first"
        code, refused = call("POST", f"/r/{key}/api/tasks", {"title": "more"}, hub.token)
        assert code == 409 and "viewing only" in refused["detail"]
        assert call("POST", f"/api/hub/runs/{key}/resume", {}, hub.token)[0] == 200
        assert call("POST", f"/r/{key}/api/tasks", {"title": "more"}, hub.token)[0] == 200
        assert run_named(hub, "first")["state"] == "running"
        assert call("POST", f"/api/hub/runs/{key}/stop", {}, hub.token)[0] == 200
        assert run_named(hub, "first")["state"] == "stopped"
        call("POST", f"/api/hub/projects/{pid}/remove", {}, hub.token)
        assert call("GET", "/api/hub/projects", token=hub.token)[1] == []
    finally:
        server.should_exit = True
        thread.join()
