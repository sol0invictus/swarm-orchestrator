import subprocess

from conftest import serving
from test_swarm import NEVER, TEAM

from swarm import board, upkeep
from swarm.metrics import compute


def edit(cfg, name, files, commit=False):
    wt = cfg.worktree(name)
    for path in files:
        (wt / path).write_text(f"{name}\n")
    if commit:
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"{name} edit"], check=True)


def claim(db, owner, title):
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES(?, 'claimed', ?, 1)", title, owner)


def test_agents_changing_the_same_files_are_warned_once(make):
    cfg, db, ctl = make(NEVER + TEAM, files={"README": "base\n", "a.txt": "a\n", "b.txt": "b\n"})
    edit(cfg, "boss", ["a.txt", "b.txt", "boss.txt"])  # uncommitted
    edit(cfg, "w1", ["a.txt", "b.txt", "w1.txt"], commit=True)
    claim(db, "boss", "plan")
    claim(db, "w1", "index")
    heard = []
    emit = ctl.emit
    ctl.emit = lambda event, **what: heard.append(what) if event == "overlap" else emit(event, **what)
    upkeep.scan_overlaps(ctl)
    upkeep.scan_overlaps(ctl)  # told once per pair
    paths = [{"path": p, "agents": ["boss", "w1"]} for p in ("a.txt", "b.txt")]
    assert upkeep.overlaps(ctl) == paths
    assert heard == [{"paths": ["a.txt", "b.txt"], "agents": ["boss", "w1"]}]
    assert "w1 (#2 index) have both changed a.txt, b.txt" in board.inbox(db, "boss")[0]["body"]
    assert "boss (#1 plan) have both changed a.txt, b.txt" in board.inbox(db, "w1")[0]["body"]
    assert db.val("SELECT COUNT(*) FROM incidents WHERE rule='overlap'") == 0
    assert compute(db)["summary"]["overlaps"] == 1
    with serving(cfg, db, ctl) as (call, _):
        assert call("w1", "GET", "/api/overlaps") == (200, paths)


def test_overlaps_skip_ignored_files_and_agents_without_a_task(make):
    cfg, db, ctl = make(NEVER + TEAM, files={"README": "base\n", "a.txt": "a\n", "notes.md": "n\n"})
    for name in ("boss", "w1", "w2"):
        edit(cfg, name, ["notes.md"])
    edit(cfg, "boss", ["a.txt"])
    edit(cfg, "w2", ["a.txt"])  # the reviewer applying a diff: no task
    claim(db, "boss", "plan")
    claim(db, "w1", "index")
    upkeep.scan_overlaps(ctl)
    assert upkeep.overlaps(ctl) == []
    assert not board.inbox(db, "boss")


def test_a_pair_is_told_again_when_its_tasks_change(make):
    cfg, db, ctl = make(NEVER + TEAM, files={"README": "base\n", "a.txt": "a\n"})
    edit(cfg, "boss", ["a.txt"])
    edit(cfg, "w1", ["a.txt"])
    claim(db, "boss", "plan")
    claim(db, "w1", "index")
    upkeep.scan_overlaps(ctl)
    db.x("UPDATE tasks SET status='done' WHERE owner='w1'")
    claim(db, "w1", "search")
    upkeep.scan_overlaps(ctl)
    assert db.meta("overlaps") == "2"


def test_overlap_warnings_can_be_switched_off(make):
    _, _, ctl = make(NEVER + "[limits]\noverlap_warnings = false\n" + TEAM)
    upkeep.watch_overlaps(ctl)
    assert "overlap_thread" not in ctl.state
