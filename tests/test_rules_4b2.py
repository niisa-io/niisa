# SPDX-License-Identifier: AGPL-3.0-only
"""Conditions and the arithmetic that goes with them (stage plan 4b.2a): if, comparisons, and,
or, not, isempty, ifempty, round and ^, in the reference and in Rust at parity. Random
expressions, written with and without brackets, are compared between the engines on values and
on explain_cell's formula, which shows how each engine read the precedence."""

from __future__ import annotations

import copy
import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.errors import RuleError
from niisa_ref.evaluator import Evaluator
from niisa_ref.incremental import IncrementalEngine
from test_rust_engine import binary  # noqa: F401 (a fixture)

MEASURES = ["A", "B", "C", "Out"]


def model_doc(rules, n):
    return {"format": 1, "name": "conditions",
            "dimensions": [{"name": "Case", "elements": [f"K{k}" for k in range(n)]},
                           {"name": "Measure", "elements": MEASURES},
                           {"name": "Rates", "elements": ["Rate"]}],
            "cubes": [{"name": "Cases", "dimensions": ["Case", "Measure"], "default_type": "fixed(2)", "rules": rules},
                      {"name": "FX", "dimensions": ["Rates"], "default_type": "fixed(4)"}]}


def model_dir(path: Path, exprs, inputs, rate="1.5") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    rules = [f"rule r{k} for leaves: [Out, Case:K{k}] = {e}" for k, e in enumerate(exprs)]
    (path / "model.json").write_text(json.dumps(model_doc(rules, len(exprs))))
    rows = ["Case,Measure,value"] + [f"K{k},{m},{v}" for k, row in enumerate(inputs) for m, v in row.items() if v]
    (path / "data" / "Cases.csv").write_text("\n".join(rows) + "\n")
    (path / "data" / "FX.csv").write_text(f"Rates,value\nRate,{rate}\n")
    return path


def values(tmp_path, exprs, inputs):
    model, data = load_model_dir(model_dir(tmp_path, exprs, inputs))
    api = Api(model, data)
    cells = [{"Case": f"K{k}", "Measure": "Out"} for k in range(len(exprs))]
    return [c["value"] for c in api.read_cells("Cases", cells)["cells"]], api


def formula(api, k=0):
    """The expression part of explain_cell's formula ('K0, Out = <expression> = <value>')."""
    text = api.explain_cell("Cases", {"Case": f"K{k}", "Measure": "Out"})["formula"]
    return text.split(" = ", 1)[1].rsplit(" = ", 1)[0]


# ----- the reference -------------------------------------------------------------------------

@pytest.mark.parametrize("expr,inputs,expected", [
    ("not [A] > 1 and [B] = 2", {"A": "1", "B": "2"}, "1.00"),  # (not (A > 1)) and (B = 2)
    ("not [A] > 1 and [B] = 0", {"A": "1"}, None),  # and needs B: no cell where B is empty
    ("-2 ^ 2 + [A]", {"A": "10"}, "6.00"),  # -(2 ^ 2)
    ("(-2) ^ 2 + [A]", {"A": "10"}, "14.00"),
    ("2 ^ 3 ^ 2 / [A]", {"A": "512"}, "1.00"),  # 2 ^ 9
    ("[A] + 1 > 2 or [B] < 0", {"A": "1.5"}, "1.00"),
    ("if([A] > 100, [A] * 0.05, 0)", {"A": "200"}, "10.00"),
    ("if([A] > 100, [A] * 0.05, 0)", {"A": "50"}, None),
    ("if([A] > 2 or [B] > 2, 1, 2)", {"A": "3"}, "1.00"),  # no branch reads a cell: the condition's cells
    ("if([A] > 2 and [B] > 2, 1, 2)", {"A": "3"}, None),  # and needs both A and B
    ("[A] / 3 * 3 = [A]", {"A": "1"}, None),  # 50-digit: 0.999...9 is not 1
    ("[A] / 4 * 4 = [A]", {"A": "1"}, "1.00"),
    ("round([A] * 1.005, 2)", {"A": "100"}, "100.50"),
    ("round([A], -1)", {"A": "25"}, "20.00"),  # half even
    ("[A] * (1 + FX![Rate]) ^ 2", {"A": "2"}, "12.50"),
    ("[A] ^ -2", {"A": "4"}, "0.06"),
    ("0 ^ 0 * [A]", {"A": "4"}, "4.00"),
    ("[A] AND [B]", {"A": "1", "B": "2"}, "1.00"),  # keywords ignore case
    ("[A] > 0 and FX![Rate] > 1", {"A": "1"}, "1.00"),  # 'and FX' is not a cube name
    ("ifempty([A], [B]) + isempty([C])", {"B": "2"}, "3.00"),
])
def test_values(tmp_path, expr, inputs, expected):
    got, _ = values(tmp_path, [expr], [inputs])
    assert got == [expected]


def test_explain_shows_the_precedence(tmp_path):
    exprs = ["not [A] > 1 and [B] = 0", "-2 ^ 2 + [A]", "(-2) ^ 2 + [A]", "([A] + 1) * 2 > 3 or not ([B] or [C])",
             "if([A] <> 2, round([A] / 3, 1), [B] ^ 2)", "[A] != 1"]
    _, api = values(tmp_path, exprs, [{"A": "1", "B": "1", "C": "1"}] * len(exprs))
    assert [formula(api, k) for k in range(len(exprs))] == [
        "not [A] 1.00 > 1 and [B] 1.00 = 0",
        "-2 ^ 2 + [A] 1.00",
        "(-2) ^ 2 + [A] 1.00",
        "([A] 1.00 + 1) * 2 > 3 or not ([B] 1.00 or [C] 1.00)",
        "if([A] 1.00 <> 2, round([A] 1.00 / 3, 1), [B] 1.00 ^ 2)",
        "[A] 1.00 <> 1",
    ]


@pytest.mark.parametrize("expr,message", [
    ("[A] < [B] < [C]", "chains comparisons ('<' then '<')"),
    ("[A] and and [B]", "has 'and' where a number, reference or function was expected"),
    ("[A] * not [B]", "has 'not' where a number, reference or function was expected"),
    ("if([A], [B])", "if takes 3 arguments but got 2"),
    ("[A] ! [B]", "unexpected character '!'"),
    ("and([A], [B])", "has 'and' where a number, reference or function was expected"),
])
def test_errors(expr, message):
    doc = model_doc([f"rule r for leaves: [Out] = {expr}"], 1)
    with pytest.raises(RuleError, match=message.replace("(", r"\(").replace(")", r"\)")):
        Model.from_dict(copy.deepcopy(doc))


def test_a_condition_reference_drives_recalculation():
    """Writes to a cell the condition reads (not a branch) change the rule cell, incrementally."""
    doc = model_doc(["rule r for leaves: [Out] = if([A] > 1, [B], [C])"], 3)
    m = Model.from_dict(copy.deepcopy(doc))
    c = m.cube("Cases")
    cid = lambda k, meas: (k, MEASURES.index(meas))  # noqa: E731
    data = {"Cases": {cid(0, "B"): Decimal(5), cid(0, "C"): Decimal(7), cid(1, "A"): Decimal(3), cid(2, "C"): Decimal(1)}, "FX": {}}
    inc = IncrementalEngine(m, data)
    rng = random.Random(4)
    for _ in range(60):
        k, meas = rng.randrange(3), rng.choice(["A", "B", "C"])
        v = rng.choice([None, Decimal(0), Decimal(2), Decimal("0.5"), Decimal(-1)])
        inc.write("Cases", cid(k, meas), v)
        if v:
            data["Cases"][cid(k, meas)] = v
        else:
            data["Cases"].pop(cid(k, meas), None)
        fresh = Evaluator(m, copy.deepcopy(data))
        for kk in range(3):
            assert inc.value("Cases", cid(kk, "Out")) == fresh.value("Cases", cid(kk, "Out")), (kk, data)
    assert c is not None


# ----- Rust against the reference ---------------------------------------------------------------

def _atom(rng):
    return rng.choice(["[A]", "[B]", "[C]", "[A]", "[B]", "FX![Rate]", "1", "2", "0", "0.5", "3", "10"])


# Loosest first, as rules.py parses: or 1, and 2, not 3, comparison 4, + - 5, * / 6, unary minus 7, ^ 8, atom 9.
def _expr(rng, depth):
    """(text, precedence): an operand looser than its place needs is bracketed; one that is
    tight enough is bracketed only sometimes, so both engines must read precedence alike."""
    if depth == 0 or rng.random() < 0.2:
        return _atom(rng), 9
    sub = lambda: _expr(rng, depth - 1)[0]  # noqa: E731

    def op(need, strict=False):
        text, prec = _expr(rng, depth - 1)
        tight = prec > need if strict else prec >= need
        return text if tight and rng.random() < 0.6 else f"({text})"

    kind = rng.randrange(12)
    if kind == 0:
        o = rng.choice(["+", "-", "*", "/"])
        p = 5 if o in "+-" else 6
        return f"{op(p)} {o} {op(p, strict=True)}", p
    if kind == 1:
        return f"{op(4, strict=True)} {rng.choice(['=', '<>', '!=', '<', '<=', '>', '>='])} {op(4, strict=True)}", 4
    if kind == 2:
        o = rng.choice(["and", "or"])
        p = 2 if o == "and" else 1
        return f"{op(p)} {o} {op(p, strict=True)}", p
    if kind == 3:
        return f"not {op(3)}", 3
    if kind == 4:
        return f"if({sub()}, {sub()}, {sub()})", 9
    if kind == 5:
        return f"round({sub()}, {rng.choice(['0', '1', '2', '-1', '0.5', '19'])})", 9
    if kind == 6:
        base = rng.choice(["[A]", "[B]", "(1 + [A])", "FX![Rate]", "(1 + [C] / 100)", "0"])
        return f"{base} ^ {rng.choice(['0', '1', '2', '3', '-1', '-2', '0.5'])}", 8
    if kind == 7:
        return f"isempty({sub()})", 9
    if kind == 8:
        return f"ifempty({sub()}, {sub()})", 9
    if kind == 9:
        return f"{rng.choice(['min', 'max'])}({sub()}, {sub()})", 9
    if kind == 10:
        return f"-{op(7)}", 7
    return f"abs({sub()})", 9


VALUES = ["", "", "0", "1", "2", "-3", "2.5", "0.1", "7", "100", "-0.5", "3"]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_expressions_match_in_rust(binary, tmp_path, seed):
    from test_rust_server import check_parity
    rng = random.Random(seed)
    exprs = [_expr(rng, 3)[0] for _ in range(200)] + ["[A] / 3 * 3 = [A]", "round([A] / 3, 2) * 3 <> [A]", "if([A] / 7 * 7 = [A], 1, 2)"]
    inputs = [{m: rng.choice(VALUES) for m in "ABC"} for _ in exprs]
    inputs[-3:] = [{"A": "1"}] * 3
    path = model_dir(tmp_path / "m", exprs, inputs)
    cells = [{"Case": f"K{k}", "Measure": "Out"} for k in range(len(exprs))]
    writes = [{"cell": {"Case": f"K{k}", "Measure": m}, "value": rng.choice(VALUES)} for k in range(0, len(exprs), 3) for m in "AB"]
    calls = [("read_cells", {"cube": "Cases", "cells": cells}),
             *[("explain_cell", {"cube": "Cases", "cell": c}) for c in cells],
             ("create_sandbox", {"name": "w"}),
             ("write_cells", {"sandbox": "w", "cube": "Cases", "cells": writes}),
             ("read_cells", {"sandbox": "w", "cube": "Cases", "cells": cells}),
             ("write_cells", {"sandbox": "w", "cube": "FX", "cells": [{"cell": {"Rates": "Rate"}, "value": "0.25"}]}),
             ("read_cells", {"sandbox": "w", "cube": "Cases", "cells": cells}),
             ("commit_sandbox", {"sandbox": "w"}),
             ("read_cells", {"cube": "Cases", "cells": cells})]
    check_parity(binary, path, calls, guard=False)
    # Not vacuous: the reference gives a spread of values, empties included.
    model, data = load_model_dir(path)
    got = [c["value"] for c in Api(model, data).read_cells("Cases", cells)["cells"]]
    assert sum(v is None for v in got) > 20 and len({v for v in got if v is not None}) > 20


@pytest.mark.parametrize("expr", ["[A] < [B] < [C]", "[A] and and [B]", "[A] * not [B]", "[A] ! [B]", "if([A], [B])"])
def test_rust_refuses_the_same_rules(binary, tmp_path, expr):
    from test_rust_server import check_parity
    path = model_dir(tmp_path / "m", ["[A]"], [{"A": "1"}])
    calls = [("create_sandbox", {"name": "s"}),
             ("save_rule", {"sandbox": "s", "cube": "Cases", "rule": f"rule bad for leaves: [Out, Case:K0] = {expr}"})]
    check_parity(binary, path, calls, guard=False)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_rust_compiles_the_random_rules_alike(binary, tmp_path, seed):
    """niisa compile (Rust's own parser, not the Python exporter) gives the same compiled model:
    expression trees, precedence and errors."""
    from test_rust_compile import python, rust
    rng = random.Random(seed)
    exprs = [_expr(rng, 3)[0] for _ in range(200)]
    doc = model_doc([f"rule r{k} for leaves: [Out, Case:K{k}] = {e}" for k, e in enumerate(exprs)], len(exprs))
    assert rust(binary, doc, tmp_path) == python(doc)
    for k, e in enumerate(exprs[:40]):  # and each alone, so an error in one is compared too
        bad = e + rng.choice(["", " <", " and", " < 1 < 2", ")"])
        one = model_doc([f"rule r for leaves: [Out, Case:K0] = {bad}"], 1)
        (tmp_path / f"e{k}").mkdir()
        assert rust(binary, one, tmp_path / f"e{k}") == python(one), bad


def test_emptying_an_input_under_a_comparison_removes_the_cell(binary, tmp_path):
    """A comparison, not or ^ can be non-zero where its inputs are empty ([A] < 5 is 1 at A = 0),
    so when a write empties A the rule cell must go, not keep that 1."""
    from test_rust_server import check_parity
    exprs = ["[A] < 5", "[A] ^ 0", "[A] = 0", "if([A] > 1, 1, 0) + ([A] < 9)", "[A] <= [B]", "not [A] > 9 and [A] < 9"]
    path = model_dir(tmp_path / "m", exprs, [{"A": "2", "B": "3"}] * len(exprs))
    cells = [{"Case": f"K{k}", "Measure": "Out"} for k in range(len(exprs))]
    clear = [{"cell": {"Case": f"K{k}", "Measure": "A"}, "value": ""} for k in range(len(exprs))]
    calls = [("read_cells", {"cube": "Cases", "cells": cells}),
             ("create_sandbox", {"name": "s"}), ("write_cells", {"sandbox": "s", "cube": "Cases", "cells": clear}),
             ("read_cells", {"sandbox": "s", "cube": "Cases", "cells": cells}),
             ("commit_sandbox", {"sandbox": "s"}), ("read_cells", {"cube": "Cases", "cells": cells})]
    check_parity(binary, path, calls, guard=False)
    model, data = load_model_dir(path)
    api = Api(model, data)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sandbox=sb, cube="Cases", cells=clear)
    got = [c["value"] for c in api.read_cells("Cases", cells, sandbox=sb)["cells"]]
    assert got == [None, None, None, None, "1.00", None]  # [A] <= [B] still exists through B


def test_warnings_follow_the_branch_taken(binary, tmp_path):
    """rule_warnings report a division by empty only where the cell reaches it: not in the
    branch an if does not take."""
    from test_rust_server import check_parity
    exprs = ["if([A] > 5, [C] / [B], [A] - [A])", "if([A] > 0, [C] / [B], [A] - [A])"]
    path = model_dir(tmp_path / "m", exprs, [{}, {}])
    # Written in the sandbox: warnings name only cells its changes left empty.
    write = [{"cell": {"Case": f"K{k}", "Measure": m}, "value": v} for k in range(2) for m, v in (("A", "1"), ("C", "4"))]
    calls = [("create_sandbox", {"name": "s"}), ("write_cells", {"sandbox": "s", "cube": "Cases", "cells": write}),
             ("validate_sandbox", {"sandbox": "s"})]
    check_parity(binary, path, calls, guard=False)
    model, data = load_model_dir(path)
    api = Api(model, data)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sandbox=sb, cube="Cases", cells=write)
    found = api.validate_sandbox(sb).get("rule_warnings", [])
    assert [w["rule"] for w in found] == ["r1"], found
