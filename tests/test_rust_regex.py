# SPDX-License-Identifier: AGPL-3.0-only
"""The regular-expression syntax subsets share (7c), checked differentially: the reference
(regex_to_python, then Python's re) and the Rust engine (its checker, then the regex crate,
through `niisa check-patterns`) must refuse the same patterns with the same message, and match
every accepted pattern against the same texts the same way.

The hand-written cases come from test_subsets.py; the random ones are built from the syntax's
pieces (literals, escapes, classes, anchors, groups, scoped and bare flags, alternation, greedy
and lazy repetition), plus random junk that mostly exercises the refusals."""

from __future__ import annotations

import json
import os
import random
import re
import subprocess

import pytest

from niisa_ref import ModelError
from test_rust_engine import binary  # noqa: F401 (fixture: builds the engine)
from niisa_ref.subsets import regex_to_python

SLOW = os.environ.get("NIISA_SLOW") == "1"

TEXTS = ["", "a", "A", "ab", "AB", "aab", "ba", "é", "É", "e", "k", "K", "K", "1", "12", "a1", "_", " ", "a b", "\n",
         "a\n", "\na", "a\nb", "ab\n", "abc", "ABC", "aaa", "bbb", "ç", "ß", "SS", ".", "-", "#", "A1_", "x", "abab", "a.b",
         "é1", "1é", "a b c", "\t", "aé", "Éa"]

ATOMS = ["a", "b", "A", "é", "É", "k", "K", "K", "1", "_", " ", ".", r"\d", r"\w", r"\s", r"\D", r"\W", r"\S", r"\.", r"\-",
         r"\#", r"\&", r"\~", r"\x41", r"é", r"\U0000004B", r"\n", r"\t", "[a-c]", "[^a]", r"[\d_]", "[é-ê]", "[]a]", r"[a\-]",
         r"[\w.]", "[^\n]", "^", "$", r"\b", r"\B", r"\A", r"\z"]
REPEATS = ["*", "+", "?", "{2}", "{1,3}", "{0,}", "*?", "+?", "??", "{2,3}?"]
GROUPS = ["(", "(?:", "(?i:", "(?-i:", "(?s:", "(?m:", "(?ms-i:"]
BARE = ["(?i)", "(?-i)", "(?s)", "(?m)", "(?-s)", "(?im)"]
JUNK = "ab()[]{}|*+?^$\\-:=!<>PkpZ0123,iUx#&~é"


def random_pattern(rng: random.Random, depth: int = 0, names: list | None = None) -> str:
    names = [] if names is None else names
    out = []
    for _ in range(rng.randint(1, 4)):
        r = rng.random()
        if r < 0.15 and depth < 3:
            opening = rng.choice(GROUPS + ["(?P<"])
            if opening == "(?P<":
                names.append(f"g{len(names)}")
                opening = f"(?P<{names[-1]}>"
            out.append(opening + random_pattern(rng, depth + 1, names) + ")")
        elif r < 0.22:
            out.append(rng.choice(BARE))
            continue
        elif r < 0.28:
            out.append("|")
            continue
        else:
            out.append(rng.choice(ATOMS))
        if rng.random() < 0.3 and out[-1] not in ("^", "$", r"\b", r"\B", r"\A", r"\z"):
            out.append(rng.choice(REPEATS))
    return "".join(out)


def junk(rng: random.Random) -> str:
    return "".join(rng.choice(JUNK) for _ in range(rng.randint(1, 8)))


def python_result(pattern: str) -> dict:
    try:
        compiled = re.compile(regex_to_python(pattern, "the test"), re.IGNORECASE)
    except ModelError as exc:
        return {"refused": exc.problem}
    return {"matches": [compiled.search(t) is not None for t in TEXTS]}


def rust_results(binary, patterns) -> list:
    lines = "".join(json.dumps({"pattern": p, "texts": TEXTS}) + "\n" for p in patterns)
    out = subprocess.run([str(binary), "check-patterns"], input=lines, capture_output=True, text=True, check=True)
    return [json.loads(line) for line in out.stdout.splitlines()]


def compare(binary, patterns):
    patterns = list(dict.fromkeys(patterns))
    differences = [(p, py, rs) for p, rs in zip(patterns, rust_results(binary, patterns)) if (py := python_result(p)) != rs]
    assert not differences, f"{len(differences)} of {len(patterns)} differ, first: {differences[0]}"
    return patterns


def test_hand_written_cases_match(binary):
    from test_subsets import test_shared_syntax_matches, test_shared_syntax_refuses
    cases = [m.args[1] for t in (test_shared_syntax_matches, test_shared_syntax_refuses) for m in t.pytestmark if m.name == "parametrize"]
    patterns = compare(binary, [case[0] for group in cases for case in group])
    assert len(patterns) > 80


@pytest.mark.parametrize("seed", [1, 2] + ([3, 4, 5] if SLOW else []))
def test_random_patterns_match(binary, seed):
    rng = random.Random(seed)
    n = 3000 if SLOW else 600
    patterns = compare(binary, [random_pattern(rng) for _ in range(n)] + [junk(rng) for _ in range(n // 3)])
    accepted = sum("matches" in python_result(p) for p in patterns)
    assert accepted > len(patterns) // 3 and len(patterns) - accepted > 50, (accepted, len(patterns))  # both sides exercised
