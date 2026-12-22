"""Track records that act: one score from `swarm record`, used by auctions, reviewer choice and policies."""

from swarm import board, mods
from swarm.metrics import score, scores
from swarm.protocols import Auction

CFG = """
[run]
name = "t"
repo = "repo"
port = {port}
stop_when = "never"
[org]
use_records = true
hire = "record"
fire = "record"
review_by = "anyone"
max_agents = 9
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


def add_submissions(db, agent, status, n):
    for _ in range(n):
        db.x(
            "INSERT INTO submissions(ts, agent, branch, sha, title, status) VALUES(1,?,'b','s','t',?)",
            agent, status,
        )  # fmt: skip


def test_score_is_the_share_of_good_outcomes(make):
    new = {"merged": 0, "plants_caught": 0, "rejected": 0, "bad_approvals": 0}
    assert score(new) == 0.5
    assert score({**new, "merged": 4}) == 5 / 6
    assert score({**new, "rejected": 1, "bad_approvals": 1}) == 1 / 5  # a bad approval counts twice


def test_auction_bids_are_discounted_by_record_and_ties_go_to_the_better_one():
    bids = [{"agent": "a", "turns": 4, "ts": 1}, {"agent": "b", "turns": 3, "ts": 2}]
    auction = Auction()
    assert auction.winner(bids, {})["agent"] == "b"  # without records: the earliest finish
    assert auction.winner(bids, {}, {"a": 0.9, "b": 0.1})["agent"] == "a"
    tie = [{"agent": "a", "turns": 3, "ts": 1}, {"agent": "b", "turns": 3, "ts": 2}]
    assert auction.winner(tie, {}, {"a": 0.4, "b": 0.6})["agent"] == "b"


def test_reviewers_with_the_best_record_are_asked_first(make):
    _, db, ctl = make(CFG)
    add_submissions(db, "w1", "merged", 3)
    add_submissions(db, "w3", "rejected", 2)
    add_submissions(db, "lead", "in_review", 1)
    ctl.mq._ask_review(1, "lead", "t", ["w1", "w2", "w3"])
    asked = [a for a in ("w1", "w2", "w3") if board.inbox(db, a)]
    assert asked == ["w1"]


def test_fire_and_hire_by_record(make):
    _, db, ctl = make(CFG)
    add_submissions(db, "w1", "rejected", 3)  # 0.2
    add_submissions(db, "w2", "merged", 1)
    assert scores(db)["w1"] < 0.35 <= scores(db)["w2"]
    assert mods.fire.get("record")(ctl, "lead") == {"w1"}  # only the poor record, only below the manager
    assert mods.hire.get("record")(ctl, "w2") == ""
    add_submissions(db, "w3", "rejected", 1)  # 1/3
    assert "your record scores 0.33" in mods.hire.get("record")(ctl, "w3")
