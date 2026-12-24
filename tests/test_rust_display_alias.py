# SPDX-License-Identifier: AGPL-3.0-only
"""display_alias (a dimension names one of its alias attributes): explain_cell's formula shows
that alias for each element that has one, in both servers; describe_model reports it; a name that
is not an alias attribute is refused by both compilers alike."""

from __future__ import annotations

import json
import subprocess

import pytest

from niisa_ref.data import load_model_dir
from niisa_ref.errors import NiisaError
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

CELL = {"Account": "Services", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Reporting Amt"}


def model(tmp_path, display):
    d = hand_built_model_dir(tmp_path / "m", attributes=True)
    doc = json.loads((d / "model.json").read_text())
    next(x for x in doc["dimensions"] if x["name"] == "Entity")["display_alias"] = display
    # A rule whose target and reference name entities, so the formula has elements to show.
    finance = next(c for c in doc["cubes"] if c["name"] == "Finance")
    finance["rules"] = ["rule mirror at leaf_only: [Reporting Amt, Entity:NZ01, Account:Services] = [Local Amt, Entity:AU01] * 2"] + finance["rules"]
    (d / "model.json").write_text(json.dumps(doc))
    return d


def test_formula_shows_the_display_alias(binary, tmp_path):
    d = model(tmp_path, "code")  # matched like names
    calls = [("describe_model", {}),
             ("explain_cell", {"cube": "Finance", "cell": {**CELL, "Entity": "AU01"}}),
             ("explain_cell", {"cube": "Finance", "cell": {**CELL, "Entity": "NZ01"}}),
             ("create_sandbox", {}),
             ("write_cells", {"sandbox": "sb1", "cube": "#_Entity", "cells": [{"cell": {"Entity": "AU01", "#_Entity_": "Code"}, "value": "AU-1"}]}),
             ("explain_cell", {"cube": "Finance", "cell": {**CELL, "Entity": "NZ01"}, "sandbox": "sb1"}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             ("explain_cell", {"cube": "Finance", "cell": {**CELL, "Entity": "NZ01"}})]
    check_parity(binary, d, calls, guard=False)
    from niisa_ref.api import Api
    api = Api(*load_model_dir(d))
    assert next(x for x in api.describe_model()["dimensions"] if x["name"] == "Entity")["display_alias"] == "Code"
    formula = api.explain_cell("Finance", {**CELL, "Entity": "NZ01"})["formula"]
    assert formula.startswith("E02, ") and "[E01, Local Amt] 500.00" in formula, formula  # NZ01's and AU01's Code


def test_unknown_display_alias_is_refused_alike(binary, tmp_path):
    d = model(tmp_path, "Region")  # a text attribute, not an alias
    with pytest.raises(NiisaError) as exc:
        load_model_dir(d)
    rust = subprocess.run([str(binary), "compile", str(d)], capture_output=True, text=True)
    assert rust.returncode == 1
    err = json.loads(rust.stderr.strip().splitlines()[-1])
    ref = exc.value.to_dict()
    assert err["problem"] == ref["problem"] and err["valid_options"] == ["Code"] == ref["valid_options"], (err, ref)
