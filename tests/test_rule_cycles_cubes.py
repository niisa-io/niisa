# SPDX-License-Identifier: AGPL-3.0-only
"""Rules of different cubes that read each other round in a circle (rules.py check_model_cycles).

Before this check, a loop between two cubes of one model compiled, and the reading cube got a
silently wrong value (cube A's q read cube B's q as empty). The check works on the cells each
rule calculates and reads, as one cube's check does: a real loop is refused naming the rules,
rules that only look circular from cube to cube are allowed, and a read along time with prev()
or next() may go round as long as every shift goes the same way along the same dimension."""

from __future__ import annotations

import copy

import pytest

from niisa_ref.errors import RuleError
from niisa_ref.model import Model
from test_rust_engine import binary  # noqa: F401 (a fixture)


def doc(rules_a, rules_b):
    return {"format": 1, "name": "loops",
            "dimensions": [{"name": "X", "hierarchies": {"H": ["T", "  a", "  b"]}},
                           {"name": "Time", "hierarchies": {"Year": ["Year", "  M1", "  M2", "  M3"]}},
                           {"name": "M", "hierarchies": {"M": ["All M", "  p", "  q"]}}],
            "cubes": [{"name": "A", "dimensions": ["X", "Time", "M"], "rules": rules_a},
                      {"name": "B", "dimensions": ["X", "Time", "M"], "rules": rules_b}]}


REFUSED = [
    # the probe: A's q reads B's q, which reads A's q
    (["rule ra for leaves: [M:q] = B![M:q] + [M:p]"], ["rule rb for leaves: [M:q] = A![M:q] * 2"], "form a cycle: A: ra -> B: rb -> A: ra"),
    # a loop through part of a target only
    (["rule ra for leaves: [X:a, M:q] = B![M:q]"], ["rule rb for leaves: [M:q] = A![X:a, M:q]"], "form a cycle"),
    # shifted one way here and the other way there
    (["rule ra for leaves: [M:q] = B![M:q, Time:prev(Time)] + [M:p]"], ["rule rb for leaves: [M:q] = A![M:q, Time:next(Time)]"],
     "read each other along more than one dimension or direction"),
]

ALLOWED = [
    (["rule ra for leaves: [M:q] = B![M:q] + [M:p]"], ["rule rb for leaves: [M:q] = A![M:p] * 2"]),            # B reads A's inputs
    (["rule ra for leaves: [X:a, M:q] = B![M:q]"], ["rule rb for leaves: [X:b, M:q] = A![X:a, M:q]"]),       # different cells
    (["rule ra for leaves: [M:q] = B![M:q, Time:prev(Time)] + [M:p]"], ["rule rb for leaves: [M:q] = A![M:q]"]),  # a roll-forward across cubes
    (["rule ra for totals: [M:q] = B![M:q]"], ["rule rb for leaves: [M:q] = A![M:q, X:a]"]),                 # leaves read, totals calculated
]


@pytest.mark.parametrize("rules_a,rules_b,message", REFUSED)
def test_loops_between_cubes_are_refused(rules_a, rules_b, message):
    with pytest.raises(RuleError, match=message.replace("(", r"\(").replace(")", r"\)")):
        Model.from_dict(doc(rules_a, rules_b))


def test_a_rule_reading_a_total_of_its_own_cells_is_explained():
    """The FX translation reserve written as a balancing figure: FCTR reads Equity, which holds it."""
    d = {"format": 1, "name": "bs", "dimensions": [
            {"name": "Currency", "elements": ["Local", "AUD"]},
            {"name": "BS Account", "hierarchies": {"BS": ["Check", "  Net Assets", "    Cash", "  -Equity", "    Share Capital", "    FCTR"]}}],
         "cubes": [{"name": "BS", "dimensions": ["Currency", "BS Account"],
                    "rules": ["rule fctr for leaves: [Currency:AUD, BS Account:FCTR] = [BS Account:Net Assets] - [BS Account:Equity] + [BS Account:FCTR]"]}]}
    with pytest.raises(RuleError) as exc:
        Model.from_dict(d)
    assert exc.value.problem == ("Rules in cube 'BS' form a cycle: fctr -> fctr. 'fctr' reads [BS Account:Equity], which includes cells it calculates "
                                 "itself (BS: Currency:AUD, BS Account:FCTR); Equity is a total that includes FCTR.")
    assert exc.value.suggestion.startswith("To fix it: (1) read the other parts of Equity instead (Share Capital), or a total in another hierarchy "
                                           "that leaves FCTR out; (2) narrow the rule's target")


def test_rust_explains_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    d = {"format": 1, "name": "bs", "dimensions": [
            {"name": "Currency", "elements": ["Local", "AUD"]},
            {"name": "BS Account", "hierarchies": {"BS": ["Check", "  Net Assets", "    Cash", "  -Equity", "    Share Capital", "    FCTR"]}}],
         "cubes": [{"name": "BS", "dimensions": ["Currency", "BS Account"],
                    "rules": ["rule fctr for leaves: [Currency:AUD, BS Account:FCTR] = [BS Account:Check] + [BS Account:FCTR]"]}]}
    assert rust(binary, copy.deepcopy(d), tmp_path) == python(d)


@pytest.mark.parametrize("rules_a,rules_b", ALLOWED)
def test_near_loops_are_allowed(rules_a, rules_b):
    Model.from_dict(doc(rules_a, rules_b))


def test_rust_compiles_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    for k, (a, b, *_) in enumerate(REFUSED + ALLOWED):
        d = doc(a, b)
        (tmp_path / f"v{k}").mkdir()
        assert rust(binary, copy.deepcopy(d), tmp_path / f"v{k}") == python(d), (a, b)
