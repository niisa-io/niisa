# SPDX-License-Identifier: AGPL-3.0-only
"""The rule function registry (stage plan 4b.1): the Rust table (`niisa functions`) matches the
reference's (niisa_ref/functions.py), every entry is documented and has cases, and every case
gives its expected value on both engines, as a rule over the inputs [A], [B] and [C] of a small
model with one Case element per case."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.functions import EXISTENCE, REGISTRY, table
from test_rust_engine import binary  # noqa: F401 (a fixture)

CASES = [(f.name, *case) for f in REGISTRY.values() for case in f.cases]
DOCS = Path(__file__).resolve().parents[1] / "docs" / "model-format.md"


def test_the_rust_table_matches_the_reference(binary):
    out = subprocess.run([str(binary), "functions"], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == json.loads(json.dumps(table()))


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_every_entry_is_complete(name):
    f = REGISTRY[name]
    assert f.existence in EXISTENCE
    assert f.summary and f.example
    if f.reads_leaves:  # rules for totals only: the leaf-rule cases cannot hold them (tests/test_leaf_functions.py)
        assert not f.cases
        return
    assert f.cases, f"{name} has no cases"
    assert any(c[2] is not None for c in f.cases) and any(c[2] is None for c in f.cases), \
        f"{name} needs a case with a value and a case where the cell is empty"
    # The docs list it in the function table, with its summary.
    row = next((line for line in DOCS.read_text().splitlines() if line.startswith(f"| `{name}` |")), None)
    assert row is not None, f"docs/model-format.md has no row for {name}"
    assert f.summary in row


def model_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    rules = []
    rows = ["Case,Measure,value"]
    for k, (_, expr, inputs, _) in enumerate(CASES):
        # Format 1 writes safe_div as '/'; the cases are written that way.
        rules.append(f"rule case{k} for leaves: [Out, Case:K{k}] = {expr}")
        rows += [f"K{k},{m},{v}" for m, v in inputs.items()]
    doc = {"format": 1, "name": "functions",
           # Under one total, so the hierarchy functions have something to test.
           "dimensions": [{"name": "Case", "hierarchies": {"All": ["All Cases"] + [f"  K{k}" for k in range(len(CASES))]}},
                          {"name": "Measure", "elements": ["A", "B", "C", "Out"]}],
           "cubes": [{"name": "Cases", "dimensions": ["Case", "Measure"], "default_type": "fixed(2)", "rules": rules}]}
    (path / "model.json").write_text(json.dumps(doc))
    (path / "data" / "Cases.csv").write_text("\n".join(rows) + "\n")
    return path


def outs():
    return [{"Case": f"K{k}", "Measure": "Out"} for k in range(len(CASES))]


def test_the_cases_hold_in_the_reference(tmp_path):
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    got = Api(model, data).read_cells("Cases", outs())["cells"]
    for (name, expr, inputs, expected), cell in zip(CASES, got):
        assert cell["value"] == expected, (name, expr, inputs, cell)


def test_the_cases_match_in_rust(binary, tmp_path):
    from test_rust_server import check_parity
    calls = [("read_cells", {"cube": "Cases", "cells": outs()}),
             *[("explain_cell", {"cube": "Cases", "cell": c}) for c in outs()]]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)


def test_a_new_function_is_one_registry_entry(tmp_path, monkeypatch):
    """The plan's acceptance test: a toy function added to the registry alone parses, evaluates,
    decides which cells exist and explains, with no other change."""
    from decimal import Decimal

    from niisa_ref import functions
    toy = functions.Function("twice_first", 2, 2, "first", lambda a: a[0] * 2, "two times a", "twice_first([A], [B])",
                             (("twice_first([A], [B])", {"A": "4"}, "8.00"), ("twice_first([A], [B])", {"B": "4"}, None)))
    monkeypatch.setitem(functions.REGISTRY, toy.name, toy)
    monkeypatch.setattr(__import__(__name__), "CASES", [(toy.name, *c) for c in toy.cases])
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    api = Api(model, data)
    got = api.read_cells("Cases", outs())["cells"]
    assert [c["value"] for c in got] == ["8.00", None]
    assert "twice_first" in json.dumps(api.explain_cell("Cases", outs()[0]))
    assert Decimal(got[0]["value"]) == 8
