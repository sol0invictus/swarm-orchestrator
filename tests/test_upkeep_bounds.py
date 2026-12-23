"""What a long run keeps does not grow without bound, and two checkpoints at once both succeed."""

import threading
import time

from conftest import NEVER, TEAM, serving, wait_for
from test_overlaps import claim, edit

from swarm import upkeep

CHATTY = '[[agents]]\nname = "a"\nharness = "command"\ncommand = "cat >/dev/null; seq 1 3000"\n'


def test_an_agents_log_is_rotated_at_its_cap_keeping_one_old_file(make):
    cfg, db, ctl = make(NEVER + "[limits]\nmax_turns = 1\nmax_log_mb = 0.002\n" + CHATTY)
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] == 1, 60)
    logs = sorted(p.name for p in (cfg.data_dir / "logs").iterdir())
    assert logs == ["a.jsonl", "a.jsonl.1"]
    cap = 0.002 * 2**20
    assert all((cfg.data_dir / "logs" / n).stat().st_size < cap + 100 for n in logs)


def test_overlap_warnings_forget_pairs_that_no_longer_overlap(make):
    cfg, db, ctl = make(NEVER + TEAM, files={"README": "base\n", "a.txt": "a\n"})
    edit(cfg, "boss", ["a.txt"])
    edit(cfg, "w1", ["a.txt"])
    claim(db, "boss", "plan")
    claim(db, "w1", "index")
    upkeep.scan_overlaps(ctl)
    assert len(ctl.state["overlap_told"]) == 1
    db.x("UPDATE tasks SET status='done'")  # their tasks are done: no pair holds tasks any more
    upkeep.scan_overlaps(ctl)
    assert ctl.state["overlap_told"] == {}


def test_two_checkpoints_at_once_both_succeed(make):
    _, db, ctl = make(NEVER + TEAM)
    made, errors = [], []
    meta = db.meta

    def slow_meta(key, default=None):  # widen the gap between reading the count and writing it
        value = meta(key, default)
        if key == "checkpoints":
            time.sleep(0.3)
        return value

    db.meta = slow_meta

    def save(label):
        try:
            made.append(ctl.checkpoint(label)["id"])
        except Exception as e:  # noqa: BLE001 - the test reports any failure
            errors.append(e)

    threads = [threading.Thread(target=save, args=(label,)) for label in ("manual", "auto")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and sorted(made) == [1, 2]
