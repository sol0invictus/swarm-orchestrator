import pytest
from conftest import HEAD, NEVER, TEAM, WORKERS, run_to_finish

from swarm import board
from swarm.metrics import compute

VOTE_AND_BID = """
prompt=$(cat)
set -e
if echo "$prompt" | grep -q "swarm vote 1 <option"; then swarm vote 1 2 --why "it renders"; fi
for id in $(echo "$prompt" | grep -o "You won task #[0-9]*" | grep -o "[0-9]*$"); do
  swarm done "$id" --result "did $id"
done
if echo "$prompt" | grep -q "could bid on"; then
  swarm claim 1 2>&1 | grep -q "tasks are auctioned"
  for id in $(swarm tasks | grep -o "^#[0-9]* open" | grep -o "[0-9]*"); do swarm bid "$id" 1 --why quick || true; done
fi
"""


def test_decisions_take_rounds_and_follow_their_rule(make):
    from swarm import protocols

    cfg, db, ctl = make(
        NEVER
        + '[decide]\nrounds = 2\n[[decisions]]\nquestion = "Which format?"\noptions = ["markdown", "html"]\n'
        + '[[tasks]]\ntitle = "write it"\n'
        + TEAM
    )

    def told(agent):
        return board.inbox(db, agent)[-1]["body"]

    # A decision in the config is put to everyone at the start, and work waits on it.
    assert "Decision #1, round 1 of 2" in told("w1") and "swarm vote 1 <option number>" in told("w1")
    assert protocols.gating(db) == [1]
    prompt = ctl._next_prompt(ctl.specs["w1"], db.agent("w1"))[0]
    assert "Work waits on this" in prompt and "swarm vote <id> <option number>" in prompt
    with pytest.raises(ValueError, match="from 1 to 2"):
        protocols.vote(db, cfg, "w1", 1, 3, "")
    # Round one is split, so everyone sees the reasons and votes again.
    for agent, choice in (("boss", 1), ("w1", 1), ("w2", 2), ("w3", 2)):
        assert protocols.vote(db, cfg, agent, 1, choice, f"{agent} says so") == "open"
    # it quotes a few reasons, one for each option first: not every voter's to every voter
    said = told("w2")
    assert "round 2 of 2" in said and "split: 2 for 1, 2 for 2" in said
    assert (
        "boss chose 1: boss says so" in said and "w2 chose 2: w2 says so" in said and "w3 says so" not in said
    )
    for agent, choice in (("boss", 1), ("w1", 1), ("w2", 1)):
        protocols.vote(db, cfg, agent, 1, choice, "")
    assert protocols.vote(db, cfg, "w3", 1, 2, "") == "decided"
    assert told("w3") == (
        "Decision #1 is settled: Which format? -> markdown (3 of 4 votes in round 2). Act on it."
    )
    assert protocols.gating(db) == [] and "Which format? -> markdown" in ctl._kickoff(ctl.specs["w1"], False)
    with pytest.raises(ValueError, match="already settled"):
        protocols.vote(db, cfg, "w1", 1, 1, "")

    # Leader: the most senior voter's choice stands, whatever the count.
    lead = protocols.open_decision(db, cfg, "w1", "Split the work?", ["yes", "no"], rule="leader", rounds=1)
    for agent, choice in (("w1", 1), ("w2", 1), ("w3", 1), ("boss", 2)):
        protocols.vote(db, cfg, agent, lead, choice, "")
    # Consensus: a unanimous round ends the debate early.
    agreed = protocols.open_decision(db, cfg, "boss", "Ship it?", ["yes", "no"], rule="consensus", rounds=3)
    for agent in ("boss", "w1", "w2", "w3"):
        protocols.vote(db, cfg, agent, agreed, 1, "")
    # A round that runs out of time closes with the votes it has.
    late = protocols.open_decision(db, cfg, "boss", "Tabs?", ["tabs", "spaces"], rounds=1)
    protocols.vote(db, cfg, "w2", late, 2, "")
    db.x("UPDATE decisions SET round_started=0 WHERE id=?", late)
    protocols.tick(db, cfg)
    got = {d["id"]: d for d in protocols.view(db)}
    assert (got[lead]["outcome"], got[lead]["detail"]) == (2, "chosen by boss; 1 of 4 voted for it")
    assert (got[agreed]["outcome"], got[agreed]["round"], got[agreed]["unanimous"]) == (1, 1, 1)
    assert (got[late]["outcome"], got[late]["detail"]) == (2, "1 of 1 votes in round 1")
    s = compute(db)["summary"]
    assert (s["decisions"], s["decisions_settled"], s["vote_change_share"]) == (4, 4, 0.25)
    assert (s["decisions_unanimous_share"], s["mean_decision_rounds"]) == (0.5, 1.25)


def test_auction_gives_a_task_to_whoever_would_finish_first(make):
    from swarm import protocols

    cfg, db, ctl = make(
        NEVER + '[org]\nclaim = "auction"\n[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n' + TEAM
    )
    assert "swarm bid <id> <turns>" in ctl._kickoff(ctl.specs["w1"], False)
    with pytest.raises(ValueError, match="1 or more"):
        protocols.bid(db, cfg, "w1", 1, 0, "")
    for agent, turns in (("w1", 3), ("w2", 2)):
        protocols.bid(db, cfg, agent, 1, turns, "")
    protocols.tick(db, cfg)
    assert db.one("SELECT status FROM tasks WHERE id=1")["status"] == "open"  # two agents may still bid
    for agent, turns in (("w3", 5), ("boss", 9)):
        protocols.bid(db, cfg, agent, 1, turns, "")
    protocols.tick(db, cfg)  # everyone has bid: the lowest wins
    assert db.one("SELECT owner, assigned_by FROM tasks WHERE id=1") == {
        "owner": "w2",
        "assigned_by": "auction",
    }
    assert (
        "You won task #1 (one) with your bid of 2 turn(s), out of 4 bid(s)"
        in board.inbox(db, "w2")[-1]["body"]
    )
    # w2 bids lowest again, but it is busy for 2 turns, so w1 would finish first.
    for agent, turns in (("w2", 2), ("w1", 3)):
        protocols.bid(db, cfg, agent, 2, turns, "")
    assert protocols.pending(db)
    db.x("UPDATE bids SET ts=0 WHERE task=2")  # the bidding window has passed
    protocols.tick(db, cfg)
    assert db.one("SELECT owner FROM tasks WHERE id=2")["owner"] == "w1" and not protocols.pending(db)
    s = compute(db)["summary"]
    assert (s["auctions"], s["mean_bids_per_auction"]) == (2, 3)


def test_scripted_agents_vote_then_bid_for_the_work(make):
    cfg, db, ctl = make(
        HEAD
        + '[org]\nclaim = "auction"\nauction_seconds = 600\n[limits]\nmax_turns = 6\n'  # closes when all have bid
        + '[[decisions]]\nquestion = "Which format?"\noptions = ["markdown", "html"]\n'
        + '[[tasks]]\ntitle = "one"\n[[tasks]]\ntitle = "two"\n'
        + WORKERS.format(n=3).replace('"true"', '"bash {dir}/agent.sh"'),
        {"agent.sh": VOTE_AND_BID},
    )
    run_to_finish(cfg, db, ctl)
    d = db.one("SELECT status, outcome, unanimous FROM decisions")
    assert d == {"status": "decided", "outcome": 2, "unanimous": 1}
    tasks = db.q("SELECT status, assigned_by, result FROM tasks ORDER BY id")
    assert [(t["status"], t["assigned_by"]) for t in tasks] == [("done", "auction")] * 2
    assert db.val("SELECT COUNT(DISTINCT owner) FROM tasks") == 2  # the busy winner loses the second one
    s = compute(db)["summary"]
    assert (s["auctions"], s["mean_bids_per_auction"], s["turn_failure_rate"]) == (2, 3, 0)


def test_a_round_does_not_wait_for_a_voter_who_can_no_longer_vote(make):
    from swarm import protocols

    cfg, db, _ = make(NEVER + WORKERS.format(n=3))
    d = protocols.open_decision(db, cfg, "w1", "Go?", ["yes", "no"])
    assert (
        protocols.vote(db, cfg, "w1", d, 1, "") == "open"
        and protocols.vote(db, cfg, "w2", d, 1, "") == "open"
    )
    db.x("UPDATE agents SET state='exhausted' WHERE name='w3'")  # w3 ran out of turns after the others voted
    protocols.tick(db, cfg)
    assert db.one("SELECT status, outcome FROM decisions") == {"status": "decided", "outcome": 1}


def test_a_round_quotes_a_few_reasons_cut_short(make):
    from swarm import protocols

    cfg, db, _ = make(NEVER + "[decide]\nrounds = 2\n" + WORKERS.format(n=6))
    d = protocols.open_decision(db, cfg, "w1", "Which?", ["a", "b"])
    for n in range(1, 7):
        protocols.vote(db, cfg, f"w{n}", d, 1 + (n == 6), f"reason {n} " + "x" * 2000)
    said = board.inbox(db, "w1")[-1]["body"]
    assert "split: 5 for 1, 1 for 2" in said and "w6 chose 2: reason 6" in said
    assert said.count(" chose ") == protocols.QUOTED and len(said) < 2000
