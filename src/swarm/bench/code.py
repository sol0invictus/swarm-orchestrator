"""The `code` task: a small library of unimplemented functions, checked by a hidden test set."""

import random

from .tasks import Task

WORDS = [
    "alpha",
    "Brook",
    "cedar",
    "Delta",
    "ember",
    "Fjord",
    "glade",
    "Harbor",
    "iris",
    "Jolt",
    "kiln",
    "Lotus",
    "maple",
    "Nectar",
    "olive",
    "Prism",
]

# name, signature, docstring, reference implementation, dependencies (names), kind of input
SPECS = [
    ("slugify", "text", "Lowercase `text`, replace each run of non-alphanumeric characters with one hyphen, and strip hyphens from both ends.",
     'return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")', [], "text"),
    ("word_count", "text", "Number of whitespace-separated words in `text`.",
     "return len(text.split())", [], "text"),
    ("title_case", "text", "Capitalize the first letter of every whitespace-separated word, lowercase the rest, and join the words with single spaces.",
     'return " ".join(w.capitalize() for w in text.split())', [], "text"),
    ("is_palindrome", "text", "True if `text` reads the same both ways, ignoring case and anything that is not a letter or digit.",
     's = re.sub(r"[^a-z0-9]", "", text.lower())\n    return s == s[::-1]', [], "text"),
    ("truncate", "text, width", "Return `text` unchanged if it fits in `width`; otherwise cut it and end with '...' so the result is exactly `width` long. Assume width >= 3.",
     'return text if len(text) <= width else text[: width - 3] + "..."', [], "text+width"),
    ("camel_to_snake", "name", "Convert camelCase or PascalCase to snake_case.",
     'return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()', [], "camel"),
    ("count_vowels", "text", "Number of vowels (a, e, i, o, u) in `text`, ignoring case.",
     'return sum(c in "aeiou" for c in text.lower())', [], "text"),
    ("dedupe_words", "text", "Remove repeated words, keeping the first occurrence and the original order; compare case-insensitively; join with single spaces.",
     "seen, out = set(), []\n    for w in text.split():\n        if w.lower() not in seen:\n            seen.add(w.lower())\n            out.append(w)\n    return \" \".join(out)", [], "text"),
    ("wrap", "text, width", "Greedy word wrap: a list of lines, each at most `width` characters, with single spaces between words; words are never split. Assume no word is longer than `width`.",
     "lines = []\n    for w in text.split():\n        if lines and len(lines[-1]) + 1 + len(w) <= width:\n            lines[-1] += \" \" + w\n        else:\n            lines.append(w)\n    return lines", [], "text+wrapwidth"),
    ("caesar", "text, shift", "Shift letters by `shift` positions in the alphabet, wrapping around; keep case and leave other characters alone.",
     "return \"\".join(\n        chr((ord(c) - ord(\"a\" if c.islower() else \"A\") + shift) % 26 + ord(\"a\" if c.islower() else \"A\")) if c.isalpha() else c\n        for c in text\n    )", [], "text+shift"),
    ("headline", "text, width", "`title_case(text)` cut to `width` with `truncate`. Use the module's own functions. Assume width >= 3.",
     "return truncate(title_case(text), width)", ["title_case", "truncate"], "text+width"),
    ("unique_slugs", "titles", "A list with the `slugify` of each title; when a slug was already produced earlier in the list, append -2, -3 and so on, counting its occurrences. Use the module's own function.",
     "seen, out = {}, []\n    for t in titles:\n        s = slugify(t)\n        seen[s] = seen.get(s, 0) + 1\n        out.append(s if seen[s] == 1 else f\"{s}-{seen[s]}\")\n    return out", ["slugify"], "titles"),
]  # fmt: skip


def _text(rng: random.Random) -> str:
    words = [rng.choice(WORDS) for _ in range(rng.randint(1, 5))]
    return rng.choice([" ", "  ", ", ", " - ", " "]).join(words) + rng.choice(["", "!", " ", "."])


def _camel(rng: random.Random) -> str:
    name = "".join(rng.choice(WORDS).capitalize() for _ in range(rng.randint(1, 3)))
    return name if rng.random() < 0.5 else name[0].lower() + name[1:]


def _args(kind: str, rng: random.Random) -> list:
    return {
        "text": lambda: [_text(rng)],
        "text+width": lambda: [_text(rng), rng.randint(3, 14)],
        "text+wrapwidth": lambda: [" ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 9))), rng.randint(8, 16)],
        "text+shift": lambda: [_text(rng), rng.randint(-30, 30)],
        "camel": lambda: [_camel(rng)],
        "titles": lambda: [[rng.choice(WORDS[:4]) + rng.choice(["", " !"]) for _ in range(rng.randint(2, 6))]],
    }[kind]()  # fmt: skip


def _functions(namespace: dict) -> None:
    for name, sig, _, body, _, _ in SPECS:
        exec(f"def {name}({sig}):\n    {body}", namespace)  # noqa: S102 - reference code written in this file


def generate(seed: int) -> Task:
    rng = random.Random(seed)
    namespace: dict = {"re": __import__("re")}
    _functions(namespace)
    expected = {
        name: [[args, namespace[name](*args)] for args in (_args(kind, rng) for _ in range(8))]
        for name, _, _, _, _, kind in SPECS
    }
    order = {name: i + 1 for i, (name, *_) in enumerate(SPECS)}
    parts = [
        {"title": f"Implement {name}({sig}) in stringkit.py", "body": doc, "deps": [order[d] for d in deps]}
        for name, sig, doc, _, deps, _ in SPECS
    ]
    stubs = ['"""stringkit: small string helpers. Every function still needs an implementation."""\n']
    stubs += [f'\n\ndef {n}({s}):\n    """{d}"""\n    raise NotImplementedError\n' for n, s, d, *_ in SPECS]
    reference = ["import re\n\n"]
    reference += [f"\n\ndef {n}({s}):\n    {b}\n" for n, s, _, b, *_ in SPECS]
    return Task(
        name="code",
        goal="Implement the functions in stringkit.py. Each task is one function. Add unittest tests for "
        "what you implement to test_stringkit.py and keep every change small.",
        files={
            "stringkit.py": "".join(stubs),
            "test_stringkit.py": "import unittest\n\nimport stringkit\n\n\nclass ImportTest(unittest.TestCase):\n"
            "    def test_module_imports(self):\n        self.assertTrue(hasattr(stringkit, '__doc__'))\n\n\n"
            'if __name__ == "__main__":\n    unittest.main()\n',
            ".gitignore": "__pycache__/\n",
        },
        parts=parts,
        expected=expected,
        reference={"stringkit.py": "".join(reference)},
        test_command="python3 -m unittest -q",
    )
