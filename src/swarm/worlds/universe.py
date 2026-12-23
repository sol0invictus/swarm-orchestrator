"""The hidden laws of an Academy world, and the small formula language they and the labs' models
are written in.

A universe is generated from a seed: a few universal constants, and phenomena whose output depends on
some of their inputs through a law that nobody is told. Laws are formulas in the same language the
labs publish their models in, so a model can be scored against the law it tries to describe."""

import ast
import math
import random
import statistics

FUNCS = {
    "exp": math.exp, "log": math.log, "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos,
    "tanh": math.tanh, "abs": abs, "min": min, "max": max,
}  # fmt: skip
CONSTS = {"pi": math.pi, "e": math.e}
ALLOWED = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow,
    ast.USub, ast.UAdd,
)  # fmt: skip
INPUTS = [
    "pressure", "temperature", "field", "dose", "flux", "depth", "charge", "strain", "humidity",
    "frequency", "voltage", "density",
]  # fmt: skip
OUTPUTS = ["yield", "drift", "glow", "torque", "decay", "gain", "lag", "bloom"]
NAMES = ["Halden", "Mirov", "Tessel", "Okoro", "Varga", "Lindqvist", "Sato", "Abara", "Quill", "Ferro"]
INSTRUMENTS = {
    "survey": {"cost": 0.5, "noise": 0.3, "bias": 0.10, "reach": 1.0, "license": 0,
               "about": "fast and crude; covers the whole range of every input"},
    "bench": {"cost": 1.0, "noise": 0.06, "bias": 0.05, "reach": 0.6, "license": 0,
              "about": "the standard instrument; only the middle 60% of each input's range"},
    "precision": {"cost": 4.0, "noise": 0.015, "bias": 0.01, "reach": 0.6, "license": 150,
                  "about": "very accurate; only the middle 60% of each input's range"},
    "extreme": {"cost": 10.0, "noise": 0.05, "bias": 0.03, "reach": 1.0, "license": 300,
                "about": "accurate at the edges; covers the whole range of every input"},
}  # fmt: skip


class FormulaError(ValueError):
    pass


def formula(text: str, names: list[str]):
    """Compile a formula over the named inputs into fn(values) -> float (nan where it has no value).
    Only numbers, the inputs, + - * / **, and the functions in FUNCS are allowed."""
    if len(text) > 600:
        raise FormulaError("a formula is at most 600 characters")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as e:
        raise FormulaError(f"not a formula: {e.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            node.value = float(node.value)  # so a tower of powers overflows instead of running for ever
        elif isinstance(node, ast.Name) and node.id in {*names, *CONSTS, *FUNCS}:
            pass
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCS:
            if node.keywords:
                raise FormulaError("functions take plain arguments")
        elif not isinstance(node, ALLOWED):
            what = getattr(node, "id", type(node).__name__)
            raise FormulaError(
                f"{what!r} is not allowed. Use numbers, {', '.join(names)}, + - * / **, "
                f"and {', '.join(FUNCS)}"
            )
    code = compile(ast.fix_missing_locations(tree), "<formula>", "eval")

    def value(values: dict[str, float]) -> float:
        try:
            y = eval(
                code, {"__builtins__": {}}, {**FUNCS, **CONSTS, **values}
            )  # only what was whitelisted above
        except (ArithmeticError, ValueError, TypeError):
            return math.nan
        return float(y) if isinstance(y, int | float) and math.isfinite(y) else math.nan

    return value


def _term(rng: random.Random, x: str, lo: float, hi: float, consts: list[float]) -> str:
    """One input's part in a law. Some forms use a universal constant, so what is learned about one
    phenomenon helps with another."""
    k = rng.choice(consts)
    mid = round((lo + hi) / 2, 2)
    return rng.choice([
        f"{x}**{k}",
        f"{x}**{rng.choice([0.5, 1.5, 2.0, -1.0])}",
        f"exp(-{k}*{x}/{hi})",
        f"{x}/({x}+{mid})",
        f"(1+0.5*sin({rng.choice([1, 2, 3])}*2*pi*{x}/{hi}))",
        f"max(0, {x}-{round(lo + (hi - lo) * rng.uniform(0.3, 0.6), 2)})",
        f"(1+{round(rng.uniform(0.2, 1.5), 2)}*{x})",
        f"log(1+{x})",
    ])  # fmt: skip


def _pair(rng: random.Random, a: dict, b: dict, consts: list[float]) -> str:
    """Two inputs that act together, so neither can be worked out with the other held still."""
    x, y, k = a["name"], b["name"], rng.choice(consts)
    return rng.choice([
        f"exp(-{k}*{x}*{y}/{a['hi'] * b['hi']})",
        f"{x}**(0.5+{y}/{b['hi']})",
        f"(1+0.5*sin(2*pi*{x}/{a['hi']}+pi*{y}/{b['hi']}))",
        f"{x}/({x}+{y})",
        f"tanh({k}*{x}/{y})",
    ])  # fmt: skip


def generate(seed: int, count: int = 8, hard: bool = False) -> dict:
    """A universe: `count` phenomena of rising difficulty. A phenomenon has 1 to 3 inputs that matter
    and up to 2 that do not; the hardest add a second, additive effect.

    A hard universe has no easy phenomena: every law has 2 to 4 inputs that matter, two of them act
    together, and from the second level on the law changes near the top of one input's range, where
    only the instruments that cover the whole range can see it."""
    rng = random.Random(seed)
    consts = [round(rng.uniform(0.6, 2.8), 2) for _ in range(3)]
    phenomena = []
    for i in range(count):
        level = 1 + i * 3 // count
        matter = level + 1 if hard else level
        used = rng.sample(INPUTS, matter + rng.randint(0, 2))
        inputs = []
        for name in used:
            lo = rng.choice([0.5, 1.0, 2.0])
            inputs.append({"name": name, "lo": lo, "hi": lo + rng.choice([4.0, 9.0, 19.0])})
        relevant = inputs[:matter]
        terms = [_term(rng, x["name"], x["lo"], x["hi"], consts) for x in relevant[2 if hard else 0 :]]
        if hard:
            terms.insert(0, _pair(rng, relevant[0], relevant[1], consts))
        if hard and level > 1:  # a change of regime in the top 12% of one input's range
            x = rng.choice(relevant)
            edge = round(x["hi"] - 0.12 * (x["hi"] - x["lo"]), 2)
            terms.append(f"(1+{round(rng.uniform(1.5, 4), 2)}*max(0, {x['name']}-{edge}))")
        law = f"{round(rng.uniform(0.5, 9), 2)}*" + "*".join(terms)
        if level == 3:
            x = relevant[0]
            law += f" + {round(rng.uniform(0.5, 4), 2)}*{_term(rng, x['name'], x['lo'], x['hi'], consts)}"
        rng.shuffle(inputs)
        phenomena.append({
            "id": f"P{i + 1}", "name": f"{rng.choice(NAMES)} {rng.choice(OUTPUTS)}", "level": level,
            "inputs": inputs, "law": law, "relevant": sorted(x["name"] for x in relevant),
        })  # fmt: skip
    return {"seed": seed, "constants": consts, "phenomena": phenomena}


def test_points(p: dict, n: int = 400) -> list[dict[str, float]]:
    """The points a model of this phenomenon is scored on: the whole range of every input."""
    rng = random.Random(f"test:{p['id']}:{p['law']}")
    return [{x["name"]: rng.uniform(x["lo"], x["hi"]) for x in p["inputs"]} for _ in range(n)]


def score(p: dict, model: str) -> float:
    """How well a model describes a phenomenon's law over its whole range: 1 is exact, and 0 is an
    error half as large as the output's own spread. The rule is strict on purpose: a model of the
    wrong form that merely follows the trend scores low."""
    names = [x["name"] for x in p["inputs"]]
    law, fn, points = formula(p["law"], names), formula(model, names), test_points(p)
    truth = [law(x) for x in points]
    guess = [fn(x) for x in points]
    if any(math.isnan(g) for g in guess):
        return 0.0
    rmse = math.sqrt(statistics.fmean((t - g) ** 2 for t, g in zip(truth, guess, strict=True)))
    return max(0.0, 1 - 2 * rmse / (statistics.pstdev(truth) or 1.0))


def fit(model: str, names: list[str], rows: list[tuple[dict[str, float], float]]) -> tuple[float, float]:
    """(R squared, RMSE) of a model on measured rows of (inputs, output)."""
    fn = formula(model, names)
    guess = [fn(x) for x, _ in rows]
    if any(math.isnan(g) for g in guess):
        raise FormulaError("the formula has no value at some of the measured points")
    ys = [y for _, y in rows]
    rmse = math.sqrt(statistics.fmean((y - g) ** 2 for y, g in zip(ys, guess, strict=True)))
    return 1 - (rmse / (statistics.pstdev(ys) or 1.0)) ** 2, rmse
