"""The `code` task: a package of modules, each a file of unimplemented functions, checked by hidden cases.

Every function is drawn from a table of families whose parameters are chosen by the seed and written into
the docstring, so no two modules are alike and one module's code does not pass for another's."""

import itertools
import random
import re
from collections.abc import Callable
from functools import partial
from typing import NamedTuple

from .tasks import Task, names

WORDS = ["alpha", "Brook", "cedar", "Delta", "ember", "Fjord", "glade", "Harbor", "iris", "Jolt", "kiln",
         "Lotus", "maple", "Nectar", "olive", "Prism"]  # fmt: skip
SMALL = ["of", "the", "and", "in", "on", "for", "to", "at"]
VOCAB = [*WORDS, *SMALL, "x7", "2024", "90210"]
FIRST = ["amber", "birch", "cobalt", "dune", "ember", "flint", "grove", "heron", "indigo", "juniper", "kestrel", "lumen"]  # fmt: skip
KIND = ["core", "kit", "pack", "set", "tool", "lens", "press", "forge", "bridge", "frame", "weave", "shed"]


def _words(rng: random.Random, n: int, pool: list[str] = VOCAB) -> str:
    return " ".join(rng.choice(pool) for _ in range(n))


def _text(rng: random.Random, extra: list[str] = ()) -> str:  # type: ignore[assignment]
    words = [rng.choice(VOCAB + list(extra)) for _ in range(rng.randint(1, 6))]
    return rng.choice([" ", "  ", ", ", " - "]).join(words) + rng.choice(["", "!", " ", "."])


def _camel(rng: random.Random) -> str:
    name = "".join(rng.choice(WORDS).capitalize() for _ in range(rng.randint(1, 3)))
    return name if rng.random() < 0.5 else name[0].lower() + name[1:]


def _repeats(rng: random.Random) -> str:
    pool = [rng.choice([w, w.lower(), w.upper()]) for w in rng.sample(WORDS, 4)]
    return _words(rng, rng.randint(4, 10), pool)


def _palindrome(rng: random.Random) -> str:
    base = rng.choice(WORDS)
    return rng.choice([_text(rng), f"{base.capitalize()}, {base[::-1]}!", f"{base} {base[::-1]}"])


def _runs(rng: random.Random) -> str:
    return "".join(c * rng.randint(1, 4) for c in rng.choice(WORDS) + rng.choice(WORDS))


def _flag(rng: random.Random, name: str, yes: str, no: str) -> dict:
    """A coin flip as a parameter, with the words that describe it in the docstring as `<name>_text`."""
    value = rng.random() < 0.5
    return {name: value, f"{name}_text": yes if value else no}


class Family(NamedTuple):
    name: str
    sig: str
    doc: str  # filled with the parameters (`{sep!r}` shows a value as Python source)
    body: str  # the reference implementation, unindented, filled the same way
    params: Callable[[random.Random], dict]
    args: Callable[[random.Random, dict], list]  # arguments for one hidden case


SEP = ["-", "_", "."]
FAMILIES = [
    Family("slugify", "text",
           "Lowercase `text`, replace each run of non-alphanumeric characters with one {sep!r}, strip {sep!r} from "
           "both ends, cut the result to at most {limit} characters and strip {sep!r} from its end again.",
           's = re.sub(r"[^a-z0-9]+", {sep!r}, text.lower()).strip({sep!r})\nreturn s[:{limit}].rstrip({sep!r})',
           lambda r: {"sep": r.choice(SEP), "limit": r.randint(10, 24)},
           lambda r, p: [_text(r)]),
    Family("truncate", "text, width",
           "Return `text` unchanged if it fits in `width`; otherwise cut it and end it with {e!r} so the result "
           "is exactly `width` long. Assume width is at least the length of {e!r}.",
           "return text if len(text) <= width else text[: width - len({e!r})] + {e!r}",
           lambda r: {"e": r.choice(["...", "~", ">>", " [more]", "--"])},
           lambda r, p: [_text(r), r.randint(len(p["e"]), len(p["e"]) + 12)]),
    Family("wrap", "text, width",
           "Greedy word wrap: a list of lines, each at most `width` characters long including its indent of "
           "{indent} spaces, with single spaces between words; words are never split. Assume no word is longer "
           "than width - {indent}.",
           'lines = []\nfor w in text.split():\n    if lines and len(lines[-1]) + 1 + len(w) <= width:\n'
           '        lines[-1] += " " + w\n    else:\n        lines.append(" " * {indent} + w)\nreturn lines',
           lambda r: {"indent": r.randint(0, 4)},
           lambda r, p: [_words(r, r.randint(3, 9)), p["indent"] + r.randint(10, 16)]),
    Family("caesar", "text, shift",
           "Shift ASCII letters by `shift` positions in the alphabet, wrapping around, and keep their case{digits_text}.",
           'out = []\nfor c in text:\n    if c.isalpha() and c.isascii():\n'
           '        base = ord("a" if c.islower() else "A")\n        out.append(chr((ord(c) - base + shift) % 26 + base))\n'
           '    elif {digits!r} and c.isdigit():\n        out.append(str((int(c) + shift) % 10))\n'
           '    else:\n        out.append(c)\nreturn "".join(out)',
           lambda r: _flag(r, "digits", "; digits shift by `shift` modulo 10 too, anything else stays",
                           "; leave every other character alone"),
           lambda r, p: [_text(r), r.randint(-30, 30)]),
    Family("title_case", "text",
           "Capitalize each whitespace-separated word and lowercase the rest, except words that are in {small!r} "
           "when compared in lowercase: those stay lowercase unless they come first. Join with single spaces.",
           'out = []\nfor i, w in enumerate(text.split()):\n    out.append(w.lower() if i and w.lower() in {small!r} else w.capitalize())\n'
           'return " ".join(out)',
           lambda r: {"small": sorted(r.sample(SMALL, 3))},
           lambda r, p: [_text(r, p["small"] * 3)]),
    Family("dedupe_words", "text",
           "Remove repeated words ({ci_text}), keeping the {keep} occurrence of each and the order of the kept words; "
           "join with single spaces.",
           'words = text.split()\nif {keep!r} == "last":\n    words.reverse()\nseen, out = set(), []\n'
           'for w in words:\n    key = w.lower() if {ci!r} else w\n    if key not in seen:\n        seen.add(key)\n        out.append(w)\n'
           'if {keep!r} == "last":\n    out.reverse()\nreturn " ".join(out)',
           lambda r: {**_flag(r, "ci", "ignoring case", "case-sensitive"), "keep": r.choice(["first", "last"])},
           lambda r, p: [_repeats(r)]),
    Family("count_chars", "text",
           "Number of characters of `text` that are one of {chars!r}, ignoring case.",
           "return sum(c in {chars!r} for c in text.lower())",
           lambda r: {"chars": "".join(sorted(r.sample("aeioulnrst", 3)))},
           lambda r, p: [_text(r)]),
    Family("camel_to_snake", "name",
           "Convert camelCase or PascalCase to lowercase words joined by {sep!r}.",
           'return re.sub(r"(?<!^)(?=[A-Z])", {sep!r}, name).lower()',
           lambda r: {"sep": r.choice(SEP)},
           lambda r, p: [_camel(r)]),
    Family("snake_to_camel", "name",
           "Split `name` on {sep!r}, capitalize every piece{pascal_text} and join them with nothing between.",
           "p = name.split({sep!r})\nhead = p[0].capitalize() if {pascal!r} else p[0].lower()\n"
           'return head + "".join(w.capitalize() for w in p[1:])',
           lambda r: {**_flag(r, "pascal", "", " except the first, which is all lowercase"), "sep": r.choice(SEP)},
           lambda r, p: [p["sep"].join(r.choice(WORDS).lower() for _ in range(r.randint(1, 4)))]),
    Family("is_palindrome", "text",
           "True if `text` reads the same both ways, ignoring case and every character that is not a letter{digits_text}.",
           's = re.sub("[^a-z0-9]" if {digits!r} else "[^a-z]", "", text.lower())\nreturn s == s[::-1]',
           lambda r: _flag(r, "digits", " or digit", ""),
           lambda r, p: [_palindrome(r)]),
    Family("count_words", "text",
           "Number of whitespace-separated words of `text` with at least {n} letters; only letters (a-z, any "
           "case) count towards a word's length.",
           'return sum(len(re.sub(r"[^A-Za-z]", "", w)) >= {n} for w in text.split())',
           lambda r: {"n": r.randint(2, 6)},
           lambda r, p: [_text(r)]),
    Family("initials", "text",
           "The first character of each of the first {limit} whitespace-separated words of `text`, {upper_text}, "
           "joined with {sep!r}.",
           "return {sep!r}.join((w[0].upper() if {upper!r} else w[0].lower()) for w in text.split()[:{limit}])",
           lambda r: {**_flag(r, "upper", "uppercased", "lowercased"), "sep": r.choice(["", ".", "-"]), "limit": r.randint(2, 5)},
           lambda r, p: [_text(r)]),
    Family("pad_center", "text, width",
           "Center `text` in `width` characters using {fill!r}: the left padding is (width - len(text)) // 2 and "
           "the rest goes on the right. Return `text` unchanged if it is not shorter than `width`.",
           "if len(text) >= width:\n    return text\nleft = (width - len(text)) // 2\n"
           "return {fill!r} * left + text + {fill!r} * (width - len(text) - left)",
           lambda r: {"fill": r.choice(["*", "-", ".", "#", "="])},
           lambda r, p: [r.choice(WORDS), r.randint(4, 16)]),
    Family("group_chars", "text",
           "Remove all spaces from `text`, split it into pieces of {n} characters (the last may be shorter) and "
           "join the pieces with {sep!r}.",
           's = text.replace(" ", "")\nreturn {sep!r}.join(s[i : i + {n}] for i in range(0, len(s), {n}))',
           lambda r: {"n": r.randint(2, 4), "sep": r.choice(["-", " ", ":"])},
           lambda r, p: [_text(r)]),
    Family("run_length", "text",
           "Run-length encode `text`: each run of one repeated character becomes {first_text}; concatenate the runs.",
           'out = []\nfor c, g in itertools.groupby(text):\n    n = len(list(g))\n'
           "    out.append(c + str(n) if {first!r} else str(n) + c)\n"
           'return "".join(out)',
           lambda r: _flag(r, "first", "the character then its count", "its count then the character"),
           lambda r, p: [_runs(r)]),
]  # fmt: skip
UNARY = {
    "slugify",
    "title_case",
    "dedupe_words",
    "camel_to_snake",
    "snake_to_camel",
    "group_chars",
    "initials",
    "run_length",
}  # text in, text out
CASES = 6


def _indent(text: str) -> str:
    return "\n".join("    " + line for line in text.splitlines())


def _stub(name: str, doc: str, funcs: list[tuple[str, str, str]]) -> str:
    out = (
        f'"""kit.{name}: {doc} Every function still needs an implementation; its docstring is its spec."""\n'
    )
    return out + "".join(
        f'\n\ndef {n}({s}):\n    """{d}"""\n    raise NotImplementedError\n' for n, s, d in funcs
    )


def _cases(make_args: Callable[[], list], call: Callable) -> list:
    return [[args, call(*args)] for args in (make_args() for _ in range(CASES))]


def _combo_args(rng: random.Random, fa: Family, pa: dict, fb: Family, pb: dict) -> list:
    return fa.args(rng, pa) + fb.args(rng, pb)[1:]


def _combo_call(first: Callable, second: Callable, text: str, *rest) -> object:
    return second(first(text), *rest)


def generate(seed: int, size: int = 1) -> Task:
    rng = random.Random(seed)
    n = 12 * size
    mod_names = names(rng, FIRST, KIND, n, "_")
    unary = [f for f in FAMILIES if f.name in UNARY]
    mods, spaces, expected, stubs, reference = [], [], {}, {}, {}
    for name in mod_names[: n - 2]:
        first = rng.choice(unary)
        funcs = [first, *rng.sample([f for f in FAMILIES if f is not first], 7)]
        rng.shuffle(funcs)
        mods.append([(f, f.params(rng)) for f in funcs])
        source = "import itertools\nimport re\n" + "".join(
            f"\n\ndef {f.name}({f.sig}):\n{_indent(f.body.format(**p))}\n" for f, p in mods[-1]
        )
        space: dict = {"re": re, "itertools": itertools}
        exec(source, space)  # noqa: S102 - reference code built from this file's table
        spaces.append(space)
        reference[f"kit/{name}.py"] = source
        stubs[name] = _stub(
            name, "small string helpers.", [(f.name, f.sig, f.doc.format(**p)) for f, p in mods[-1]]
        )
        expected[f"kit.{name}"] = {
            f.name: _cases(partial(f.args, rng, p), space[f.name]) for f, p in mods[-1]
        }
    combos = []
    for name in mod_names[n - 2 :]:
        ia, ib = rng.sample(range(n - 2), 2)
        pairs = {}
        while len(pairs) < 3:
            fa = rng.choice([f for f, _ in mods[ia] if f.name in UNARY])
            fb = rng.choice(mods[ib])[0]
            pairs[f"{fa.name}_then_{fb.name}"] = (fa, fb)
        a, b = mod_names[ia], mod_names[ib]
        defs, cases = [], {}
        for fname, (fa, fb) in pairs.items():
            pa, pb = dict(mods[ia])[fa], dict(mods[ib])[fb]
            params = [p.strip() for p in fb.sig.split(",")]
            call = ", ".join([f"{a}.{fa.name}({params[0]})", *params[1:]])
            doc = f"`{b}.{fb.name}` of the result of `{a}.{fa.name}` on `{params[0]}`, the other arguments going to `{fb.name}`. Import both modules from kit; do not copy their code."
            defs.append((fname, fb.sig, doc, f"return {b}.{fb.name}({call})"))
            cases[fname] = _cases(
                partial(_combo_args, rng, fa, pa, fb, pb),
                partial(_combo_call, spaces[ia][fa.name], spaces[ib][fb.name]),
            )
        expected[f"kit.{name}"] = cases
        stubs[name] = _stub(name, f"combines kit.{a} and kit.{b}.", [(f, s, d) for f, s, d, _ in defs])
        reference[f"kit/{name}.py"] = f"from kit import {', '.join(sorted([a, b]))}\n" + "".join(
            f"\n\ndef {f}({s}):\n    {body}\n" for f, s, _, body in defs
        )
        combos.append((ia, ib))
    parts = [
        {"title": f"Write kit/{name}.py", "deps": [],
         "body": f"Implement the functions of kit/{name}.py. The docstrings are the spec, parameters included: another "
         f"module's function of the same name is not a substitute. Edit only kit/{name}.py and tests/test_{name}.py."}
        for name in mod_names[: n - 2]
    ]  # fmt: skip
    for name, (ia, ib) in zip(mod_names[n - 2 :], combos, strict=True):
        parts.append({
            "title": f"Write kit/{name}.py",
            "body": f"Implement the functions of kit/{name}.py by combining kit/{mod_names[ia]}.py and kit/{mod_names[ib]}.py "
            f"as its docstrings say. Import them; edit only kit/{name}.py and tests/test_{name}.py.",
            "deps": [ia + 1, ib + 1],
        })  # fmt: skip
    return Task(
        name="code",
        goal="Implement the modules of the kit package. Each task is one module in its own file; the docstrings "
        "are the spec. Add unittest tests for your module in tests/test_<name>.py, never in a shared file, and "
        "keep every change small.",
        files={
            "kit/__init__.py": '"""kit: small modules, one file each."""\n',
            **{f"kit/{name}.py": text for name, text in stubs.items()},
            "tests/__init__.py": "",
            "tests/test_kit.py": "import unittest\n\nimport kit\n\n\nclass ImportTest(unittest.TestCase):\n"
            "    def test_package_imports(self):\n        self.assertTrue(hasattr(kit, '__doc__'))\n\n\n"
            'if __name__ == "__main__":\n    unittest.main()\n',
            ".gitignore": "__pycache__/\n",
        },
        parts=parts,
        expected=expected,
        reference=reference,
        test_command="python3 -m unittest -q",
    )
