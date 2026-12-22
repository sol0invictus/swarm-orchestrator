"""Review overflow, and the metrics that show who the bottleneck is."""

import time

from swarm.metrics import compute

CFG = """
[run]
name = "t"
repo = "repo"
port = {port}
stop_when = "never"
[org]
review_by = "manager"
review_overflow = 1
[merge]
required_reviews = 1
[[agents]]
name = "lead"
harness = "command"
command = "true"
[[agents]]
name = "w"
harness = "command"
command = "true"
count = 3
reports_to = "lead"
"""


def submission(db, ts=1.0, status="in_review", agent="w1", finished=None) -> int:
    return db.x(
        "INSERT INTO submissions(ts, agent, branch, sha, title, status, finished) VALUES(?,?,'b','s','t',?,?)",
        ts, agent, status, finished,
    )[0]  # fmt: skip


def asked(db, ctl, sid, author="w1") -> str:
    ctl.mq._ask_review(sid, author, "t", ctl.mq._reviewers(author))
    return db.val("SELECT reviewers FROM submissions WHERE id=?", sid)


def test_the_next_submission_goes_to_another_reviewer_when_one_has_too_many_waiting(make):
    _, db, ctl = make(CFG)
    first, second, third = (asked(db, ctl, submission(db)) for _ in range(3))
    assert (first, second) == (",lead,", ",lead,")  # one waiting is not more than one
    assert third in (",w2,", ",w3,")  # two are
    # The one it went to can review it, though review_by = "manager" names only the lead.
    assert ctl.mq.review(third.strip(","), 3, True, "read it") == "approved"
    # An answered submission is no longer waiting: the lead is asked again once it has caught up.
    for sid in (1, 2):
        ctl.mq.review("lead", sid, True, "ok")
    assert asked(db, ctl, submission(db)) == ",lead,"


def test_without_overflow_the_manager_gets_them_all(make):
    _, db, ctl = make(CFG.replace("review_overflow = 1", "review_overflow = 0"))
    assert {asked(db, ctl, submission(db)) for _ in range(4)} == {",lead,"}


def test_metrics_show_review_latency_rework_and_queue_wait(make):
    _, db, _ = make(CFG)
    now = time.time()
    a = submission(db, now - 3600, "merged", finished=now - 600)  # reviewed after 10 min, merged 50 min later
    b = submission(db, now - 3600, "rejected", finished=now - 1800)  # reviewed after 30 min
    for sub, minutes, verdict in ((a, 10, "approve"), (b, 30, "reject")):
        db.x(
            "INSERT INTO reviews(ts, sub, reviewer, verdict, comment) VALUES(?,?,?,?,'c')",
            now - 3600 + minutes * 60, sub, "lead", verdict,
        )  # fmt: skip
    s = compute(db)["summary"]
    assert round(s["median_minutes_to_verdict"]) == 20 and round(s["max_minutes_to_verdict"]) == 30
    assert s["submissions_per_merge"] == 2
    assert round(s["median_minutes_queue_wait"]) == 40
