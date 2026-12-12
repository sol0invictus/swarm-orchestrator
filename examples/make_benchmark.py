"""Create a small benchmark for swarm studies: a Python module of unimplemented functions.

    uv run python examples/make_benchmark.py /tmp/bench --functions 12

It writes:
  <dir>/repo/         a git repo: stringkit.py (stubs with docstrings) and test_stringkit.py (one test)
  <dir>/hidden_eval.py  the hidden evaluation: prints the fraction of all functions that work (0 to 1)
  <dir>/tasks.jsonl   one task per function
  <dir>/swarm.toml    a starting config: edit the agents, then `swarm run <dir>/swarm.toml`

Agents see the stubs and one example test. They never see hidden_eval.py, which lives outside the repo.
"""

import argparse
import json
import subprocess
from pathlib import Path

# name, signature, docstring, checks as (args, expected)
FUNCTIONS = [
    ("slugify", "text: str", "Lowercase `text`, drop punctuation, and join the words with single hyphens.",
     [(("Hello, World!",), "hello-world"), (("  a  b ",), "a-b"), (("",), "")]),
    ("word_count", "text: str", "Number of whitespace-separated words in `text`.",
     [(("a b  c",), 3), (("",), 0), ((" one ",), 1)]),
    ("reverse_words", "text: str", "The words of `text` in reverse order, joined by single spaces.",
     [(("a b c",), "c b a"), (("  x  y ",), "y x"), (("",), "")]),
    ("title_case", "text: str", "Capitalize the first letter of every word and lowercase the rest; keep single spaces.",
     [(("hello wORLD",), "Hello World"), (("a",), "A"), (("",), "")]),
    ("is_palindrome", "text: str", "True if `text` reads the same both ways, ignoring case and non-alphanumerics.",
     [(("A man, a plan, a canal: Panama",), True), (("abc",), False), (("",), True)]),
    ("truncate", "text: str, width: int", "Return `text` unchanged if it fits in `width`; otherwise cut it and end with '...' so the result is exactly `width` long. Assume width >= 3.",
     [(("hello world", 8), "hello..."), (("hi", 8), "hi"), (("abcdef", 3), "...")]),
    ("camel_to_snake", "name: str", "Convert camelCase or PascalCase to snake_case.",
     [(("camelCaseName",), "camel_case_name"), (("PascalCase",), "pascal_case"), (("simple",), "simple")]),
    ("snake_to_camel", "name: str", "Convert snake_case to camelCase.",
     [(("snake_case_name",), "snakeCaseName"), (("simple",), "simple"), (("a_b",), "aB")]),
    ("count_vowels", "text: str", "Number of vowels (a, e, i, o, u) in `text`, ignoring case.",
     [(("Hello World",), 3), (("xyz",), 0), (("AEIOU",), 5)]),
    ("dedupe_words", "text: str", "Remove repeated words, keeping the first occurrence and the original order; compare case-insensitively.",
     [(("a b A c b",), "a b c"), (("x",), "x"), (("",), "")]),
    ("wrap", "text: str, width: int", "Greedy word wrap: a list of lines, each at most `width` characters; words are never split.",
     [(("aa bb cc dd", 5), ["aa bb", "cc dd"]), (("a", 5), ["a"]), (("", 5), [])]),
    ("initials", "name: str", "The uppercase first letters of each word in `name`, joined without spaces.",
     [(("ada lovelace",), "AL"), (("x",), "X"), (("",), "")]),
    ("caesar", "text: str, shift: int", "Shift letters by `shift` positions in the alphabet, wrapping around; keep case and leave other characters alone.",
     [(("abc xyz", 1), "bcd yza"), (("Hello!", 13), "Uryyb!"), (("b", -1), "a")]),
    ("longest_word", "text: str", "The longest word in `text`; the first one wins a tie; '' for empty text.",
     [(("a bbb cc",), "bbb"), (("xx yy",), "xx"), (("",), "")]),
    ("char_histogram", "text: str", "A dict mapping each non-space character of `text` to how often it appears.",
     [(("aab b",), {"a": 2, "b": 2}), (("",), {})]),
    ("strip_tags", "html: str", "Remove everything between '<' and '>' (inclusive) from `html`.",
     [(("<b>hi</b> there",), "hi there"), (("plain",), "plain"), (("<a><b>",), "")]),
]  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--functions", type=int, default=12, help=f"how many functions, up to {len(FUNCTIONS)}")
    a = ap.parse_args()
    root = Path(a.dir).resolve()
    repo = root / "repo"
    repo.mkdir(parents=True)
    funcs = FUNCTIONS[: a.functions]

    stubs = ['"""stringkit: small string helpers. Every function below still needs an implementation."""\n']
    for name, sig, doc, _ in funcs:
        stubs.append(f'\n\ndef {name}({sig}):\n    """{doc}"""\n    raise NotImplementedError\n')
    (repo / "stringkit.py").write_text("".join(stubs))
    (repo / "test_stringkit.py").write_text(
        "import unittest\n\nimport stringkit\n\n\nclass ImportTest(unittest.TestCase):\n"
        "    def test_module_imports(self):\n        self.assertTrue(hasattr(stringkit, '__doc__'))\n\n\n"
        'if __name__ == "__main__":\n    unittest.main()\n'
    )
    (repo / ".gitignore").write_text("__pycache__/\n")
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"],
                ["-c", "user.name=benchmark", "-c", "user.email=benchmark@example.invalid", "commit", "-q", "-m", "stubs"]):  # fmt: skip
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)

    checks = {name: checks for name, _, _, checks in funcs}
    (root / "hidden_eval.py").write_text(
        '"""Hidden evaluation: the fraction of functions whose checks all pass. Run from the repo root."""\n'
        "import importlib\nimport sys\n\nsys.path.insert(0, '.')\n"
        f"CHECKS = {checks!r}\n\n"
        "try:\n    mod = importlib.import_module('stringkit')\nexcept Exception:\n    print(0.0)\n    sys.exit(0)\n"
        "passed = 0\nfor name, cases in CHECKS.items():\n    try:\n"
        "        passed += all(getattr(mod, name)(*args) == want for args, want in cases)\n"
        "    except Exception:\n        pass\nprint(passed / len(CHECKS))\n"
    )
    with open(root / "tasks.jsonl", "w") as f:
        for name, sig, doc, _ in funcs:
            f.write(
                json.dumps(
                    {"title": f"Implement {name}({sig}) in stringkit.py, with unittest tests", "body": doc}
                )
                + "\n"
            )
    (root / "swarm.toml").write_text(f"""[run]
name = "bench"
repo = "repo"
goal = "Implement the functions in stringkit.py. Each task is one function. Add unittest tests for what you implement to test_stringkit.py and keep every change small."
tasks_file = "tasks.jsonl"
stop_when = "tasks_done"

[merge]
test_command = "python3 -m unittest -q"

[eval]
command = "python3 {root / "hidden_eval.py"}"

[limits]
max_turns = 12
max_parallel = 8

[[agents]]
name = "worker"
harness = "claude"   # or "codex"
model = "haiku"
count = 3
""")
    print(f"benchmark with {len(funcs)} functions in {root}")
    print(f"next: swarm run {root / 'swarm.toml'}")


if __name__ == "__main__":
    main()
