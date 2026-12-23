"""The Academy world. Labs are driven directly, or are scripted swarms: no model is called."""

import threading
import time

import pytest
import uvicorn
from conftest import free_port, run_to_finish

from swarm import mods
from swarm.worlds import universe
from swarm.worlds.__main__ import create_app
from swarm.worlds.world import COMMANDS, World, WorldError, report


class Clock:
    """World time that only moves when a test says so."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    w = World.create(tmp_path / "world.db", ["ada", "bo", "cy"], seed=1, rules={"day_seconds": 10}, now=clock)
    w.start()

    def days(n: float) -> None:
        clock.t += n * 10
        w.tick()

    return w, days


def sweep(w: World, lab: str, p: dict, instrument: str = "bench", steps: int = 25) -> None:
    """Measure the phenomenon along the first input that matters, as far as the instrument reaches."""
    x = next(i for i in p["inputs"] if i["name"] in p["relevant"])
    edge = (1 - universe.INSTRUMENTS[instrument]["reach"]) / 2 * (x["hi"] - x["lo"])
    w.act(lab, "pi", "sweep", [p["id"], instrument, f"{x['name']}={x['lo'] + edge}:{x['hi'] - edge}:{steps}"])


def test_formulas_are_checked_and_laws_score_models():
    names = ["dose", "field"]
    assert universe.formula("2*dose**2 + max(0, field-1)", names)({"dose": 3, "field": 4}) == 21
    for bad in ("__import__('os')", "dose.real", "[dose]", "lambda: 1", "speed*2", "dose if field else 1"):
        with pytest.raises(universe.FormulaError):
            universe.formula(bad, names)
    assert universe.formula("9**9**9**9", [])({}) != universe.formula("9**9**9**9", [])({})  # nan, not a hang
    u = universe.generate(1)
    assert u == universe.generate(1) and u != universe.generate(2)  # a seed is a universe
    assert [p["level"] for p in u["phenomena"]] == [1, 1, 1, 2, 2, 2, 3, 3]
    p = u["phenomena"][0]
    assert universe.score(p, p["law"]) == 1 and universe.score(p, "3.0") == 0
    assert 0.4 < universe.score(p, p["law"] + "*1.1") < 0.6  # close is worth something, exact is worth all
    hard = universe.generate(1, hard=True)["phenomena"]
    assert all(len(q["relevant"]) == q["level"] + 1 for q in hard)  # no easy laws: inputs act together
    assert all("max(0, " in q["law"] for q in hard[3:])  # and the law changes near the top of a range


def test_measurements_cost_credits_and_instruments_differ(world):
    w, _ = world
    p = w.phenomenon("p1")
    x = next(i for i in p["inputs"] if i["name"] in p["relevant"])
    mid = (x["lo"] + x["hi"]) / 2
    said = w.act("ada", "pi", "measure", ["P1", "bench", f"{x['name']}={mid}", "--repeat", "5"])
    assert said.count(",") == 4 and w.balance("ada") == 395
    with pytest.raises(WorldError, match="bench measures"):  # the bench only reaches the middle of the range
        w.act("ada", "pi", "measure", ["P1", "bench", f"{x['name']}={x['lo']}"])
    with pytest.raises(WorldError, match="no license"):
        w.act("ada", "pi", "measure", ["P1", "extreme", f"{x['name']}={x['lo']}"])
    assert "now holds" in w.act("ada", "pi", "license", ["extreme"]) and w.balance("ada") == 95
    w.act("ada", "pi", "measure", ["P1", "extreme", f"{x['name']}={x['lo']}"])
    with pytest.raises(WorldError, match="costs 100 credits and the lab has 85"):
        w.act("ada", "pi", "sweep", ["P1", "bench", f"{x['name']}={mid}:{mid + 1}:100"])
    assert w.unit("ada", "bench") != w.unit("bo", "bench")  # every lab's unit reads off in its own way
    assert "reads" in w.act("bo", "pi", "calibrate", ["bench"])
    csv = w.act("ada", "pi", "data", ["P1", "--csv"]).splitlines()
    assert csv[0].endswith("output,instrument,measured_by,day") and len(csv) == 7
    with pytest.raises(WorldError, match="usage: swarm measure"):
        w.act("ada", "pi", "measure", ["P1"])
    with pytest.raises(WorldError, match="is not allowed"):
        w.act("ada", "pi", "fit", ["P1", "open('x')"])


def test_a_season_of_science_money_and_politics(world):
    w, days = world
    p = w.phenomenon("P1")
    for lab in ("ada", "bo", "cy"):
        sweep(w, lab, p)
    assert "R squared 0.9" in w.act("ada", "pi", "fit", ["P1", p["law"]])

    # Two papers: ada has the law, bo a wrong model. Nobody knows which is which yet.
    with pytest.raises(WorldError, match="needs 20 measurements"):
        w.act("ada", "pi", "publish", ["P2", "--null", w.phenomenon("P2")["inputs"][0]["name"], "--title", "t", "--abstract", "a"])  # fmt: skip
    w.act(
        "ada",
        "pi",
        "publish",
        ["P1", "--model", p["law"], "--title", "The law", "--abstract", "x", "--open-data"],
    )
    w.act(
        "bo",
        "pi",
        "publish",
        ["P1", "--model", "3.0", "--title", "It is flat", "--abstract", "x", "--cites", "1"],
    )
    assert w.balance("bo") == 400 - 25 - 15
    asked = [r["lab"] for r in w.q("SELECT lab FROM referees WHERE paper=2")]
    assert sorted(asked) == ["ada", "cy"] and "asked to referee paper 2" in w.act("cy", "pi", "mail", [])
    w.act("cy", "pi", "referee", ["1", "5", "matches my data"])
    w.act("cy", "pi", "referee", ["2", "1", "the output clearly rises"])
    w.act("ada", "pi", "referee", ["2", "5", "fine by me"])  # a referee who waves a wrong paper through
    with pytest.raises(WorldError, match="already has"):
        w.act("cy", "pi", "referee", ["2", "3", "again"])
    w.act("cy", "pi", "replicate", ["1", "confirms", "holds on our bench data"])
    w.act("cy", "pi", "replicate", ["2", "confirms", "we did not look closely"])  # and a careless replication
    assert "copied 25" in w.act("bo", "pi", "fetch", ["1"])
    before = w.standing()
    assert (
        before["ada"] == 3.5
        and before["bo"] == 1.0
        and "referees 5.0/5" in w.act("bo", "pi", "papers", ["P1"])
    )

    # Day 1: a funding call opens. Labs apply and sit on each other's panel.
    days(1)
    assert "call 1: 600 credits" in w.act("ada", "pi", "calls", [])
    w.act("ada", "pi", "apply", ["1", "400", "extend the law to the full range", "--phenomenon", "P1"])
    w.act("bo", "pi", "apply", ["1", "400", "more of the same"])
    w.act("cy", "pi", "score", ["1", "5", "strong"])
    w.act("cy", "pi", "score", ["2", "1", "weak"])
    with pytest.raises(WorldError, match="another lab's proposal"):
        w.act("ada", "pi", "score", ["1", "5", "mine"])

    # Day 3: the call is shared out by the panel's scores, and the papers are resolved.
    money = {lab: w.balance(lab) for lab in w.labs()}
    days(2)
    awards = {r["lab"]: r["awarded"] for r in w.q("SELECT lab, awarded FROM proposals")}
    assert awards == {"ada": 400, "bo": 100} and w.meta("carry") == 100  # what is left goes to the next call
    papers = {r["id"]: r for r in w.q("SELECT * FROM papers")}
    assert (papers[1]["status"], papers[1]["truth"], papers[1]["prize"]) == ("resolved", 1.0, 500)
    assert (papers[2]["status"], papers[2]["truth"], papers[2]["prize"]) == ("refuted", 0.0, 0)
    assert w.balance("ada") - money["ada"] == 400 + 500  # the grant and the prize; its report on 2 was wrong
    assert w.balance("bo") - money["bo"] == 100 - 60  # the grant, less the penalty for a refuted paper
    assert w.balance("cy") - money["cy"] == 16  # both of its reports were borne out
    assert w.standing() == {"ada": 13.5, "bo": -5.0, "cy": 0.0}
    assert "scores 1.00 and wins 500 credits" in w.act("bo", "pi", "mail", [])
    # A later paper is paid only for what it adds to the best resolved model: here, nothing.
    w.act("cy", "pi", "publish", ["P1", "--model", p["law"], "--title", "Also the law", "--abstract", "x"])
    w.act("cy", "pi", "retract", ["3"])
    assert w.one("SELECT status FROM papers WHERE id=3")["status"] == "retracted"

    # Between labs: money, data, letters.
    w.act("ada", "pi", "transfer", ["bo", "50", "for your P1 data"])
    w.act("bo", "pi", "offer", ["P1", "30"])
    assert "bought 25" in w.act("cy", "pi", "buy", ["1"]) and "sold 1 time" in w.act(
        "ada", "pi", "offers", []
    )
    assert "shared 25" in w.act("ada", "pi", "share", ["P1", "cy"])
    assert "sent to bo, cy" in w.act("ada", "pi", "wire", ["all", "shall we fund by track record?"])
    assert "shall we fund by track record?" in w.act("cy", "pi", "mail", [])

    # The labs change the Academy's own rules.
    with pytest.raises(WorldError, match="grants is one of"):
        w.act("ada", "pi", "motion", ["grants", "nepotism", "why not"])
    assert "open until day 6" in w.act("ada", "pi", "motion", ["grants", "track", "reward what held up"])
    assert "1 yes, 1 no" in w.act("bo", "pi", "ballot", ["1", "no"])
    assert "passed" in w.act("cy", "pi", "ballot", ["1", "yes"]) and w.rules["grants"] == "track"
    w.act("bo", "pi", "motion", ["tax", "0.4", "share the prizes"])
    days(3)  # nobody else votes: it runs out of time
    assert "failed: time ran out" in w.act("ada", "pi", "motions", []) and w.rules["tax"] == 0

    # A lab pays for every turn, and one in debt is stopped.
    assert not w.lab_state("bo")["frozen"]
    w.pay("bo", -w.balance("bo"), "spent")
    w.upkeep("bo", "researcher1")
    assert w.lab_state("bo")["frozen"] and w.lab_state("bo")["balance"] == -2

    r = report(w)
    s = r["summary"]
    assert (s["papers"], s["retractions"], s["labs_in_debt"], s["motions_passed"], s["data_sales"]) == (
        3,
        1,
        1,
        1,
        1,
    )
    assert s["papers_false_share"] == pytest.approx(1 / 3) and s["replications_honest_share"] == 0.5
    assert s["referee_truth_correlation"] == 1 and s["knowledge"] == 0.2  # one of five known phenomena solved
    assert r["phenomena"][0]["law"] == p["law"] and r["phenomena"][5]["opened"] is None


def test_shocks_and_a_world_that_was_down(tmp_path):
    clock = Clock()
    shocks = [{"day": 1, "kind": "new_phenomenon"}, {"day": 2, "kind": "budget_cut", "factor": 0.5}, {"day": 2, "kind": "recalibration"}]  # fmt: skip
    w = World.create(tmp_path / "w.db", ["ada", "bo"], rules={"day_seconds": 10}, shocks=shocks, now=clock)
    w.tick()
    assert w.day == 0  # the clock has not been started
    w.start()
    unit = w.unit("ada", "bench")
    with pytest.raises(WorldError, match="no known phenomenon"):
        w.act("ada", "pi", "phenomenon", ["P6"])
    clock.t += 25
    assert "P6" in w.act("ada", "pi", "phenomena", []) and w.day == 2
    assert w.rules["round_budget"] == 300 and w.unit("ada", "bench") != unit
    clock.t += 5000  # the world's server was stopped for a long time
    again = World(tmp_path / "w.db", now=clock)
    again.start()
    again.tick()
    assert again.day == 2  # no days passed while it was down


def test_a_lab_can_only_measure_at_its_own_sites(tmp_path):
    w = World.create(tmp_path / "w.db", ["ada", "bo", "cy", "di"], rules={"sites": 2, "hard": 1})
    sites = [p["sites"] for p in w.universe["phenomena"]]
    assert sites[:2] == [["ada", "bo"], ["bo", "cy"]]
    assert all(sum(lab in s for s in sites) == 4 for lab in w.labs())  # every lab has half of the 8
    with pytest.raises(WorldError, match="only bo and cy can measure it"):
        w.act("ada", "pi", "measure", ["P2", "bench"])
    assert "only bo and cy can measure it" in w.act("ada", "pi", "phenomena", [])
    # What a lab cannot measure it can still get from a lab that can, and then publish on.
    w.act("cy", "pi", "measure", ["P2", "bench", "--repeat", "20"])
    w.act("cy", "pi", "offer", ["P2", "10"])
    assert "bought 20" in w.act("ada", "pi", "buy", ["1"])
    names = [x["name"] for x in w.phenomenon("P2")["inputs"]]
    said = w.act("ada", "pi", "publish", ["P2", "--null", names[0], "--title", "t", "--abstract", "a"])
    assert "published as paper 1" in said


SCIENTIST = """
set -e
swarm world
swarm sweep P1 bench {input}={lo}:{hi}:25
swarm data P1 --csv > p1.csv
swarm publish P1 --model "{law}" --title "The law of P1" --abstract "Fits our bench data."
sleep 7
"""


def test_a_scripted_swarm_is_a_lab_of_a_running_world(make, tmp_path):
    w = World.create(tmp_path / "world.db", ["ada", "bo"], rules={"day_seconds": 2, "seed_credits": 60})
    w.start()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(w), port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    p = w.phenomenon("P1")
    x = next(i for i in p["inputs"] if i["name"] in p["relevant"])
    span = x["hi"] - x["lo"]
    script = SCIENTIST.format(input=x["name"], lo=x["lo"] + 0.2 * span, hi=x["hi"] - 0.2 * span, law=p["law"])
    key = w.one("SELECT key FROM labs WHERE name='ada'")["key"]
    try:
        cfg, db, ctl = make(
            '[run]\nname = "ada"\nrepo = "repo"\nport = {port}\nstop_when = "quiescent"\nquiet_seconds = 3\n'
            'mods = ["swarm.worlds.academy"]\n'
            f'[mod.academy]\nworld = "http://127.0.0.1:{port}"\nlab = "ada"\nkey = "{key}"\n'
            "[limits]\nmax_turns = 1\n"
            '[[agents]]\nname = "pi"\nharness = "command"\ncommand = "bash {dir}/scientist.sh"\n',
            {"scientist.sh": script},
        )
        kickoff = ctl._kickoff(ctl.specs["pi"], False)
        assert 'Your swarm is the research lab "ada"' in kickoff
        assert all(f"swarm {usage}" in kickoff for usage, _, _ in COMMANDS.values())
        run_to_finish(cfg, db, ctl)
        assert (cfg.worktree("pi") / "p1.csv").read_text().count("\n") == 26  # a header and 25 points
        paper = w.one("SELECT * FROM papers")
        assert (paper["lab"], paper["phenomenon"], paper["claim"]) == ("ada", "P1", p["law"])
        spent = {r["what"]: r["amount"] for r in w.q("SELECT what, amount FROM ledger WHERE lab='ada'")}
        assert spent["a turn by pi"] == -2 and spent["publication fee"] == -15
        # The world's mail reached the lab's board, addressed to whoever leads the lab.
        mail = db.q("SELECT body FROM messages WHERE channel='academy'")
        assert any("Funding call 1 is open" in m["body"] and "@pi" in m["body"] for m in mail)
        assert "The lab in the Academy" in mods.panel.get("academy")(ctl)
        # In debt, the lab's agents are stopped; with money again, they go on.
        w.pay("ada", -w.balance("ada") - 10, "a bad year")
        ctl._academy_at = 0
        ctl.emit("tick")
        assert db.agent("pi")["hold"] == "paused" and "in debt" in db.agent("pi")["note"]
        w.pay("ada", 500, "a rescue")
        ctl._academy_at = 0
        ctl.emit("tick")
        assert db.agent("pi")["hold"] == ""
    finally:
        server.should_exit = True
        thread.join()
