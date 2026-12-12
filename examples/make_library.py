"""Create a large, multi-lane task for swarm runs: a utility library of 100 unimplemented functions.

    uv run python examples/make_library.py /tmp/lib            # 100 functions, 200 tasks
    uv run python examples/make_library.py /tmp/lib --per-lane 8 --no-harden

Five lanes (text, seqs, nums, maps, fmt), one module each under `kit/`. Every function is a stub
with a docstring and one example. Tasks: one "implement" task per function and, unless
--no-harden, one "harden" task that depends on it (edge-case tests, fix what they find).

It writes:
  <dir>/repo/           the git repo agents work on
  <dir>/hidden_eval.py  hidden evaluation: fraction of functions passing all checks (0 to 1)
  <dir>/tasks.jsonl     the task list, with lanes and dependencies
  <dir>/swarm.toml      a starting config sized to the task
"""

import argparse
import json
import re
import subprocess
from collections import Counter
from math import comb, gcd, isqrt
from pathlib import Path

L = "abcdefghijklmnopqrstuvwxyz"


def _caesar(t, s):
    def sh(c):
        if c.isalpha():
            base = 65 if c.isupper() else 97
            return chr((ord(c) - base + s) % 26 + base)
        return c

    return "".join(sh(c) for c in t)


def _rle(t):
    out, i = "", 0
    while i < len(t):
        j = i
        while j < len(t) and t[j] == t[i]:
            j += 1
        out += f"{t[i]}{j - i}"
        i = j
    return out


def _flatten(x):
    return [y for i in x for y in (_flatten(i) if isinstance(i, list) else [i])]


def _runs(x):
    out = []
    for i in x:
        if out and out[-1][-1] == i:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def _roman(n):
    out = ""
    for v, s in (
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    ):
        while n >= v:
            out, n = out + s, n - v
    return out


def _unroman(t):
    v = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    return sum(-v[c] if i + 1 < len(t) and v[c] < v[t[i + 1]] else v[c] for i, c in enumerate(t))


def _factors(n):
    out, p = [], 2
    while p * p <= n:
        while n % p == 0:
            out.append(p)
            n //= p
        p += 1
    return out + ([n] if n > 1 else [])


def _to_base(n, b):
    d = "0123456789" + L
    out = ""
    while n:
        out, n = d[n % b] + out, n // b
    return out or "0"


def _collatz(n):
    k = 0
    while n != 1:
        n, k = (n // 2 if n % 2 == 0 else 3 * n + 1), k + 1
    return k


def _flat(d, pre=""):
    out = {}
    for k, v in d.items():
        out.update(_flat(v, f"{pre}{k}.") if isinstance(v, dict) and v else {f"{pre}{k}": v})
    return out


def _unflat(d):
    out = {}
    for k, v in d.items():
        cur, parts = out, k.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = v
    return out


def _get(d, path):
    for p in path.split("."):
        if not isinstance(d, dict) or p not in d:
            return None
        d = d[p]
    return d


def _leaves(d):
    return sum(_leaves(v) if isinstance(v, dict) else 1 for v in d.values())


def _wrap(t, w):
    lines, cur = [], ""
    for word in t.split():
        if cur and len(cur) + 1 + len(word) > w:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}" if cur else word
    return lines + ([cur] if cur else [])


def _bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _duration(s):
    parts = [f"{v}{u}" for v, u in ((s // 3600, "h"), (s % 3600 // 60, "m"), (s % 60, "s")) if v]
    return " ".join(parts) or "0s"


def _ordinal(n):
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _cmp_versions(a, b):
    x, y = [int(p) for p in a.split(".")], [int(p) for p in b.split(".")]
    n = max(len(x), len(y))
    x, y = x + [0] * (n - len(x)), y + [0] * (n - len(y))
    return (x > y) - (x < y)


def _ipv4(t):
    parts = t.split(".")
    return len(parts) == 4 and all(
        p.isdigit() and (p == "0" or not p.startswith("0")) and int(p) <= 255 for p in parts
    )


def _range(t):
    out = []
    for part in t.split(","):
        if part.strip():
            a, _, b = part.strip().partition("-")
            out += list(range(int(a), int(b or a) + 1))
    return out


# lane -> [(name, params, docstring, reference implementation, [argument tuples])]
SPECS = {
    "text": [
        (
            "slugify",
            "text",
            "Lowercase `text`, drop every character that is not a letter, digit or whitespace, and join the words with single hyphens.",
            lambda t: "-".join(re.sub(r"[^a-z0-9\s]", "", t.lower()).split()),
            [("Hello, World!",), ("  a  b ",), ("",)],
        ),
        (
            "reverse_words",
            "text",
            "The whitespace-separated words of `text` in reverse order, joined by single spaces.",
            lambda t: " ".join(t.split()[::-1]),
            [("a b c",), ("  x  y ",), ("",)],
        ),
        (
            "title_case",
            "text",
            "Uppercase the first character of every word and lowercase the rest; join words with single spaces.",
            lambda t: " ".join(w[:1].upper() + w[1:].lower() for w in t.split()),
            [("hello wORLD",), ("a",), ("",)],
        ),
        (
            "is_palindrome",
            "text",
            "True if `text` reads the same both ways, ignoring case and every non-alphanumeric character.",
            lambda t: (lambda s: s == s[::-1])("".join(c.lower() for c in t if c.isalnum())),
            [("A man, a plan, a canal: Panama",), ("abc",), ("",)],
        ),
        (
            "truncate",
            "text, width",
            "Return `text` unchanged if len(text) <= width; otherwise its first width-3 characters followed by '...'. Assume width >= 3.",
            lambda t, w: t if len(t) <= w else t[: w - 3] + "...",
            [("hello world", 8), ("hi", 8), ("abcdef", 3)],
        ),
        (
            "camel_to_snake",
            "name",
            "Convert camelCase or PascalCase to snake_case: an underscore before each uppercase letter except the first character, then lowercase.",
            lambda n: re.sub(r"(?<!^)(?=[A-Z])", "_", n).lower(),
            [("camelCaseName",), ("PascalCase",), ("simple",)],
        ),
        (
            "snake_to_camel",
            "name",
            "Convert snake_case to camelCase: drop underscores and uppercase the first letter of every part except the first.",
            lambda n: n.split("_")[0] + "".join(p[:1].upper() + p[1:] for p in n.split("_")[1:]),
            [("snake_case_name",), ("simple",), ("a_b",)],
        ),
        (
            "count_vowels",
            "text",
            "Number of vowels (a, e, i, o, u) in `text`, ignoring case.",
            lambda t: sum(c in "aeiou" for c in t.lower()),
            [("Hello World",), ("xyz",), ("AEIOU",)],
        ),
        (
            "caesar",
            "text, shift",
            "Shift each letter by `shift` positions in the alphabet, wrapping around; keep case; leave other characters alone.",
            _caesar,
            [("abc xyz", 1), ("Hello!", 13), ("b", -1)],
        ),
        (
            "is_anagram",
            "a, b",
            "True if `a` and `b` use the same letters the same number of times, ignoring case and non-letters.",
            lambda a, b: (
                sorted(c for c in a.lower() if c.isalpha()) == sorted(c for c in b.lower() if c.isalpha())
            ),
            [("Listen", "Silent"), ("abc", "abd"), ("a b", "ba")],
        ),
        (
            "rle_encode",
            "text",
            "Run-length encode: each run of a repeated character becomes the character followed by the run length. 'aaabcc' -> 'a3b1c2'.",
            _rle,
            [("aaabcc",), ("a",), ("",)],
        ),
        (
            "rle_decode",
            "text",
            "Inverse of rle_encode: 'a3b1c2' -> 'aaabcc'. Counts can have several digits. Characters are never digits.",
            lambda t: "".join(c * int(n) for c, n in re.findall(r"(\D)(\d+)", t)),
            [("a3b1c2",), ("x12",), ("",)],
        ),
        (
            "common_prefix",
            "a, b",
            "The longest string that both `a` and `b` start with.",
            lambda a, b: next(
                (a[:i] for i in range(min(len(a), len(b)) + 1) if a[: i + 1] != b[: i + 1]),
                a[: min(len(a), len(b))],
            ),
            [("interview", "internet"), ("abc", "xyz"), ("same", "same")],
        ),
        (
            "mask_tail",
            "text, visible",
            "Replace every character except the last `visible` ones with '*'. If visible >= len(text), return `text` unchanged.",
            lambda t, v: t if v >= len(t) else "*" * (len(t) - v) + (t[len(t) - v :] if v else ""),
            [("4111111111111111", 4), ("abc", 5), ("secret", 0)],
        ),
        (
            "initials",
            "name",
            "The uppercase first letter of each whitespace-separated word, joined without spaces.",
            lambda n: "".join(w[0].upper() for w in n.split()),
            [("ada lovelace",), ("x",), ("",)],
        ),
        (
            "longest_word",
            "text",
            "The longest whitespace-separated word; the first one wins a tie; '' for empty text.",
            lambda t: max(t.split(), key=len, default=""),
            [("a bbb cc",), ("xx yy",), ("",)],
        ),
        (
            "strip_tags",
            "html",
            "Remove every '<...>' tag: everything from a '<' to the next '>' inclusive.",
            lambda h: re.sub(r"<[^>]*>", "", h),
            [("<b>hi</b> there",), ("plain",), ("<a><b>",)],
        ),
        (
            "left_pad",
            "text, width, fill",
            "Pad `text` on the left with the single character `fill` until it is `width` long; never shorten it.",
            lambda t, w, f: t.rjust(w, f),
            [("7", 3, "0"), ("abcd", 2, "x"), ("", 2, "-")],
        ),
        (
            "remove_vowels",
            "text",
            "Remove the vowels a, e, i, o, u (either case) from `text`.",
            lambda t: "".join(c for c in t if c.lower() not in "aeiou"),
            [("Hello World",), ("AEIou",), ("xyz",)],
        ),
        (
            "swap_pairs",
            "text",
            "Swap each pair of adjacent characters: 'abcd' -> 'badc'. With an odd length the last character stays.",
            lambda t: "".join(t[i + 1] + t[i] if i + 1 < len(t) else t[i] for i in range(0, len(t), 2)),
            [("abcd",), ("abc",), ("",)],
        ),
    ],
    "seqs": [
        (
            "chunk",
            "items, size",
            "Split the list into consecutive lists of length `size`; the last one may be shorter.",
            lambda x, n: [x[i : i + n] for i in range(0, len(x), n)],
            [([1, 2, 3, 4, 5], 2), ([1], 3), ([], 2)],
        ),
        (
            "flatten",
            "nested",
            "Flatten arbitrarily nested lists into one flat list, keeping order.",
            _flatten,
            [([1, [2, [3, 4]], 5],), ([],), ([[[]]],)],
        ),
        (
            "unique",
            "items",
            "Remove duplicates, keeping the first occurrence of each value and the original order.",
            lambda x: list(dict.fromkeys(x)),
            [([3, 1, 3, 2, 1],), ([],), (["a", "a"],)],
        ),
        (
            "rotate",
            "items, k",
            "Rotate the list right by k positions (negative k rotates left); k may exceed the length. Empty list stays empty.",
            lambda x, k: x[-k % len(x) :] + x[: -k % len(x)] if x else [],
            [([1, 2, 3, 4], 1), ([1, 2, 3], -1), ([1, 2], 5), ([], 3)],
        ),
        (
            "interleave",
            "a, b",
            "Alternate elements of `a` and `b` starting with `a`; when one runs out, append the rest of the other.",
            lambda a, b: [v for p in zip(a, b) for v in p] + a[len(b) :] + b[len(a) :],
            [([1, 2, 3], ["a", "b"]), ([], [1]), ([1], [])],
        ),
        (
            "windows",
            "items, size",
            "All contiguous sublists of length `size`, in order. Empty list if size > len(items).",
            lambda x, n: [x[i : i + n] for i in range(len(x) - n + 1)],
            [([1, 2, 3, 4], 2), ([1], 2), ([1, 2, 3], 3)],
        ),
        (
            "partition",
            "items, pivot",
            "Return [less, equal, greater]: three lists of the items below, equal to and above `pivot`, each in original order.",
            lambda x, p: [[i for i in x if i < p], [i for i in x if i == p], [i for i in x if i > p]],
            [([3, 1, 4, 1, 5], 3), ([], 1), ([2, 2], 2)],
        ),
        (
            "running_sum",
            "items",
            "List of cumulative sums: element i is the sum of items[0..i].",
            lambda x: [sum(x[: i + 1]) for i in range(len(x))],
            [([1, 2, 3],), ([],), ([5, -5, 2],)],
        ),
        (
            "pairwise",
            "items",
            "List of [items[i], items[i+1]] for each adjacent pair.",
            lambda x: [[a, b] for a, b in zip(x, x[1:])],
            [([1, 2, 3],), ([1],), ([],)],
        ),
        (
            "most_common",
            "items",
            "The value that occurs most often; on a tie the one that appears first wins; None for an empty list.",
            lambda x: max(dict.fromkeys(x), key=x.count, default=None),
            [([1, 2, 2, 1, 3],), (["a"],), ([],)],
        ),
        (
            "second_largest",
            "items",
            "The second largest distinct value, or None if there are fewer than two distinct values.",
            lambda x: sorted(set(x))[-2] if len(set(x)) > 1 else None,
            [([3, 1, 4, 4],), ([7, 7],), ([],)],
        ),
        (
            "merge_sorted",
            "a, b",
            "Merge two ascending lists into one ascending list.",
            lambda a, b: sorted(a + b),
            [([1, 4, 9], [2, 3, 10]), ([], [1]), ([1, 1], [1])],
        ),
        (
            "remove_at",
            "items, index",
            "A new list without the element at `index` (0-based). If the index is out of range (or negative), return a copy unchanged.",
            lambda x, i: x[:i] + x[i + 1 :] if 0 <= i < len(x) else list(x),
            [([1, 2, 3], 1), ([1, 2], 5), ([1, 2], -1)],
        ),
        (
            "group_runs",
            "items",
            "Group consecutive equal values: [1,1,2,1] -> [[1,1],[2],[1]].",
            _runs,
            [([1, 1, 2, 1],), ([],), (["a", "a", "a"],)],
        ),
        (
            "compress",
            "items, mask",
            "Keep items[i] where mask[i] is truthy; stop at the shorter of the two lists.",
            lambda x, m: [i for i, k in zip(x, m) if k],
            [([1, 2, 3, 4], [1, 0, 1, 0]), ([1, 2], [True]), ([], [])],
        ),
        (
            "argmax",
            "items",
            "Index of the largest value; the first one on a tie; None for an empty list.",
            lambda x: x.index(max(x)) if x else None,
            [([3, 9, 2, 9],), ([1],), ([],)],
        ),
        (
            "dedupe_adjacent",
            "items",
            "Collapse runs of equal adjacent values to one: [1,1,2,2,1] -> [1,2,1].",
            lambda x: [r[0] for r in _runs(x)],
            [([1, 1, 2, 2, 1],), ([],), ([5],)],
        ),
        (
            "split_at",
            "items, index",
            "Return [items[:index], items[index:]] as two lists.",
            lambda x, i: [x[:i], x[i:]],
            [([1, 2, 3], 1), ([1, 2], 0), ([1, 2], 9)],
        ),
        (
            "transpose",
            "matrix",
            "Swap rows and columns of a rectangular list of lists. [] for an empty matrix.",
            lambda m: [list(r) for r in zip(*m)],
            [([[1, 2, 3], [4, 5, 6]],), ([[1]],), ([],)],
        ),
        (
            "differences",
            "items",
            "List of items[i+1] - items[i] for each adjacent pair.",
            lambda x: [b - a for a, b in zip(x, x[1:])],
            [([1, 4, 9, 16],), ([5],), ([],)],
        ),
    ],
    "nums": [
        (
            "is_prime",
            "n",
            "True if the integer n is a prime number. Numbers below 2 are not prime.",
            lambda n: n > 1 and all(n % d for d in range(2, isqrt(n) + 1)),
            [(97,), (1,), (91,), (2,)],
        ),
        (
            "greatest_common_divisor",
            "a, b",
            "Greatest common divisor of two non-negative integers; gcd(0, 0) is 0.",
            gcd,
            [(12, 18), (7, 0), (0, 0)],
        ),
        (
            "least_common_multiple",
            "a, b",
            "Least common multiple of two non-negative integers; 0 if either is 0.",
            lambda a, b: a * b // gcd(a, b) if a and b else 0,
            [(4, 6), (0, 5), (7, 7)],
        ),
        (
            "fibonacci",
            "n",
            "The n-th Fibonacci number with fibonacci(0) = 0 and fibonacci(1) = 1.",
            lambda n: (lambda f: f(f, n))(lambda f, k: k if k < 2 else f(f, k - 1) + f(f, k - 2)),
            [(0,), (1,), (10,), (20,)],
        ),
        (
            "digit_sum",
            "n",
            "Sum of the decimal digits of the integer n, ignoring its sign.",
            lambda n: sum(int(c) for c in str(abs(n))),
            [(1234,), (-56,), (0,)],
        ),
        (
            "to_roman",
            "n",
            "Roman numeral for an integer 1..3999, using subtractive forms (IV, IX, XL, XC, CD, CM).",
            _roman,
            [(1994,), (4,), (3999,)],
        ),
        (
            "from_roman",
            "text",
            "Integer value of a valid uppercase Roman numeral.",
            _unroman,
            [("MCMXCIV",), ("IV",), ("MMMCMXCIX",)],
        ),
        (
            "clamp",
            "value, low, high",
            "Return `value` limited to the range [low, high].",
            lambda v, lo, hi: max(lo, min(hi, v)),
            [(5, 1, 3), (-2, 0, 9), (4, 0, 9)],
        ),
        (
            "is_perfect_square",
            "n",
            "True if the integer n is the square of an integer. Negative numbers are not.",
            lambda n: n >= 0 and isqrt(n) ** 2 == n,
            [(49,), (50,), (0,), (-4,)],
        ),
        (
            "prime_factors",
            "n",
            "Prime factors of an integer n >= 2 in ascending order, with repeats: 12 -> [2, 2, 3].",
            _factors,
            [(12,), (97,), (360,)],
        ),
        (
            "to_base",
            "n, base",
            "Represent the non-negative integer n in `base` (2..36) using digits 0-9 then lowercase a-z. 0 -> '0'.",
            _to_base,
            [(255, 16), (5, 2), (0, 7), (35, 36)],
        ),
        (
            "from_base",
            "text, base",
            "Parse a non-negative number written in `base` (2..36) with digits 0-9 and letters of either case.",
            lambda t, b: int(t, b),
            [("ff", 16), ("101", 2), ("Z", 36)],
        ),
        (
            "collatz_steps",
            "n",
            "Number of steps for n >= 1 to reach 1 under: halve if even, otherwise 3n + 1.",
            _collatz,
            [(6,), (1,), (27,)],
        ),
        (
            "median",
            "items",
            "Median of a non-empty list of numbers: the middle value, or the mean of the two middle values (as a float) for an even count.",
            lambda x: (lambda s, n: s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2)(
                sorted(x), len(x)
            ),
            [([3, 1, 2],), ([4, 1, 3, 2],), ([5],)],
        ),
        (
            "is_power_of_two",
            "n",
            "True if the integer n is 1, 2, 4, 8, ... Zero and negatives are not.",
            lambda n: n > 0 and n & (n - 1) == 0,
            [(64,), (0,), (12,), (1,)],
        ),
        (
            "binomial",
            "n, k",
            "Number of ways to choose k items from n; 0 if k < 0 or k > n.",
            lambda n, k: comb(n, k) if 0 <= k <= n else 0,
            [(5, 2), (10, 0), (3, 5)],
        ),
        (
            "digital_root",
            "n",
            "Repeatedly sum the digits of the non-negative integer n until one digit remains.",
            lambda n: 0 if n == 0 else 1 + (n - 1) % 9,
            [(9875,), (0,), (9,)],
        ),
        (
            "count_divisors",
            "n",
            "Number of positive divisors of the integer n >= 1.",
            lambda n: sum(n % d == 0 for d in range(1, n + 1)),
            [(12,), (1,), (97,)],
        ),
        (
            "reverse_digits",
            "n",
            "Reverse the decimal digits of an integer, keeping its sign and dropping leading zeros: -120 -> -21.",
            lambda n: (-1 if n < 0 else 1) * int(str(abs(n))[::-1]),
            [(123,), (-120,), (0,)],
        ),
        (
            "is_leap_year",
            "year",
            "True for Gregorian leap years: divisible by 4, except centuries unless divisible by 400.",
            lambda y: y % 4 == 0 and (y % 100 != 0 or y % 400 == 0),
            [(2024,), (1900,), (2000,), (2023,)],
        ),
    ],
    "maps": [
        (
            "invert",
            "d",
            "A new dict mapping each value to its key. When values repeat, the last key wins.",
            lambda d: {v: k for k, v in d.items()},
            [({"a": 1, "b": 2},), ({"a": 1, "b": 1},), ({},)],
        ),
        (
            "merge",
            "a, b",
            "A new dict with the keys of both; values from `b` win on conflicts. Do not modify the inputs.",
            lambda a, b: {**a, **b},
            [({"x": 1, "y": 2}, {"y": 3, "z": 4}), ({}, {"a": 1}), ({"a": 1}, {})],
        ),
        (
            "deep_get",
            "d, path",
            "Follow a dot-separated `path` through nested dicts; None if any step is missing or not a dict.",
            _get,
            [({"a": {"b": {"c": 7}}}, "a.b.c"), ({"a": 1}, "a.b"), ({"a": {"b": 2}}, "x")],
        ),
        (
            "pick",
            "d, keys",
            "A new dict with only the given keys that exist in `d`, in the order of `keys`.",
            lambda d, ks: {k: d[k] for k in ks if k in d},
            [({"a": 1, "b": 2, "c": 3}, ["c", "a", "z"]), ({}, ["a"]), ({"a": 1}, [])],
        ),
        (
            "omit",
            "d, keys",
            "A new dict without the given keys, keeping the original order of the rest.",
            lambda d, ks: {k: v for k, v in d.items() if k not in ks},
            [({"a": 1, "b": 2, "c": 3}, ["b", "z"]), ({"a": 1}, ["a"]), ({}, ["a"])],
        ),
        (
            "count_values",
            "items",
            "A dict mapping each distinct item to how often it occurs, in order of first appearance.",
            lambda x: dict(Counter(x)),
            [(["a", "b", "a"],), ([],), ([1, 1, 1],)],
        ),
        (
            "group_by_length",
            "words",
            "A dict mapping each word length to the list of words of that length, both in order of first appearance.",
            lambda ws: {n: [w for w in ws if len(w) == n] for n in dict.fromkeys(len(w) for w in ws)},
            [(["aa", "b", "cc", "ddd"],), ([],), (["x"],)],
        ),
        (
            "flatten_dict",
            "d",
            "Flatten nested dicts into one level with dot-joined keys: {'a': {'b': 1}} -> {'a.b': 1}. An empty nested dict stays as a value.",
            _flat,
            [({"a": {"b": 1, "c": {"d": 2}}, "e": 3},), ({},), ({"a": {}},)],
        ),
        (
            "unflatten_dict",
            "d",
            "Inverse of flatten_dict: {'a.b': 1} -> {'a': {'b': 1}}.",
            _unflat,
            [({"a.b": 1, "a.c.d": 2, "e": 3},), ({},), ({"x": 1},)],
        ),
        (
            "changed_keys",
            "a, b",
            "Sorted list of keys whose value differs between `a` and `b`, including keys present in only one of them.",
            lambda a, b: sorted(k for k in a.keys() | b.keys() if k not in a or k not in b or a[k] != b[k]),
            [({"x": 1, "y": 2}, {"y": 3, "z": 4}), ({"a": 1}, {"a": 1}), ({}, {})],
        ),
        (
            "key_of_max",
            "d",
            "The key with the largest value; the earliest inserted wins a tie; None for an empty dict.",
            lambda d: max(d, key=d.get, default=None),
            [({"a": 3, "b": 9, "c": 9},), ({"x": 1},), ({},)],
        ),
        (
            "keys_by_value",
            "d",
            "List of keys ordered by ascending value; keys with equal values keep insertion order.",
            lambda d: sorted(d, key=d.get),
            [({"a": 3, "b": 1, "c": 2},), ({"x": 1, "y": 1},), ({},)],
        ),
        (
            "rename_key",
            "d, old, new",
            "A new dict where key `old` is renamed to `new`, keeping its position. If `old` is missing, return a copy.",
            lambda d, o, n: {(n if k == o else k): v for k, v in d.items()},
            [({"a": 1, "b": 2}, "a", "z"), ({"a": 1}, "q", "z"), ({}, "a", "b")],
        ),
        (
            "filter_values",
            "d, minimum",
            "A new dict with only the entries whose value is >= `minimum`.",
            lambda d, m: {k: v for k, v in d.items() if v >= m},
            [({"a": 1, "b": 5, "c": 3}, 3), ({"a": 1}, 9), ({}, 0)],
        ),
        (
            "common_keys",
            "a, b",
            "Sorted list of the keys present in both dicts.",
            lambda a, b: sorted(a.keys() & b.keys()),
            [({"x": 1, "y": 2}, {"y": 3, "x": 4, "z": 5}), ({"a": 1}, {"b": 1}), ({}, {})],
        ),
        (
            "zip_dict",
            "keys, values",
            "A dict pairing keys with values by position; extra keys or values are ignored.",
            lambda ks, vs: dict(zip(ks, vs)),
            [(["a", "b", "c"], [1, 2]), ([], [1]), (["x"], [9])],
        ),
        (
            "with_defaults",
            "d, defaults",
            "A new dict with the entries of `d`, plus every key of `defaults` that `d` lacks. Keys of `d` come first.",
            lambda d, df: {**d, **{k: v for k, v in df.items() if k not in d}},
            [({"a": 1}, {"a": 0, "b": 2}), ({}, {"x": 1}), ({"a": 1}, {})],
        ),
        (
            "count_leaves",
            "d",
            "Number of values in a nested dict that are not themselves dicts. An empty nested dict counts as zero.",
            _leaves,
            [({"a": 1, "b": {"c": 2, "d": {"e": 3}}},), ({},), ({"a": {}},)],
        ),
        (
            "has_path",
            "d, path",
            "True if the dot-separated `path` leads to a value through nested dicts (the value may be None).",
            lambda d, p: (lambda f: f(f, d, p.split(".")))(
                lambda f, cur, parts: (
                    not parts
                    or (isinstance(cur, dict) and parts[0] in cur and f(f, cur[parts[0]], parts[1:]))
                )
            ),
            [({"a": {"b": None}}, "a.b"), ({"a": 1}, "a.b"), ({"a": {"b": 1}}, "a")],
        ),
        (
            "top_keys",
            "d, n",
            "The n keys with the largest values, largest first; ties in alphabetical key order.",
            lambda d, n: sorted(d, key=lambda k: (-d[k], k))[:n],
            [({"b": 2, "a": 2, "c": 5, "d": 1}, 3), ({"x": 1}, 5), ({}, 2)],
        ),
    ],
    "fmt": [
        (
            "parse_pairs",
            "text",
            "Parse 'a=1;b=2' into {'a': '1', 'b': '2'}. Strip spaces around keys and values; ignore empty segments.",
            lambda t: {
                k.strip(): v.strip() for k, _, v in (p.partition("=") for p in t.split(";") if p.strip())
            },
            [("a=1;b=2",), (" x = y ; ",), ("",)],
        ),
        (
            "format_bytes",
            "n",
            "Human-readable size with 1024 steps: under 1024 -> '512 B'; otherwise one decimal and the largest of KB, MB, GB that keeps the number under 1024 (GB has no upper limit): '1.5 KB'.",
            _bytes,
            [(512,), (1536,), (1048576,), (5 * 1024**3,)],
        ),
        (
            "format_duration",
            "seconds",
            "Format whole seconds as hours, minutes and seconds, omitting zero parts: 3723 -> '1h 2m 3s'; 0 -> '0s'.",
            _duration,
            [(3723,), (60,), (0,), (3600,)],
        ),
        (
            "parse_duration",
            "text",
            "Inverse of format_duration: '1h 2m 3s' -> 3723. Parts are optional and space-separated.",
            lambda t: sum(int(p[:-1]) * {"h": 3600, "m": 60, "s": 1}[p[-1]] for p in t.split()),
            [("1h 2m 3s",), ("45s",), ("2h",)],
        ),
        (
            "split_csv_line",
            "line",
            "Split a line on commas and strip spaces around each field. An empty line gives [].",
            lambda s: [f.strip() for f in s.split(",")] if s.strip() else [],
            [("a, b ,c",), ("one",), ("",)],
        ),
        (
            "wrap",
            "text, width",
            "Greedy word wrap: a list of lines, each at most `width` characters where possible; words are never split; [] for empty text.",
            _wrap,
            [("aa bb cc dd", 5), ("a", 5), ("", 5), ("toolongword x", 4)],
        ),
        (
            "indent",
            "text, n",
            "Prefix every non-empty line of `text` with n spaces; keep empty lines empty. Lines are separated by '\\n'.",
            lambda t, n: "\n".join(" " * n + ln if ln else ln for ln in t.split("\n")),
            [("a\nb", 2), ("a\n\nb", 1), ("", 4)],
        ),
        (
            "count_nonblank_lines",
            "text",
            "Number of lines that contain something other than whitespace.",
            lambda t: sum(bool(ln.strip()) for ln in t.split("\n")),
            [("a\n\n b \n  ",), ("",), ("x",)],
        ),
        (
            "parse_bool",
            "text",
            "True for 'yes', 'true', '1' or 'on' (any case, surrounding spaces ignored); False for anything else.",
            lambda t: t.strip().lower() in ("yes", "true", "1", "on"),
            [(" Yes ",), ("off",), ("TRUE",), ("",)],
        ),
        (
            "parse_int_list",
            "text",
            "Parse '1, 2,3' into [1, 2, 3]. Spaces are allowed around numbers; empty text gives [].",
            lambda t: [int(p) for p in t.split(",") if p.strip()],
            [("1, 2,3",), ("",), (" -4 ",)],
        ),
        (
            "ordinal",
            "n",
            "English ordinal for a positive integer: 1 -> '1st', 2 -> '2nd', 3 -> '3rd', 4 -> '4th', 11 -> '11th', 21 -> '21st'.",
            _ordinal,
            [(1,), (2,), (3,), (11,), (12,), (13,), (21,), (112,)],
        ),
        (
            "pluralize",
            "n, word",
            "'<n> <word>' with an 's' appended to the word unless n is exactly 1: (1, 'cat') -> '1 cat'; (0, 'cat') -> '0 cats'.",
            lambda n, w: f"{n} {w}" + ("" if n == 1 else "s"),
            [(1, "cat"), (0, "cat"), (2, "dog")],
        ),
        (
            "parse_version",
            "text",
            "Parse a dotted version like '1.20.3' into a list of ints [1, 20, 3].",
            lambda t: [int(p) for p in t.split(".")],
            [("1.20.3",), ("7",), ("0.0.1",)],
        ),
        (
            "compare_versions",
            "a, b",
            "Compare two dotted versions numerically, treating missing parts as 0: return -1, 0 or 1.",
            _cmp_versions,
            [("1.2", "1.10"), ("1.0", "1"), ("2.0.1", "2.0")],
        ),
        (
            "is_valid_ipv4",
            "text",
            "True for four dot-separated decimal numbers 0..255 with no leading zeros (except '0' itself) and nothing else.",
            _ipv4,
            [("192.168.0.1",), ("256.1.1.1",), ("1.2.3",), ("01.2.3.4",)],
        ),
        (
            "parse_clock",
            "text",
            "Minutes since midnight for a 24-hour 'HH:MM' time: '13:05' -> 785.",
            lambda t: int(t[:2]) * 60 + int(t[3:]),
            [("13:05",), ("00:00",), ("23:59",)],
        ),
        (
            "format_clock",
            "minutes",
            "Inverse of parse_clock: 785 -> '13:05', zero-padded.",
            lambda m: f"{m // 60:02d}:{m % 60:02d}",
            [(785,), (0,), (1439,)],
        ),
        (
            "thousands",
            "n",
            "Format an integer with commas between groups of three digits; keep a minus sign: -1234567 -> '-1,234,567'.",
            lambda n: f"{n:,}",
            [(1234567,), (-1234567,), (999,), (0,)],
        ),
        (
            "extract_numbers",
            "text",
            "List of the non-negative integers that appear in `text` as runs of digits, in order.",
            lambda t: [int(n) for n in re.findall(r"\d+", t)],
            [("a1b22c333",), ("none",), ("7 and 08",)],
        ),
        (
            "expand_ranges",
            "text",
            "Expand '1-3,5' into [1, 2, 3, 5]. Parts are comma-separated single numbers or inclusive low-high ranges; empty text gives [].",
            _range,
            [("1-3,5",), ("7",), ("",), ("2-2, 4-5",)],
        ),
    ],
}

LANE_NOTES = {
    "text": "String helpers in kit/text.py.",
    "seqs": "List helpers in kit/seqs.py. Functions take and return lists, never tuples.",
    "nums": "Integer and number helpers in kit/nums.py.",
    "maps": "Dict helpers in kit/maps.py. Never modify an input dict.",
    "fmt": "Parsing and formatting helpers in kit/fmt.py.",
}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--per-lane", type=int, default=20, help="functions per lane, up to 20")
    ap.add_argument("--no-harden", action="store_true", help="only the implement tasks")
    ap.add_argument("--agents-per-lane", type=int, default=0, help="default: one agent per two tasks")
    a = ap.parse_args()
    root = Path(a.dir).resolve()
    repo = root / "repo"
    (repo / "kit").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "kit" / "__init__.py").write_text('"""kit: a small utility library."""\n')
    (repo / "tests" / "__init__.py").write_text("")
    (repo / ".gitignore").write_text("__pycache__/\n")
    checks, tasks = {}, []
    for lane, specs in SPECS.items():
        specs = specs[: a.per_lane]
        body = [f'"""kit.{lane}: {LANE_NOTES[lane]} Every function below still needs an implementation."""\n']
        for name, params, doc, impl, cases in specs:
            expected = [(args, impl(*args)) for args in cases]
            checks[f"{lane}.{name}"] = expected
            shown = ", ".join(repr(x) for x in expected[0][0])
            body.append(
                f'\n\ndef {name}({params}):\n    """{doc}\n\n    Example: {name}({shown}) == {expected[0][1]!r}\n    """\n'
                "    raise NotImplementedError\n"
            )
            tasks.append(
                {
                    "title": f"Implement kit.{lane}.{name}({params})",
                    "lane": lane,
                    "body": f"{doc} Tests go in tests/test_{lane}_{name}.py.",
                }
            )
        (repo / "kit" / f"{lane}.py").write_text("".join(body))
        (repo / "tests" / f"test_{lane}_module.py").write_text(
            f"import unittest\n\nfrom kit import {lane}\n\n\nclass ModuleTest(unittest.TestCase):\n"
            f"    def test_imports(self):\n        self.assertTrue({lane}.__doc__)\n"
        )
    if not a.no_harden:
        for i, t in enumerate(list(tasks), 1):
            name = t["title"].split("(")[0].removeprefix("Implement ")
            tasks.append({
                "title": f"Harden {name}: edge-case tests, fix what they find", "lane": t["lane"], "deps": [i],
                "body": "Read the docstring closely, add tests for edge cases (empty input, ties, bounds) to the function's test file, and fix any behavior that does not match the docstring.",
            })  # fmt: skip
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"],
                ["-c", "user.name=library", "-c", "user.email=library@example.invalid", "commit", "-q", "-m", "stubs"]):  # fmt: skip
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)

    (root / "hidden_eval.py").write_text(
        '"""Hidden evaluation: the fraction of functions whose checks all pass. Run from the repo root."""\n'
        "import importlib\nimport sys\n\nsys.path.insert(0, '.')\n"
        f"CHECKS = {checks!r}\n\n"
        "passed = 0\nfor key, cases in CHECKS.items():\n    lane, name = key.split('.')\n    try:\n"
        "        fn = getattr(importlib.import_module('kit.' + lane), name)\n"
        "        passed += all(fn(*args) == want for args, want in cases)\n"
        "    except Exception:\n        pass\nprint(passed / len(CHECKS))\n"
    )
    with open(root / "tasks.jsonl", "w") as f:
        for t in tasks:
            f.write(json.dumps(t) + "\n")
    per_lane = a.agents_per_lane or max(1, len(tasks) // len(SPECS) // 2)
    lanes = "".join(f'{lane} = "{note}"\n' for lane, note in LANE_NOTES.items())
    agents = "".join(
        f'\n[[agents]]\nname = "{lane}"\nharness = "claude"\nmodel = "haiku"\nlane = "{lane}"\ncount = {per_lane}\n'
        for lane in SPECS
    )
    (root / "swarm.toml").write_text(f"""[run]
name = "library"
repo = "repo"
goal = \"\"\"Build out the `kit` utility library. Each task is one function, described by its docstring.
Work on one task at a time, in your lane. Put the tests for a function in its own file,
tests/test_<lane>_<function>.py, so parallel work does not collide. Change only the function your
task names, and keep the docstring.\"\"\"
tasks_file = "tasks.jsonl"
stop_when = "tasks_done"
stagger_seconds = 1

[merge]
test_command = "python3 -m unittest discover -q -s tests -t ."
required_reviews = 1
batch_size = 8

[eval]
command = "python3 {root / "hidden_eval.py"}"
every_merges = 5

[notify]
policy = "mentions"

[limits]
max_turns = 12
max_claimed_tasks = 1
max_parallel = 16
max_run_minutes = 90

[lanes]
{lanes}{agents}""")
    print(
        f"library with {len(checks)} functions, {len(tasks)} tasks, {per_lane * len(SPECS)} agents in {root}"
    )
    print(f"next: swarm serve {root / 'swarm.toml'}")


if __name__ == "__main__":
    main()
