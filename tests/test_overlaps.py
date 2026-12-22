import subprocess

from conftest import serving
from test_swarm import NEVER, TEAM

from swarm import board, upkeep
from swarm.metrics import compute


def test_agents_changing_the_same_file_are_warned_once(make):
    cfg, db, ctl = make(NEVER + TEAM, files={"README": "base\n", "a.txt": "a\n"})
    for name, edit in (("boss", "uncommitted"), ("w1", "committed")):
        wt = cfg.worktree(name)
        (wt / "a.txt").write_text(f"{name}\n")
        (wt / f"{name}.txt").write_text("mine\n")  # a new file only this agent has
        if edit == "committed":
            subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "w1 edit"], check=True)
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('index', 'claimed', 'w1', 1)")
    heard = []
    emit = ctl.emit
    ctl.emit = lambda event, **what: (
        heard.append((what["path"], what["agents"])) if event == "overlap" else emit(event, **what)
    )
    upkeep.scan_overlaps(ctl)
    upkeep.scan_overlaps(ctl)  # told once per pair and file
    assert upkeep.overlaps(ctl) == [{"path": "a.txt", "agents": ["boss", "w1"]}]
    assert heard == [("a.txt", ["boss", "w1"])]
    assert "w1 (#1 index) have both changed a.txt" in board.inbox(db, "boss")[0]["body"]
    assert "boss (no task) have both changed a.txt" in board.inbox(db, "w1")[0]["body"]
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule='overlap'") == 1
    assert compute(db)["summary"]["overlaps"] == 1
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "GET", "/api/overlaps") == (200, [{"path": "a.txt", "agents": ["boss", "w1"]}])


def test_overlap_warnings_can_be_switched_off(make):
    _, _, ctl = make(NEVER + "[limits]\noverlap_warnings = false\n" + TEAM)
    upkeep.watch_overlaps(ctl)
    assert "overlap_thread" not in ctl.state
