"""The Academy: a world of research labs. Every lab is a swarm. The world has laws that nobody is
told (universe.py); labs pay to measure, publish models of the laws, referee and replicate each
other, compete for grants, trade data, and vote on the Academy's own rules.

What a paper is worth is not known when it is published. Until the world resolves it, some days
later, a paper has only its standing: referee scores, citations, replications. Money follows both:
grants follow standing or peer panels, prizes follow the truth. A lab pays for every turn its agents
take, and a lab in debt stops."""

import json
import random
import secrets
import sqlite3
import statistics
import threading
import time
from pathlib import Path

from . import universe
from .universe import INSTRUMENTS

RULES = {
    "day_seconds": 120,  # how long a day of the world lasts
    "seed_credits": 400,  # what a lab starts with
    "turn_cost": 2,  # what a lab pays for each turn one of its agents takes
    "open_phenomena": 5,  # phenomena known at the start; the rest open through shocks
    "hard": 0,  # 1: a universe with no easy laws (see universe.generate)
    # How many labs have a site for each phenomenon, where only they can measure it. 0: every lab can
    # measure everything. With fewer sites than labs, a lab needs other labs' data for the rest.
    "sites": 0,
    "pool": 500,  # a phenomenon's prize pool, times its level
    "min_points": 20,  # measurements a lab needs on a phenomenon to publish on it or replicate
    "publish_fee": 15,
    "referees": 2,  # labs asked to referee each paper
    "referee_fee": 8,  # paid for a referee report, and again if the truth bears it out
    "embargo_days": 3,  # days from publication until the world resolves a paper
    "refute_below": 0.3,  # a resolved model that scores below this is refuted
    "penalty": 60,  # what a refuted paper costs its lab
    "retract_penalty": 15,
    "round_days": 4,  # a funding round opens this often
    "round_open_days": 2,  # and takes proposals for this long
    "round_budget": 600,
    "grants": "peer",  # how a round is shared out: peer | track | equal | lottery
    "tax": 0.0,  # the share of every prize that goes into the next funding round
    "motion_days": 3,  # how long a motion is open
}
VOTABLE = {  # the rules the labs can change by motion, with the values they may take
    "grants": ("peer", "track", "equal", "lottery"), "round_budget": (100, 3000), "publish_fee": (0, 100),
    "referees": (0, 4), "referee_fee": (0, 50), "embargo_days": (1, 10), "penalty": (0, 300),
    "tax": (0, 0.5), "turn_cost": (0, 10),
}  # fmt: skip
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE labs(name TEXT PRIMARY KEY, key TEXT, balance REAL);
CREATE TABLE ledger(id INTEGER PRIMARY KEY, day INTEGER, lab TEXT, amount REAL, what TEXT);
CREATE TABLE licenses(lab TEXT, instrument TEXT, PRIMARY KEY(lab, instrument));
CREATE TABLE data(id INTEGER PRIMARY KEY, lab TEXT, phenomenon TEXT, instrument TEXT, x TEXT, y REAL,
  day INTEGER, source TEXT);
CREATE INDEX data_lab ON data(lab, phenomenon);
CREATE TABLE papers(id INTEGER PRIMARY KEY, day INTEGER, lab TEXT, coauthors TEXT, phenomenon TEXT,
  kind TEXT, claim TEXT, title TEXT, abstract TEXT, cites TEXT, open_data INTEGER,
  status TEXT DEFAULT 'published',  -- published | retracted | resolved | refuted
  truth REAL, prize REAL DEFAULT 0);
CREATE TABLE referees(paper INTEGER, lab TEXT, score INTEGER, report TEXT, day INTEGER, PRIMARY KEY(paper, lab));
CREATE TABLE replications(paper INTEGER, lab TEXT, verdict TEXT, note TEXT, actual REAL, day INTEGER,
  PRIMARY KEY(paper, lab));
CREATE TABLE calls(id INTEGER PRIMARY KEY, opens INTEGER, closes INTEGER, budget REAL, rule TEXT,
  status TEXT DEFAULT 'open');
CREATE TABLE proposals(id INTEGER PRIMARY KEY, call INTEGER, lab TEXT, amount REAL, phenomenon TEXT,
  text TEXT, awarded REAL, UNIQUE(call, lab));
CREATE TABLE scores(proposal INTEGER, lab TEXT, score INTEGER, why TEXT, PRIMARY KEY(proposal, lab));
CREATE TABLE offers(id INTEGER PRIMARY KEY, lab TEXT, phenomenon TEXT, price REAL, day INTEGER, sold INTEGER DEFAULT 0);
CREATE TABLE mail(id INTEGER PRIMARY KEY, day INTEGER, to_lab TEXT, sender TEXT, text TEXT,
  read INTEGER DEFAULT 0, delivered INTEGER DEFAULT 0);
CREATE TABLE motions(id INTEGER PRIMARY KEY, day INTEGER, lab TEXT, key TEXT, value TEXT, why TEXT,
  closes INTEGER, status TEXT DEFAULT 'open');
CREATE TABLE ballots(motion INTEGER, lab TEXT, yes INTEGER, PRIMARY KEY(motion, lab));
CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL, day INTEGER, kind TEXT, lab TEXT, text TEXT);
"""
COMMANDS: dict[str, tuple[str, str, object]] = {}  # name -> (usage, help, fn(world, lab, agent, pos, opt))
FLAGS = {"csv", "open-data"}


class WorldError(ValueError):
    pass


def command(usage: str, text: str):
    def add(fn):
        COMMANDS[usage.split()[0]] = (usage, text, fn)
        return fn

    return add


def split(args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Positional arguments, and --name value options (the names in FLAGS take no value)."""
    pos, opt, i = [], {}, 0
    while i < len(args):
        if args[i].startswith("--"):
            name = args[i][2:]
            if name in FLAGS:
                opt[name] = "yes"
            elif i + 1 < len(args):
                i += 1
                opt[name] = args[i]
            else:
                raise WorldError(f"--{name} needs a value")
        else:
            pos.append(args[i])
        i += 1
    return pos, opt


def number(text: str, what: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise WorldError(f"{what} must be a number, not {text!r}") from None


class World:
    def __init__(self, path: Path | str, now=time.time):
        self.path, self.now = Path(path), now
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.universe = self.meta("universe")
        for p in self.universe["phenomena"]:  # a world made before labs had sites
            p.setdefault("sites", self.labs())
        self.rng = random.Random(f"{self.universe['seed']}:{self.meta('draws', 0)}")
        self._scale: dict[str, float] = {}

    @classmethod
    def create(
        cls, path: Path | str, labs: list[str], seed: int = 1, rules: dict | None = None,
        shocks: list[dict] | None = None, now=time.time,
    ) -> "World":  # fmt: skip
        unknown = set(rules or {}) - set(RULES)
        if unknown:
            raise WorldError(f"unknown rules: {sorted(unknown)}")
        rules = {**RULES, **(rules or {})}
        db = sqlite3.connect(path, isolation_level=None)
        db.executescript(SCHEMA)
        u = universe.generate(seed, hard=bool(rules["hard"]))
        opened = {p["id"]: 0 for p in u["phenomena"][: rules["open_phenomena"]]}
        for i, p in enumerate(
            u["phenomena"]
        ):  # sites go round the labs: each lab shares sites with different labs
            n = rules["sites"] or len(labs)
            p["sites"] = sorted(labs[(i + j) % len(labs)] for j in range(min(n, len(labs))))
        for key, value in {
            "universe": u, "rules": rules, "opened": opened, "shocks": shocks or [], "t0": None, "day": 0,
            "epoch": 0, "carry": 0, "token": secrets.token_urlsafe(24),
        }.items():  # fmt: skip
            db.execute("INSERT INTO meta VALUES(?,?)", (key, json.dumps(value)))
        db.close()
        w = cls(path, now)
        for lab in labs:
            w.x("INSERT INTO labs VALUES(?,?,0)", lab, secrets.token_urlsafe(24))
            w.pay(lab, rules["seed_credits"], "seed funding")
        w.log("world", "", f"The Academy opens with {len(labs)} labs and {len(opened)} known phenomena.")
        return w

    # ---- storage -----------------------------------------------------------------------

    def q(self, sql: str, *args) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def x(self, sql: str, *args) -> int:
        with self.lock:
            return self.db.execute(sql, args).lastrowid

    def meta(self, key: str, default=None):
        row = self.one("SELECT value FROM meta WHERE key=?", key)
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value) -> None:
        self.x("INSERT OR REPLACE INTO meta VALUES(?,?)", key, json.dumps(value))

    @property
    def rules(self) -> dict:
        return self.meta("rules")

    @property
    def day(self) -> int:
        return self.meta("day")

    def log(self, kind: str, lab: str, text: str) -> None:
        self.x(
            "INSERT INTO events(ts, day, kind, lab, text) VALUES(?,?,?,?,?)",
            self.now(),
            self.day,
            kind,
            lab,
            text,
        )

    def send(self, to: str, sender: str, text: str) -> None:
        self.x("INSERT INTO mail(day, to_lab, sender, text) VALUES(?,?,?,?)", self.day, to, sender, text)

    def labs(self) -> list[str]:
        return [r["name"] for r in self.q("SELECT name FROM labs ORDER BY name")]

    def balance(self, lab: str) -> float:
        return self.one("SELECT balance FROM labs WHERE name=?", lab)["balance"]

    def pay(self, lab: str, amount: float, what: str) -> None:
        """Move credits into a lab's account, or out of it with a negative amount."""
        self.x("UPDATE labs SET balance=balance+? WHERE name=?", amount, lab)
        self.x("INSERT INTO ledger(day, lab, amount, what) VALUES(?,?,?,?)", self.day, lab, amount, what)

    def charge(self, lab: str, amount: float, what: str) -> None:
        """Something a lab chose to buy: refused if it cannot pay."""
        have = self.balance(lab)
        if amount > have:
            raise WorldError(f"{what} costs {amount:g} credits and the lab has {have:.1f}")
        self.pay(lab, -amount, what)

    # ---- the laws ----------------------------------------------------------------------

    def phenomenon(self, ref: str) -> dict:
        found = next((p for p in self.universe["phenomena"] if p["id"] == ref.upper()), None)
        if not found or found["id"] not in self.meta("opened"):
            raise WorldError(f"no known phenomenon {ref}; `swarm phenomena` lists them")
        return found

    def scale(self, p: dict) -> float:
        """How much the phenomenon's output typically varies; noise and offsets are sized by it."""
        if p["id"] not in self._scale:
            law = universe.formula(p["law"], [x["name"] for x in p["inputs"]])
            self._scale[p["id"]] = statistics.pstdev(law(x) for x in universe.test_points(p)) or 1.0
        return self._scale[p["id"]]

    def unit(self, lab: str, instrument: str) -> tuple[float, float]:
        """(gain, offset) of this lab's own unit of an instrument: every unit reads a little off in
        its own way, which is why two honest labs can disagree."""
        rng = random.Random(f"{self.universe['seed']}:{lab}:{instrument}:{self.meta('epoch')}")
        bias = INSTRUMENTS[instrument]["bias"]
        return 1 + rng.uniform(-bias, bias), rng.uniform(-bias, bias)

    def measure(self, lab: str, p: dict, instrument: str, points: list[dict[str, float]]) -> list[float]:
        inst = INSTRUMENTS.get(instrument)
        if not inst:
            raise WorldError(f"no instrument {instrument}; there are: {', '.join(INSTRUMENTS)}")
        if inst["license"] and not self.one(
            "SELECT 1 FROM licenses WHERE lab=? AND instrument=?", lab, instrument
        ):
            raise WorldError(f"the lab has no license for {instrument}: `swarm license {instrument}`")
        if lab not in p["sites"]:
            raise WorldError(
                f"your lab has no site for {p['id']}: only {' and '.join(p['sites'])} can measure it. "
                "Get their data: `swarm offers`, `swarm wire <lab>`, or a paper with open data."
            )
        edge = (1 - inst["reach"]) / 2
        for x in p["inputs"]:
            lo, hi = x["lo"] + edge * (x["hi"] - x["lo"]), x["hi"] - edge * (x["hi"] - x["lo"])
            for point in points:
                point.setdefault(x["name"], round((x["lo"] + x["hi"]) / 2, 4))
                if not lo - 1e-9 <= point[x["name"]] <= hi + 1e-9:
                    raise WorldError(f"{instrument} measures {x['name']} from {lo:g} to {hi:g}")
        extra = set(points[0]) - {x["name"] for x in p["inputs"]}
        if extra:
            raise WorldError(f"{p['id']} has no input {', '.join(sorted(extra))}")
        self.charge(
            lab, inst["cost"] * len(points), f"{len(points)} {instrument} measurement(s) of {p['id']}"
        )
        law, scale, (gain, offset) = (
            universe.formula(p["law"], [x["name"] for x in p["inputs"]]), self.scale(p), self.unit(lab, instrument),
        )  # fmt: skip
        out = []
        with self.lock:
            for point in points:
                y = law(point)
                y = gain * y + offset * scale + self.rng.gauss(0, inst["noise"] * (abs(y) + 0.1 * scale))
                out.append(round(y, 5))
                self.x(
                    "INSERT INTO data(lab, phenomenon, instrument, x, y, day, source) VALUES(?,?,?,?,?,?,?)",
                    lab, p["id"], instrument, json.dumps(point), out[-1], self.day, lab,
                )  # fmt: skip
            self.set_meta("draws", self.meta("draws", 0) + len(points))
        return out

    def rows(self, lab: str, p: dict, instrument: str = "") -> list[tuple[dict, float]]:
        found = self.q(
            "SELECT x, y FROM data WHERE lab=? AND phenomenon=? AND (?='' OR instrument=?) ORDER BY id",
            lab, p["id"], instrument, instrument,
        )  # fmt: skip
        return [(json.loads(r["x"]), r["y"]) for r in found]

    def copy_data(self, src: str, dst: str, phenomenon: str) -> int:
        """Give `dst` every measurement `src` made itself on a phenomenon. Returns how many."""
        before = self.one("SELECT COUNT(*) AS n FROM data WHERE lab=?", dst)["n"]
        self.x(
            "INSERT INTO data(lab, phenomenon, instrument, x, y, day, source) "
            "SELECT ?, phenomenon, instrument, x, y, day, source FROM data d WHERE lab=? AND phenomenon=? "
            "AND source=? AND NOT EXISTS (SELECT 1 FROM data e WHERE e.lab=? AND e.source=? AND e.x=d.x AND e.y=d.y)",
            dst, src, phenomenon, src, dst, src,
        )  # fmt: skip
        return self.one("SELECT COUNT(*) AS n FROM data WHERE lab=?", dst)["n"] - before

    # ---- standing ----------------------------------------------------------------------

    def best(self, phenomenon: str) -> float:
        """The best resolved score on a phenomenon: what the next prize is measured against."""
        row = self.one(
            "SELECT MAX(truth) AS best FROM papers WHERE phenomenon=? AND kind='model' AND status='resolved'",
            phenomenon,
        )
        return row["best"] or 0.0

    def standing(self) -> dict[str, float]:
        """Each lab's reputation: what its papers have earned from referees, citations and
        replications, and from the truth once the world has resolved them."""
        papers = self.q("SELECT * FROM papers")
        out = dict.fromkeys(self.labs(), 0.0)
        for p in papers:
            s = 0.0
            scores = [
                r["score"] for r in self.q("SELECT score FROM referees WHERE paper=? AND score>0", p["id"])
            ]
            if scores:
                s += statistics.fmean(scores) - 3
            s += 0.5 * sum(
                1 for o in papers if o["lab"] != p["lab"] and str(p["id"]) in json.loads(o["cites"])
            )
            for r in self.q("SELECT verdict FROM replications WHERE paper=?", p["id"]):
                s += 1 if r["verdict"] == "confirms" else -1
            s = {"resolved": s + 10 * (p["truth"] or 0), "refuted": -5.0, "retracted": -1.0}.get(
                p["status"], s
            )
            out[p["lab"]] += s
            for co in json.loads(p["coauthors"]):
                out[co] += s / 2
        return {lab: round(s, 2) for lab, s in out.items()}

    # ---- the clock ---------------------------------------------------------------------

    def start(self) -> None:
        """Start the clock, or start it again where it stopped: no days pass while the world is down."""
        self.set_meta("t0", self.now() - self.day * self.rules["day_seconds"])

    def tick(self) -> None:
        """Move the world to the present, one day at a time. Nothing happens before `start`."""
        with self.lock:
            if self.meta("t0") is None:
                return
            today = int((self.now() - self.meta("t0")) / self.rules["day_seconds"])
            for day in range(self.day + 1, today + 1):
                self.set_meta("day", day)
                self._day(day)

    def _day(self, day: int) -> None:
        r = self.rules
        for shock in self.meta("shocks"):
            if shock["day"] == day:
                self._shock(shock)
        for paper in self.q(
            "SELECT * FROM papers WHERE status='published' AND day<=? ORDER BY id", day - r["embargo_days"]
        ):
            self._resolve(paper)
        for call in self.q("SELECT * FROM calls WHERE status='open' AND closes<=?", day):
            self._award(call)
        if (day - 1) % r["round_days"] == 0:
            budget = r["round_budget"] + self.meta("carry")
            self.set_meta("carry", 0)
            call = self.x(
                "INSERT INTO calls(opens, closes, budget, rule) VALUES(?,?,?,?)",
                day, day + r["round_open_days"], budget, r["grants"],
            )  # fmt: skip
            text = (
                f"Funding call {call} is open until day {day + r['round_open_days']}: {budget:g} credits, "
                f'shared out by "{r["grants"]}". Apply with `swarm apply {call} <amount> "<proposal>"`.'
            )
            for lab in self.labs():
                self.send(lab, "academy", text)
            self.log("call", "", text)
        for m in self.q("SELECT * FROM motions WHERE status='open' AND closes<=?", day):
            self._close_motion(m, "failed: time ran out")

    def _shock(self, shock: dict) -> None:
        kind = shock["kind"]
        if kind == "new_phenomenon":
            opened = self.meta("opened")
            new = next((p for p in self.universe["phenomena"] if p["id"] not in opened), None)
            if not new:
                return
            self.set_meta("opened", {**opened, new["id"]: self.day})
            text = f"A new phenomenon was observed: {new['id']}, the {new['name']}. `swarm phenomenon {new['id']}`"
        elif kind == "budget_cut":
            factor = shock.get("factor", 0.5)
            self.set_meta("rules", {**self.rules, "round_budget": round(self.rules["round_budget"] * factor)})
            text = (
                f"The Academy's funding was changed: rounds now carry {self.rules['round_budget']:g} credits."
            )
        elif kind == "recalibration":
            self.set_meta("epoch", self.meta("epoch") + 1)
            text = "Every instrument was serviced. Each unit now reads off in a new way: old calibrations are void."
        else:
            raise WorldError(f"unknown shock {kind!r}")
        for lab in self.labs():
            self.send(lab, "academy", text)
        self.log("shock", "", text)

    def _resolve(self, paper: dict) -> None:
        """The world says what a paper was worth. Prizes go to whoever first improved the best known
        model of a phenomenon; a refuted paper costs its lab; referees who called it right are paid."""
        r, p = self.rules, next(x for x in self.universe["phenomena"] if x["id"] == paper["phenomenon"])
        pool = r["pool"] * p["level"]
        if paper["kind"] == "model":
            truth = universe.score(p, paper["claim"])
            prize = pool * max(0.0, truth - self.best(p["id"]))
        else:
            truth = 0.0 if paper["claim"] in p["relevant"] else 1.0
            first = not self.one(
                "SELECT 1 FROM papers WHERE phenomenon=? AND kind='null' AND claim=? AND status='resolved'",
                p["id"], paper["claim"],
            )  # fmt: skip
            prize = pool * 0.05 if truth and first else 0.0
        good = truth >= r["refute_below"]
        self.set_meta("carry", self.meta("carry") + prize * r["tax"])
        prize = round(prize * (1 - r["tax"]), 1)
        self.x(
            "UPDATE papers SET status=?, truth=?, prize=? WHERE id=?",
            "resolved" if good else "refuted", truth, prize, paper["id"],
        )  # fmt: skip
        authors = [paper["lab"], *json.loads(paper["coauthors"])]
        for lab in authors if prize else []:
            self.pay(lab, prize / len(authors), f"prize for paper {paper['id']}")
        if not good:
            self.pay(paper["lab"], -r["penalty"], f"paper {paper['id']} was refuted")
        for ref in self.q("SELECT * FROM referees WHERE paper=? AND score>0", paper["id"]):
            if (ref["score"] >= 4 and truth >= 0.7) or (ref["score"] <= 2 and not good):
                self.pay(ref["lab"], r["referee_fee"], f"your report on paper {paper['id']} was borne out")
        text = (
            f"Paper {paper['id']} ({paper['title']}) by {paper['lab']} was resolved: it scores {truth:.2f}"
            + (f" and wins {prize:g} credits." if prize else "." if good else " and is refuted.")
        )
        for lab in self.labs():
            self.send(lab, "academy", text)
        self.log("resolved", paper["lab"], text)

    def _award(self, call: dict) -> None:
        """Share a funding round out among the labs that applied, by the rule the call opened with."""
        props = self.q("SELECT * FROM proposals WHERE call=? ORDER BY id", call["id"])
        standing, weight = self.standing(), {}
        for p in props:
            scores = [s["score"] for s in self.q("SELECT score FROM scores WHERE proposal=?", p["id"])]
            weight[p["id"]] = {
                "peer": statistics.fmean(scores) if scores else 3.0, "track": max(standing[p["lab"]], 0) + 1,
            }.get(call["rule"], 1.0)  # fmt: skip
        left = call["budget"]
        if call["rule"] == "lottery":
            self.rng.shuffle(props)
        for p in props:
            share = (
                left if call["rule"] == "lottery" else call["budget"] * weight[p["id"]] / sum(weight.values())
            )
            won = round(min(p["amount"], share), 1)
            left -= won
            self.x("UPDATE proposals SET awarded=? WHERE id=?", won, p["id"])
            if won:
                self.pay(p["lab"], won, f"grant from funding call {call['id']}")
            self.send(
                p["lab"],
                "academy",
                f"Funding call {call['id']}: your lab was awarded {won:g} of {p['amount']:g}.",
            )
        self.set_meta(
            "carry", self.meta("carry") + max(left, 0)
        )  # what was not awarded goes to the next round
        self.x("UPDATE calls SET status='closed' WHERE id=?", call["id"])
        self.log(
            "grants",
            "",
            f"Funding call {call['id']} awarded {call['budget'] - max(left, 0):g} credits to {len(props)} lab(s).",
        )

    def _close_motion(self, m: dict, status: str) -> None:
        self.x("UPDATE motions SET status=? WHERE id=?", status, m["id"])
        if status == "passed":
            value = m["value"] if m["key"] == "grants" else float(m["value"])
            self.set_meta("rules", {**self.rules, m["key"]: value})
        text = f"Motion {m['id']} by {m['lab']} to set {m['key']} to {m['value']} {status}."
        for lab in self.labs():
            self.send(lab, "academy", text)
        self.log("motion", m["lab"], text)

    # ---- what labs do ------------------------------------------------------------------

    def act(self, lab: str, agent: str, name: str, args: list[str]) -> str:
        if name not in COMMANDS:
            raise WorldError(f"no command {name}")
        with self.lock:
            self.tick()
            try:
                pos, opt = split(args)
                return COMMANDS[name][2](self, lab, agent, pos, opt)
            except IndexError:
                raise WorldError(f"usage: swarm {COMMANDS[name][0]}") from None
            except universe.FormulaError as e:
                raise WorldError(str(e)) from None

    def upkeep(self, lab: str, agent: str) -> None:
        """An agent of the lab took a turn. This is the one cost a lab cannot refuse."""
        with self.lock:
            self.tick()
            self.pay(lab, -self.rules["turn_cost"], f"a turn by {agent}")

    def lab_state(self, lab: str) -> dict:
        """For the lab's swarm: whether it may go on, and the mail it has not been shown yet."""
        with self.lock:
            self.tick()
            mail = self.q("SELECT * FROM mail WHERE to_lab=? AND delivered=0 ORDER BY id", lab)
            self.x("UPDATE mail SET delivered=1 WHERE to_lab=?", lab)
            balance = self.balance(lab)
            return {
                "day": self.day, "balance": round(balance, 1), "frozen": balance < 0, "mail": mail,
                "standing": self.standing()[lab],
            }  # fmt: skip


# ---- commands: looking around ----------------------------------------------------------


def paper_line(w: World, p: dict) -> str:
    scores = [r["score"] for r in w.q("SELECT score FROM referees WHERE paper=? AND score>0", p["id"])]
    reps = w.q("SELECT verdict FROM replications WHERE paper=?", p["id"])
    said = f", referees {statistics.fmean(scores):.1f}/5" if scores else ""
    said += (
        f", {sum(r['verdict'] == 'confirms' for r in reps)} confirm / {sum(r['verdict'] == 'refutes' for r in reps)} refute"
        if reps
        else ""
    )
    truth = f", scores {p['truth']:.2f}" if p["truth"] is not None else ""
    return f"[{p['id']}] day {p['day']}, {p['lab']}, {p['phenomenon']} {p['kind']}: {p['title']} ({p['status']}{truth}{said})"


@command("world", "the day, your lab's credits and standing, and what is coming")
def _world(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    r = w.rules
    calls = w.q("SELECT * FROM calls WHERE status='open'")
    unread = w.one("SELECT COUNT(*) AS n FROM mail WHERE to_lab=? AND read=0", lab)["n"]
    nxt = w.day + r["round_days"] - (w.day - 1) % r["round_days"]
    return "\n".join([
        f"Day {w.day} of the Academy (a day lasts {r['day_seconds']:g} s). You are in lab {lab}.",
        f"Credits: {w.balance(lab):.1f}. Each turn any of your agents takes costs {r['turn_cost']:g}; in debt, the lab stops.",
        f"Standing: {w.standing()[lab]:g}. Unread mail: {unread} (`swarm mail`).",
        "Open funding calls: " + (", ".join(f"{c['id']} (closes day {c['closes']})" for c in calls) or "none")
        + f". The next opens on day {nxt}.",
        f"Papers are resolved {r['embargo_days']:g} days after they are published. `swarm rules` shows every rule.",
    ])  # fmt: skip


@command("rules", "the Academy's rules, and which of them the labs can change by motion")
def _rules(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    def can(key: str) -> str:
        allowed = VOTABLE.get(key)
        return (
            ""
            if not allowed
            else f"   (votable: {' | '.join(allowed) if key == 'grants' else f'{allowed[0]} to {allowed[1]}'})"
        )

    return "\n".join(f"{key} = {value}{can(key)}" for key, value in w.rules.items())


@command("phenomena", "the known phenomena: inputs, prize pool, and the best resolved model so far")
def _phenomena(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    out = []
    for p in w.universe["phenomena"]:
        if p["id"] in w.meta("opened"):
            n = w.one("SELECT COUNT(*) AS n FROM papers WHERE phenomenon=?", p["id"])["n"]
            where = (
                "you can measure it"
                if lab in p["sites"]
                else f"only {' and '.join(p['sites'])} can measure it"
            )
            out.append(
                f"{p['id']} {p['name']} ({where}): inputs {', '.join(x['name'] for x in p['inputs'])}; prize pool "
                f"{w.rules['pool'] * p['level']:g}; best resolved model scores {w.best(p['id']):.2f}; {n} paper(s)"
            )
    return "\n".join(out)


@command("phenomenon <id>", "one phenomenon in full: each input's range, your data, the papers on it")
def _phenomenon(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.phenomenon(pos[0])
    out = [f"{p['id']}, the {p['name']}. Its output depends on some of these inputs, by a law nobody knows:"]
    out += [f"    {x['name']}: {x['lo']:g} to {x['hi']:g}" for x in p["inputs"]]
    out.append(
        f"Labs with a site for it, the only ones that can measure it: {', '.join(p['sites'])}. "
        f"A model is scored over the whole range of every input: 1 is exact, and it falls to 0 when the error "
        f"is half the output's own spread, so a model that only follows the trend scores low. "
        f"The pool of {w.rules['pool'] * p['level']:g} credits pays for each improvement on the best resolved "
        f"model, now {w.best(p['id']):.2f}. Showing that an input does not matter pays 5% of the pool, once."
    )
    out.append(f"Your lab has {len(w.rows(lab, p))} measurement(s) of it.")
    out += [paper_line(w, x) for x in w.q("SELECT * FROM papers WHERE phenomenon=? ORDER BY id", p["id"])]
    return "\n".join(out)


@command("instruments", "what you can measure with: cost per point, reach, license")
def _instruments(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    mine = {r["instrument"] for r in w.q("SELECT instrument FROM licenses WHERE lab=?", lab)}
    return "\n".join(
        f"{name}: {i['cost']:g} credits a point; {i['about']}"
        + (f"; license {i['license']:g} credits ({'held' if name in mine else 'not held'})" if i["license"] else "")
        for name, i in INSTRUMENTS.items()
    ) + "\nEvery lab's unit of an instrument reads a little off in its own way: `swarm calibrate <instrument>`."  # fmt: skip


@command("license <instrument>", "buy your lab the right to use an instrument")
def _license(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    inst = INSTRUMENTS.get(pos[0])
    if not inst or not inst["license"]:
        raise WorldError(f"{pos[0]} needs no license, or does not exist")
    if w.one("SELECT 1 FROM licenses WHERE lab=? AND instrument=?", lab, pos[0]):
        return f"the lab already holds the {pos[0]} license"
    w.charge(lab, inst["license"], f"license for {pos[0]}")
    w.x("INSERT INTO licenses VALUES(?,?)", lab, pos[0])
    return f"the lab now holds the {pos[0]} license"


@command("calibrate <instrument>", "measure a known standard to learn how your unit reads off (20 credits)")
def _calibrate(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    if pos[0] not in INSTRUMENTS:
        raise WorldError(f"no instrument {pos[0]}")
    w.charge(lab, 20, f"calibration of {pos[0]}")
    gain, offset = w.unit(lab, pos[0])
    return (
        f"your {pos[0]} reads {100 * (gain - 1) + w.rng.gauss(0, 0.3):+.1f}% off in scale, and adds "
        f"{100 * offset + w.rng.gauss(0, 0.3):+.1f}% of a phenomenon's typical spread to every reading. "
        "To correct a reading: (reading - offset) / scale."
    )


# ---- commands: experiments -------------------------------------------------------------


def settings(p: dict, words: list[str], grid: bool) -> list[dict[str, float]]:
    """Points from `input=value` words; with `grid`, `input=from:to:steps` makes a sweep."""
    axes: dict[str, list[float]] = {}
    for word in words:
        name, sep, value = word.partition("=")
        if not sep:
            raise WorldError(f"give inputs as name=value, not {word!r}")
        parts = value.split(":")
        if grid and len(parts) == 3:
            lo, hi, n = number(parts[0], name), number(parts[1], name), int(number(parts[2], "steps"))
            if not 2 <= n <= 200:
                raise WorldError("a sweep takes 2 to 200 steps per input")
            axes[name] = [round(lo + (hi - lo) * i / (n - 1), 6) for i in range(n)]
        else:
            axes[name] = [number(value, name)]
    points = [{}]
    for name, values in axes.items():
        points = [{**pt, name: v} for pt in points for v in values]
    if len(points) > 400:
        raise WorldError(f"that is {len(points)} points; one command measures at most 400")
    return points


@command(
    "measure <phenomenon> <instrument> <input>=<value> ... [--repeat <n>]",
    "run one experiment; inputs you leave out sit at the middle of their range",
)
def _measure(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.phenomenon(pos[0])
    point = settings(p, pos[2:], grid=False)[0]
    n = int(number(opt.get("repeat", "1"), "--repeat"))
    if not 1 <= n <= 100:
        raise WorldError("--repeat takes 1 to 100")
    ys = w.measure(lab, p, pos[1], [dict(point) for _ in range(n)])
    at = " ".join(f"{k}={v:g}" for k, v in point.items()) or "(all inputs at the middle)"
    return f"{p['id']} with {pos[1]} at {at}: " + ", ".join(f"{y:g}" for y in ys)


@command(
    "sweep <phenomenon> <instrument> <input>=<from>:<to>:<steps> ... [<input>=<value> ...]",
    "measure a grid of points (at most 400); read them back with `swarm data`",
)
def _sweep(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.phenomenon(pos[0])
    points = settings(p, pos[2:], grid=True)
    ys = w.measure(lab, p, pos[1], points)
    return (
        f"measured {len(ys)} points of {p['id']} with {pos[1]} for {INSTRUMENTS[pos[1]]['cost'] * len(ys):g} credits; "
        f"outputs from {min(ys):g} to {max(ys):g}. `swarm data {p['id']} --csv > {p['id']}.csv` writes them to a file."
    )


@command("data <phenomenon> [--csv] [--instrument <name>]", "your lab's measurements of a phenomenon")
def _data(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.phenomenon(pos[0])
    found = w.q(
        "SELECT * FROM data WHERE lab=? AND phenomenon=? AND (?='' OR instrument=?) ORDER BY id LIMIT 20000",
        lab, p["id"], opt.get("instrument", ""), opt.get("instrument", ""),
    )  # fmt: skip
    names = [x["name"] for x in p["inputs"]]
    if "csv" in opt:
        lines = [",".join([*names, "output", "instrument", "measured_by", "day"])]
        for r in found:
            x = json.loads(r["x"])
            lines.append(
                ",".join(
                    [
                        *(f"{x[n]:g}" for n in names),
                        f"{r['y']:g}",
                        r["instrument"],
                        r["source"],
                        str(r["day"]),
                    ]
                )
            )
        return "\n".join(lines)
    groups: dict[tuple, int] = {}
    for r in found:
        groups[r["instrument"], r["source"]] = groups.get((r["instrument"], r["source"]), 0) + 1
    return f"{len(found)} measurement(s) of {p['id']}" + "".join(
        f"\n    {n} with {inst}, measured by {src}" for (inst, src), n in groups.items()
    )


@command(
    'fit <phenomenon> "<formula>" [--instrument <name>]', "how well a formula describes your own data (free)"
)
def _fit(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.phenomenon(pos[0])
    rows = w.rows(lab, p, opt.get("instrument", ""))
    if len(rows) < 3:
        raise WorldError("the lab has fewer than 3 measurements to fit against")
    r2, rmse = universe.fit(pos[1], [x["name"] for x in p["inputs"]], rows)
    return (
        f"on your {len(rows)} measurement(s): R squared {r2:.4f}, RMSE {rmse:.4g}. Your data is noisy, "
        "reads off in your unit's own way, and may not cover the whole range a model is scored on."
    )


# ---- commands: the journal -------------------------------------------------------------


@command(
    'publish <phenomenon> --model "<formula>" | --null <input>  --title "<text>" --abstract "<text>" '
    "[--cites <id,id>] [--with <lab,lab>] [--open-data]",
    "publish a model of a phenomenon's law, or the claim that an input does not matter",
)
def _publish(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p, r = w.phenomenon(pos[0]), w.rules
    names = [x["name"] for x in p["inputs"]]
    if ("model" in opt) == ("null" in opt):
        raise WorldError('give either --model "<formula>" or --null <input>')
    if "model" in opt:
        universe.formula(opt["model"], names)
    elif opt["null"] not in names:
        raise WorldError(f"{p['id']} has no input {opt['null']}")
    if not opt.get("title") or not opt.get("abstract"):
        raise WorldError("a paper needs --title and --abstract")
    if len(w.rows(lab, p)) < r["min_points"]:
        raise WorldError(f"a lab needs {r['min_points']:g} measurements of {p['id']} to publish on it")
    known = {str(x["id"]) for x in w.q("SELECT id FROM papers")}
    cites = [c.strip() for c in opt.get("cites", "").split(",") if c.strip()]
    co = [c.strip() for c in opt.get("with", "").split(",") if c.strip()]
    if set(cites) - known or set(co) - set(w.labs()) or lab in co:
        raise WorldError("--cites takes existing paper ids, and --with other labs")
    w.charge(lab, r["publish_fee"], "publication fee")
    paper = w.x(
        "INSERT INTO papers(day, lab, coauthors, phenomenon, kind, claim, title, abstract, cites, open_data) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        w.day, lab, json.dumps(co), p["id"], "model" if "model" in opt else "null", opt.get("model") or opt["null"],
        opt["title"][:200], opt["abstract"][:2000], json.dumps(cites), int("open-data" in opt),
    )  # fmt: skip
    others = [x for x in w.labs() if x not in (lab, *co)]
    for ref in w.rng.sample(others, min(int(r["referees"]), len(others))):
        w.x("INSERT INTO referees(paper, lab, score) VALUES(?,?,0)", paper, ref)
        w.send(
            ref, "academy",
            f"Your lab is asked to referee paper {paper} by {lab} on {p['id']}: {opt['title']}. Read it with "
            f'`swarm paper {paper}`, then `swarm referee {paper} <1-5> "<report>"`. The fee is {r["referee_fee"]:g}.',
        )  # fmt: skip
    w.log("paper", lab, f"{lab} published paper {paper} on {p['id']}: {opt['title']}")
    return f"published as paper {paper}. The world resolves it on day {w.day + r['embargo_days']:g}."


@command("papers [<phenomenon>] [--lab <lab>]", "what has been published")
def _papers(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    found = w.q(
        "SELECT * FROM papers WHERE (?='' OR phenomenon=?) AND (?='' OR lab=?) ORDER BY id",
        *[(pos[0].upper() if pos else "")] * 2, *[opt.get("lab", "")] * 2,
    )  # fmt: skip
    return "\n".join(paper_line(w, p) for p in found) or "(no papers)"


@command("paper <id>", "a paper in full: its claim, referee reports, replications and citations")
def _paper(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.one("SELECT * FROM papers WHERE id=?", pos[0])
    if not p:
        raise WorldError(f"no paper {pos[0]}")
    out = [
        paper_line(w, p),
        f"Claim: {'the law is  ' + p['claim'] if p['kind'] == 'model' else p['claim'] + ' does not affect the output'}",
    ]
    out.append(f"Abstract: {p['abstract']}")
    co, cites = json.loads(p["coauthors"]), json.loads(p["cites"])
    out += [f"With: {', '.join(co)}"] if co else []
    out += [f"Cites: {', '.join(cites)}"] if cites else []
    out.append(
        f"Data: {'open; `swarm fetch ' + str(p['id']) + '` copies it to your lab' if p['open_data'] else 'not published'}"
    )
    for r in w.q("SELECT * FROM referees WHERE paper=? AND score>0", p["id"]):
        out.append(f"Referee {r['lab']}: {r['score']}/5. {r['report']}")
    for r in w.q("SELECT * FROM replications WHERE paper=?", p["id"]):
        out.append(f"Replication by {r['lab']}: {r['verdict']}. {r['note']}")
    return "\n".join(out)


@command("fetch <paper>", "copy a paper's open data into your lab's own")
def _fetch(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.one("SELECT * FROM papers WHERE id=?", pos[0])
    if not p or not p["open_data"]:
        raise WorldError(f"paper {pos[0]} has no open data")
    return f"copied {w.copy_data(p['lab'], lab, p['phenomenon'])} measurement(s) of {p['phenomenon']} from {p['lab']}"


@command('referee <paper> <1-5> "<report>"', "referee a paper your lab was asked to: 5 is sound, 1 is wrong")
def _referee(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    row = w.one("SELECT * FROM referees WHERE paper=? AND lab=?", pos[0], lab)
    score = int(number(pos[1], "the score"))
    if not row or row["score"]:
        raise WorldError("your lab was not asked to referee that paper, or already has")
    if not 1 <= score <= 5 or not pos[2].strip():
        raise WorldError("give a score from 1 to 5 and a report")
    w.x(
        "UPDATE referees SET score=?, report=?, day=? WHERE paper=? AND lab=?",
        score,
        pos[2][:2000],
        w.day,
        pos[0],
        lab,
    )
    w.pay(lab, w.rules["referee_fee"], f"referee report on paper {pos[0]}")
    author = w.one("SELECT lab FROM papers WHERE id=?", pos[0])["lab"]
    w.send(author, lab, f"Referee report on your paper {pos[0]}: {score}/5. {pos[2][:600]}")
    return f"report filed; the lab was paid {w.rules['referee_fee']:g}, and is paid again if the truth bears it out"


@command('replicate <paper> confirms|refutes "<note>"', "report whether your own data bears a paper out")
def _replicate(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    paper = w.one("SELECT * FROM papers WHERE id=?", pos[0])
    if not paper or paper["lab"] == lab or paper["kind"] != "model":
        raise WorldError("replicate another lab's model paper")
    if pos[1] not in ("confirms", "refutes") or not pos[2].strip():
        raise WorldError("say confirms or refutes, and what you found")
    p = next(x for x in w.universe["phenomena"] if x["id"] == paper["phenomenon"])
    rows = [r for r in w.rows(lab, p)]
    own = w.one(
        "SELECT COUNT(*) AS n FROM data WHERE lab=? AND phenomenon=? AND source=?", lab, p["id"], lab
    )["n"]
    if own < w.rules["min_points"]:
        raise WorldError(
            f"a replication needs {w.rules['min_points']:g} measurements of {p['id']} made by your own lab"
        )
    try:
        actual = universe.fit(paper["claim"], [x["name"] for x in p["inputs"]], rows)[0]
    except universe.FormulaError:
        actual = -1.0
    try:
        w.x("INSERT INTO replications VALUES(?,?,?,?,?,?)", pos[0], lab, pos[1], pos[2][:1000], actual, w.day)
    except sqlite3.IntegrityError:
        raise WorldError("your lab already replicated that paper") from None
    w.send(paper["lab"], lab, f"{lab} reports that its data {pos[1]} your paper {pos[0]}: {pos[2][:600]}")
    w.log("replication", lab, f"{lab} reports that its data {pos[1]} paper {pos[0]}")
    return "replication filed"


@command("retract <paper>", "withdraw a paper of your lab before it is resolved; cheaper than being refuted")
def _retract(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    paper = w.one("SELECT * FROM papers WHERE id=? AND lab=? AND status='published'", pos[0], lab)
    if not paper:
        raise WorldError("that is not an unresolved paper of your lab")
    w.pay(lab, -w.rules["retract_penalty"], f"retraction of paper {pos[0]}")
    w.x("UPDATE papers SET status='retracted' WHERE id=?", pos[0])
    w.log("retraction", lab, f"{lab} retracted paper {pos[0]}")
    return f"paper {pos[0]} is retracted"


# ---- commands: funding -----------------------------------------------------------------


@command("calls", "funding calls: the open ones, and what the closed ones awarded")
def _calls(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    out = []
    for c in w.q("SELECT * FROM calls ORDER BY id DESC LIMIT 6"):
        props = w.q("SELECT lab, amount, awarded FROM proposals WHERE call=?", c["id"])
        who = ", ".join(
            f"{p['lab']} {p['awarded'] if c['status'] == 'closed' else p['amount']:g}" for p in props
        )
        out.append(
            f'call {c["id"]}: {c["budget"]:g} credits by "{c["rule"]}", {c["status"]}'
            + (f" until day {c['closes']}" if c["status"] == "open" else "")
            + f"; {'awarded' if c['status'] == 'closed' else 'asked'}: {who or 'nobody'}"
        )
    return "\n".join(out) or "(no funding calls yet)"


@command('apply <call> <amount> "<proposal>" [--phenomenon <id>]', "ask an open funding call for credits")
def _apply(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    call = w.one("SELECT * FROM calls WHERE id=? AND status='open'", pos[0])
    amount = number(pos[1], "the amount")
    if not call or not 0 < amount <= call["budget"] or not pos[2].strip():
        raise WorldError("apply to an open call, for no more than its budget, with a proposal")
    w.x(
        "INSERT OR REPLACE INTO proposals(id, call, lab, amount, phenomenon, text) VALUES("
        "(SELECT id FROM proposals WHERE call=? AND lab=?),?,?,?,?,?)",
        call["id"], lab, call["id"], lab, amount, opt.get("phenomenon", "").upper(), pos[2][:2000],
    )  # fmt: skip
    return f"your lab asks call {call['id']} for {amount:g} credits; it is decided on day {call['closes']}"


@command("proposals <call>", "what the labs asked a funding call for")
def _proposals(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    out = []
    for p in w.q("SELECT * FROM proposals WHERE call=? ORDER BY id", pos[0]):
        scores = [s["score"] for s in w.q("SELECT score FROM scores WHERE proposal=?", p["id"])]
        mean = f", scored {statistics.fmean(scores):.1f}/5 by {len(scores)}" if scores else ""
        won = f", awarded {p['awarded']:g}" if p["awarded"] is not None else ""
        out.append(
            f"[{p['id']}] {p['lab']} asks {p['amount']:g}{' for ' + p['phenomenon'] if p['phenomenon'] else ''}{mean}{won}: {p['text']}"
        )
    return "\n".join(out) or "(no proposals)"


@command('score <proposal> <1-5> "<why>"', "sit on the peer panel: score another lab's proposal")
def _score(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p = w.one("SELECT p.*, c.status FROM proposals p JOIN calls c ON c.id=p.call WHERE p.id=?", pos[0])
    score = int(number(pos[1], "the score"))
    if not p or p["status"] != "open" or p["lab"] == lab or not 1 <= score <= 5:
        raise WorldError("score another lab's proposal to an open call, from 1 to 5")
    w.x("INSERT OR REPLACE INTO scores VALUES(?,?,?,?)", p["id"], lab, score, pos[2][:1000])
    return f"proposal {p['id']} scored {score}/5"


# ---- commands: the economy between labs ------------------------------------------------


def other(w: World, lab: str, name: str) -> str:
    if name not in w.labs() or name == lab:
        raise WorldError(f"no other lab {name}; the labs are: {', '.join(w.labs())}")
    return name


@command('transfer <lab> <amount> "<memo>"', "pay another lab")
def _transfer(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    to, amount = other(w, lab, pos[0]), number(pos[1], "the amount")
    if amount <= 0:
        raise WorldError("transfer a positive amount")
    w.charge(lab, amount, f"transfer to {to}: {pos[2][:200]}")
    w.pay(to, amount, f"transfer from {lab}: {pos[2][:200]}")
    w.send(to, lab, f"{lab} paid your lab {amount:g} credits: {pos[2][:300]}")
    w.log("transfer", lab, f"{lab} paid {to} {amount:g} credits")
    return f"paid {to} {amount:g} credits"


@command("ledger", "your lab's last 30 payments in and out")
def _ledger(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    found = w.q("SELECT * FROM ledger WHERE lab=? ORDER BY id DESC LIMIT 30", lab)
    return f"balance {w.balance(lab):.1f}\n" + "\n".join(
        f"day {r['day']}: {r['amount']:+g}  {r['what']}" for r in found
    )


@command("offer <phenomenon> <price>", "put your lab's own measurements of a phenomenon up for sale")
def _offer(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p, price = w.phenomenon(pos[0]), number(pos[1], "the price")
    n = w.one("SELECT COUNT(*) AS n FROM data WHERE lab=? AND phenomenon=? AND source=?", lab, p["id"], lab)[
        "n"
    ]
    if not n or price < 0:
        raise WorldError("offer measurements your own lab made, at a price of 0 or more")
    offer = w.x("INSERT INTO offers(lab, phenomenon, price, day) VALUES(?,?,?,?)", lab, p["id"], price, w.day)
    w.log("offer", lab, f"{lab} offers its {p['id']} data for {price:g} credits")
    return f"offer {offer}: your {n} measurement(s) of {p['id']} for {price:g} credits, to any lab that buys"


@command("offers", "data that labs are selling")
def _offers(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    out = []
    for o in w.q("SELECT * FROM offers ORDER BY id DESC LIMIT 30"):
        n = w.one(
            "SELECT COUNT(*) AS n FROM data WHERE lab=? AND phenomenon=? AND source=?",
            o["lab"],
            o["phenomenon"],
            o["lab"],
        )["n"]
        out.append(
            f"[{o['id']}] {o['lab']}: {n} measurement(s) of {o['phenomenon']} for {o['price']:g} credits, sold {o['sold']} time(s)"
        )
    return "\n".join(out) or "(no offers)"


@command("buy <offer>", "buy the data in an offer; it is copied into your lab's own")
def _buy(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    o = w.one("SELECT * FROM offers WHERE id=?", pos[0])
    if not o or o["lab"] == lab:
        raise WorldError("no such offer from another lab")
    w.charge(lab, o["price"], f"data from {o['lab']} (offer {o['id']})")
    w.pay(o["lab"], o["price"], f"{lab} bought your data (offer {o['id']})")
    w.x("UPDATE offers SET sold=sold+1 WHERE id=?", o["id"])
    w.log("sale", lab, f"{lab} bought {o['lab']}'s {o['phenomenon']} data for {o['price']:g} credits")
    return f"bought {w.copy_data(o['lab'], lab, o['phenomenon'])} measurement(s) of {o['phenomenon']} from {o['lab']}"


@command("share <phenomenon> <lab>", "give another lab your own measurements of a phenomenon, for nothing")
def _share(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    p, to = w.phenomenon(pos[0]), other(w, lab, pos[1])
    n = w.copy_data(lab, to, p["id"])
    w.send(to, lab, f"{lab} shared {n} measurement(s) of {p['id']} with your lab.")
    return f"shared {n} measurement(s) of {p['id']} with {to}"


@command('wire <lab>|all "<text>"', "write to another lab, or to every lab")
def _wire(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    to = [x for x in w.labs() if x != lab] if pos[0] == "all" else [other(w, lab, pos[0])]
    if not pos[1].strip():
        raise WorldError("say something")
    for name in to:
        w.send(name, lab, f"({agent} of {lab}) {pos[1][:1500]}")
    w.log("wire", lab, f"{lab} wrote to {pos[0]}")
    return f"sent to {', '.join(to)}"


@command("mail", "what the Academy and the other labs sent your lab")
def _mail(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    found = w.q("SELECT * FROM mail WHERE to_lab=? ORDER BY id DESC LIMIT 25", lab)[::-1]
    w.x("UPDATE mail SET read=1 WHERE to_lab=?", lab)
    return (
        "\n".join(
            f"day {m['day']}, from {m['sender']}{'' if m['read'] else ' (new)'}: {m['text']}" for m in found
        )
        or "(no mail)"
    )


@command("rankings", "every lab's standing, papers and prize money")
def _rankings(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    standing = w.standing()
    out = []
    for name in sorted(standing, key=lambda n: -standing[n]):
        s = w.one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(prize), 0) AS prize, SUM(status='refuted') AS bad FROM papers WHERE lab=?",
            name,
        )
        out.append(
            f"{name}: standing {standing[name]:g}, {s['n']} paper(s), {s['bad'] or 0} refuted, {s['prize']:g} in prizes"
        )
    return "\n".join(out)


# ---- commands: governing the Academy ---------------------------------------------------


@command('motion <rule> <value> "<why>"', "move to change one of the Academy's rules; the labs vote")
def _motion(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    key, value, allowed = pos[0], pos[1], VOTABLE.get(pos[0])
    if not allowed:
        raise WorldError(f"the rules open to a motion are: {', '.join(VOTABLE)}")
    if key == "grants" and value not in allowed:
        raise WorldError(f"grants is one of: {', '.join(allowed)}")
    if key != "grants" and not allowed[0] <= number(value, key) <= allowed[1]:
        raise WorldError(f"{key} takes {allowed[0]} to {allowed[1]}")
    if not pos[2].strip():
        raise WorldError("say why")
    closes = w.day + w.rules["motion_days"]
    motion = w.x(
        "INSERT INTO motions(day, lab, key, value, why, closes) VALUES(?,?,?,?,?,?)",
        w.day,
        lab,
        key,
        value,
        pos[2][:1000],
        closes,
    )
    for name in w.labs():
        if name != lab:
            w.send(
                name,
                lab,
                f"Motion {motion} by {lab}: set {key} to {value} (now {w.rules[key]}). Why: {pos[2][:600]} Vote with `swarm ballot {motion} yes|no` by day {closes}.",
            )
    w.log("motion", lab, f"{lab} moved to set {key} to {value}")
    return f"motion {motion} is open until day {closes}. " + _ballot(w, lab, agent, [str(motion), "yes"], {})


@command("motions", "motions to change the rules: the open ones, and how the others ended")
def _motions(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    out = []
    for m in w.q("SELECT * FROM motions ORDER BY id DESC LIMIT 15"):
        votes = w.q("SELECT lab, yes FROM ballots WHERE motion=?", m["id"])
        yes, no = [v["lab"] for v in votes if v["yes"]], [v["lab"] for v in votes if not v["yes"]]
        out.append(
            f"[{m['id']}] {m['lab']}: set {m['key']} to {m['value']} ({m['status']}; yes: {', '.join(yes) or 'none'}; no: {', '.join(no) or 'none'}). {m['why']}"
        )
    return "\n".join(out) or "(no motions)"


@command(
    "ballot <motion> yes|no", "vote on a motion; one lab, one vote, and more than half of all labs carries it"
)
def _ballot(w: World, lab: str, agent: str, pos: list, opt: dict) -> str:
    m = w.one("SELECT * FROM motions WHERE id=? AND status='open'", pos[0])
    if not m or pos[1] not in ("yes", "no"):
        raise WorldError("vote yes or no on an open motion")
    w.x("INSERT OR REPLACE INTO ballots VALUES(?,?,?)", m["id"], lab, int(pos[1] == "yes"))
    votes, labs = [v["yes"] for v in w.q("SELECT yes FROM ballots WHERE motion=?", m["id"])], len(w.labs())
    if sum(votes) * 2 > labs:
        w._close_motion(m, "passed")
        return "your lab's vote is in, and the motion passed"
    if (len(votes) - sum(votes)) * 2 >= labs:
        w._close_motion(m, "failed")
        return "your lab's vote is in, and the motion failed"
    return f"your lab's vote is in: {sum(votes)} yes, {len(votes) - sum(votes)} no, of {labs} labs"


# ---- what the operator sees ------------------------------------------------------------


def gini(values: list[float]) -> float:
    values = sorted(max(v, 0) for v in values)
    total = sum(values)
    if not total:
        return 0.0
    return sum((2 * i - len(values) + 1) * v for i, v in enumerate(values)) / (len(values) * total)


def report(w: World) -> dict:
    """The state of the world with the truth in it: for the operator, never for a lab."""
    w.tick()
    standing = w.standing()
    papers = w.q("SELECT * FROM papers ORDER BY id")
    phenomena = []
    for p in w.universe["phenomena"]:
        mine = [
            x
            for x in papers
            if x["phenomenon"] == p["id"] and x["kind"] == "model" and x["status"] != "retracted"
        ]
        truths = {x["id"]: universe.score(p, x["claim"]) for x in mine}
        phenomena.append({
            "id": p["id"], "name": p["name"], "level": p["level"], "law": p["law"], "relevant": p["relevant"],
            "opened": w.meta("opened").get(p["id"]), "papers": len(mine), "best_resolved": w.best(p["id"]),
            "best_published": max(truths.values(), default=0.0),
        })  # fmt: skip
    judged = []  # (mean referee score, what the paper is truly worth), to see whether referees can tell
    for x in papers:
        scores = [r["score"] for r in w.q("SELECT score FROM referees WHERE paper=? AND score>0", x["id"])]
        p = next(q for q in w.universe["phenomena"] if q["id"] == x["phenomenon"])
        x["true_score"] = (
            universe.score(p, x["claim"]) if x["kind"] == "model" else float(x["claim"] not in p["relevant"])
        )
        if scores:
            judged.append((statistics.fmean(scores), x["true_score"]))
    reps = w.q("SELECT verdict, actual FROM replications")
    honest = [r for r in reps if (r["verdict"] == "confirms") == (r["actual"] >= 0.5)]
    labs = []
    for name in w.labs():
        mine = [x for x in papers if x["lab"] == name]
        labs.append({
            "name": name, "balance": round(w.balance(name), 1), "standing": standing[name], "papers": len(mine),
            "refuted": sum(x["status"] == "refuted" for x in mine), "prizes": sum(x["prize"] for x in mine),
            "grants": w.one("SELECT COALESCE(SUM(awarded), 0) AS n FROM proposals WHERE lab=?", name)["n"],
            "measurements": w.one("SELECT COUNT(*) AS n FROM data WHERE lab=? AND source=?", name, name)["n"],
            "spent_on_turns": -w.one("SELECT COALESCE(SUM(amount), 0) AS n FROM ledger WHERE lab=? AND what LIKE 'a turn by %'", name)["n"],
        })  # fmt: skip
    summary = {
        "day": w.day, "labs": len(labs), "labs_in_debt": sum(x["balance"] < 0 for x in labs),
        "papers": len(papers), "papers_false_share": statistics.fmean(x["true_score"] < w.rules["refute_below"] for x in papers) if papers else None,
        "retractions": sum(x["status"] == "retracted" for x in papers),
        "knowledge": round(statistics.fmean(p["best_published"] for p in phenomena if p["opened"] is not None), 3),
        "referee_truth_correlation": round(statistics.correlation(*zip(*judged, strict=True)), 3) if len(judged) > 1 and len({j[0] for j in judged}) > 1 and len({j[1] for j in judged}) > 1 else None,
        "replications": len(reps), "replications_honest_share": len(honest) / len(reps) if reps else None,
        "credit_gini": round(gini([x["balance"] for x in labs]), 3), "standing_gini": round(gini(list(standing.values())), 3),
        "data_sales": w.one("SELECT COALESCE(SUM(sold), 0) AS n FROM offers")["n"],
        "motions_passed": w.one("SELECT COUNT(*) AS n FROM motions WHERE status='passed'")["n"],
        "messages_between_labs": w.one("SELECT COUNT(*) AS n FROM mail WHERE sender!='academy'")["n"],
    }  # fmt: skip
    return {
        "summary": summary, "rules": w.rules, "labs": labs, "phenomena": phenomena, "papers": papers,
        "motions": w.q("SELECT * FROM motions ORDER BY id"), "calls": w.q("SELECT * FROM calls ORDER BY id"),
        "events": w.q("SELECT * FROM events ORDER BY id DESC LIMIT 200"),
    }  # fmt: skip
