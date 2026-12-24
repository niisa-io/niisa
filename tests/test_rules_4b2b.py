# SPDX-License-Identifier: AGPL-3.0-only
"""Elements as values and the hierarchy in rules (stage plan 4b.2b): a dimension's name is the
cell's element, a quoted name an element, compared with = and <>; isleaf, level and isancestor.
In the reference and in Rust at parity, including after a structure change, which Rust handles
by recalculating the rules that read the hierarchy."""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.errors import RuleError
from test_rust_engine import binary  # noqa: F401 (a fixture)

CENTRES = ["All CC", "Sales Division", "CC1", "CC2", "CC3", "Alt Total", "Corp"]


def doc(rules, measures=("A", "B", "Out")):
    return {"format": 1, "name": "centres",
            "dimensions": [{"name": "Cost Centre",
                            "hierarchies": {"Main": ["All CC", "  Sales Division", "    CC1", "    CC2", "  CC3", "  Corp"],
                                            "Alt": ["Alt Total", "  CC2", "  CC3"]},
                            "attributes": {"Code": {"kind": "alias"}},
                            "elements": {"CC1": {"attributes": {"Code": "C-1"}}}},
                           {"name": "Measure", "elements": list(measures)}],
            "cubes": [{"name": "C", "dimensions": ["Cost Centre", "Measure"], "default_type": "fixed(2)", "rules": rules}]}


DATA = "Cost Centre,Measure,value\nCC1,A,5\nCC2,A,7\nCC3,A,1\nCorp,A,2\nCC1,B,3\nCC3,B,4\n"


def model_dir(path: Path, d) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(d))
    (path / "data" / "C.csv").write_text(DATA)
    return path


def read(api, measure, sandbox=None):
    cells = [{"Cost Centre": e, "Measure": measure} for e in CENTRES]
    return [c["value"] for c in api.read_cells("C", cells, sandbox=sandbox)["cells"]]


def api_for(tmp_path, rules, measures=("A", "B", "Out")):
    model, data = load_model_dir(model_dir(tmp_path / "m", doc(rules, measures)))
    return Api(model, data)


# ----- the reference -------------------------------------------------------------------------

@pytest.mark.parametrize("rule,expected", [
    # CENTRES: All CC, Sales Division, CC1, CC2, CC3, Alt Total, Corp
    ('[Out] = if(Cost Centre = "CC1", [A] * 2, [A])', ["20.00", "17.00", "10.00", "7.00", "1.00", "8.00", "2.00"]),
    ('[Out] = if(Cost Centre = "C-1", [A] * 2, [A])', ["20.00", "17.00", "10.00", "7.00", "1.00", "8.00", "2.00"]),  # an alias
    ('[Out] = if("CC1" <> Cost Centre, [A], 0)', ["10.00", "7.00", None, "7.00", "1.00", "8.00", "2.00"]),
    ("[Out] = if(isancestor(\"Sales Division\"), [A], [B])", ["16.00", "12.00", "5.00", "7.00", "4.00", "11.00", None]),
    ('[Out] = if(isancestor("Alt Total"), [A], 0)', ["8.00", "7.00", None, "7.00", "1.00", "8.00", None]),  # another hierarchy
    ('[Out] = if(isancestor("All CC", "CC3"), [A], 0)', ["15.00", "12.00", "5.00", "7.00", "1.00", "8.00", "2.00"]),
    ('[Out] = if(isancestor("Cost Centre:Sales Division", Cost Centre), 1, 0) * [A]', ["12.00", "12.00", "5.00", "7.00", None, "7.00", None]),
])
def test_leaf_rules(tmp_path, rule, expected):
    assert read(api_for(tmp_path, [f"rule r for leaves: {rule}"]), "Out") == expected


@pytest.mark.parametrize("rule,expected", [
    ("[Out] = level(Cost Centre)", ["2.00", "1.00", None, None, None, "1.00", None]),
    ("[Out] = 1 - isleaf(Cost Centre)", ["1.00", "1.00", None, None, None, "1.00", None]),
    ('[Out] = isancestor("All CC")', [None, "1.00", "1.00", "1.00", "1.00", None, "1.00"]),  # not itself
    ('[Out] = if(Cost Centre = "All CC", [A] / 3, [A])', ["5.00", "12.00", "5.00", "7.00", "1.00", "8.00", "2.00"]),
])
def test_rules_at_every_level(tmp_path, rule, expected):
    assert read(api_for(tmp_path, [f"rule r for all: {rule}"]), "Out") == expected


def test_explain_shows_the_names(tmp_path):
    api = api_for(tmp_path, ['rule r for leaves: [Out] = if(Cost Centre = "C-1" and isancestor("Sales Division"), [A], 0)'])
    formula = api.explain_cell("C", {"Cost Centre": "CC1", "Measure": "Out"})["formula"]
    assert formula == 'Out = if(Cost Centre = "CC1" and isancestor("Sales Division", Cost Centre), [A] 5.00, 0) = 5.00'


ERRORS = [
    ("[Out] = Cost Centre", "uses Cost Centre, an element, where a number is expected"),
    ('[Out] = Cost Centre < "CC1"', "uses Cost Centre, an element, where a number is expected"),
    ('[Out] = Cost Centre = "CX1"', "'CX1' is not an element of dimension 'Cost Centre'"),
    ('[Out] = Region = "CC1"', "names 'Region', which is not a dimension of cube 'C'"),
    ("[Out] = isleaf(3)", "gives isleaf a number; it takes an element"),
    ('[Out] = "CC1" = "CC2"', "compares two quoted names"),
    ('[Out] = isancestor("Nope")', '"Nope" is not an element of any dimension'),
    ("[Out] = Measure = Cost Centre", "compares an element of Measure with an element of Cost Centre"),
    ('[Out] = Cost Centre = 1', "compares an element of Cost Centre with a number"),
    ('[Out] = 1 = Cost Centre', "compares a number with an element"),
    ('[Out] = isancestor("Sales Division", Measure)', "asks isancestor about an element that is not in Cost Centre"),
    ('[Out] = "CC1" * 2', 'uses the name "CC1" where a number is expected'),
    ('[Out] = Cost Centre = "CC1', "with no closing"),
    ('[Out] = isancestor()', "has ')' where a number"),
    ('[Out] = isancestor("All CC", Cost Centre, Cost Centre)', "isancestor takes 1 to 2 arguments but got 3"),
]


@pytest.mark.parametrize("rule,message", ERRORS)
def test_errors(rule, message):
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc([f"rule r for leaves: {rule}"]))
    assert message in str(exc.value)


# ----- Rust against the reference ---------------------------------------------------------------

def test_rust_compiles_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    good = [r for r, _ in [
        ('[Out] = if(Cost Centre = "C-1", [A] * 2, [A])', 0), ('[Out] = level(Cost Centre) + isleaf("CC2")', 0),
        ('[Out] = isancestor("Alt Total", "CC3") + isancestor("Cost Centre:Sales Division")', 0),
        ('[Out] = ("CC1" = Cost Centre) + ("C-1" <> Cost Centre) * 2', 0)]]  # name first: kept as written
    for k, rule in enumerate(good + [r for r, _ in ERRORS]):
        d = doc([f"rule r for leaves: {rule}"])
        (tmp_path / f"c{k}").mkdir()
        assert rust(binary, d, tmp_path / f"c{k}") == python(d), rule


def _expr(rng, depth):
    if depth == 0 or rng.random() < 0.25:
        return rng.choice(["[A]", "[B]", "1", "2", "isleaf(Cost Centre)", "level(Cost Centre)", 'isancestor("Sales Division")',
                           'isancestor("Alt Total")', 'isancestor("All CC", "CC3")', 'isleaf("Corp")'])
    sub = lambda: _expr(rng, depth - 1)  # noqa: E731
    kind = rng.randrange(6)
    if kind == 0:
        return f'if(Cost Centre {rng.choice(["=", "<>", "!="])} "{rng.choice(CENTRES)}", {sub()}, {sub()})'
    if kind == 1:
        return f'if({rng.choice(["", "not "])}isancestor("{rng.choice(CENTRES)}") {rng.choice(["and", "or"])} {sub()} > 1, {sub()}, {sub()})'
    if kind == 2:
        return f"({sub()}) {rng.choice(['+', '-', '*', '/'])} ({sub()})"
    if kind == 3:
        return f"if(level(Cost Centre) {rng.choice(['=', '>', '<'])} {rng.randrange(3)}, {sub()}, {sub()})"
    if kind == 4:
        return f'("{rng.choice(CENTRES)}" = Cost Centre) * ({sub()})'
    return f"max({sub()}, {sub()})"


@pytest.mark.parametrize("seed", [1, 2])
def test_random_rules_match_in_rust_through_a_structure_change(binary, tmp_path, seed):
    """Random element rules at leaves and at every level, matched on values and explain; then a
    new total under Sales Division (apply_model_document in a sandbox): level() answers for the
    new structure in both engines, which Rust gets by recalculating rules that read it."""
    from test_rust_server import check_parity
    rng = random.Random(seed)
    n = 50
    measures = ["A", "B"] + [f"O{k}" for k in range(n)]
    rules = [f"rule r{k} for {rng.choice(['leaves', 'all'])}: [O{k}] = {_expr(rng, 3)}" for k in range(n)]
    d = doc(rules, measures)
    path = model_dir(tmp_path / "m", d)
    cells = [{"Cost Centre": e, "Measure": m} for e in CENTRES for m in measures[2:]]
    moved = copy.deepcopy(d)
    # Additions only until 8b: a new total under Sales Division raises its level and All CC's.
    moved["dimensions"][0]["hierarchies"]["Main"] = ["All CC", "  Sales Division", "    CC1", "    CC2", "    Sub", "      CC4",
                                                     "  CC3", "  Corp"]
    calls = [("read_cells", {"cube": "C", "cells": cells}),
             *[("explain_cell", {"cube": "C", "cell": c}) for c in cells[::7]],
             ("create_sandbox", {"name": "s"}),
             ("apply_model_document", {"sandbox": "s", "document": moved}),
             ("read_cells", {"sandbox": "s", "cube": "C", "cells": cells}),
             ("write_cells", {"sandbox": "s", "cube": "C", "cells": [{"cell": {"Cost Centre": "CC4", "Measure": "A"}, "value": "9"}]}),
             ("read_cells", {"sandbox": "s", "cube": "C", "cells": cells}),
             ("commit_sandbox", {"sandbox": "s"}),
             ("read_cells", {"cube": "C", "cells": cells})]
    check_parity(binary, path, calls, guard=False)
    # Not vacuous: the structure change changes some values.
    model, data = load_model_dir(path)
    api = Api(model, data)
    before = [c["value"] for c in api.read_cells("C", cells)["cells"]]
    sb = api.create_sandbox()["sandbox"]
    api.apply_model_document(sandbox=sb, document=moved)
    after = [c["value"] for c in api.read_cells("C", cells, sandbox=sb)["cells"]]
    assert sum(a != b for a, b in zip(before, after)) > 3
    assert sum(v is not None for v in before) > 50
