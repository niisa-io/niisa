# SPDX-License-Identifier: AGPL-3.0-only
"""load_dimension columns: aliases (child / :child for element, :parent, :weight), the export's
type descriptions (total, numeric) ignored, and ignore_columns (true: no attribute columns; a list:
those left out, the rest loaded). The Rust server answers as the reference does."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity

ROWS = [{":child": "Team C", ":parent": "", ":weight": "", "type": "total", "Region": "North", "Notes": "x"},
        {":child": "E7", ":parent": "Team C", ":weight": "1", "type": "numeric", "Region": "North", "Notes": "y"},
        {":child": "E8", ":parent": "Team C", ":weight": "1", "type": "", "Region": "South", "Notes": "z"}]


def load(**a):
    return ("load_dimension", {"dimension": "Employee", "rows": ROWS, "dry_run": True, **a})


def calls():
    return [
        load(),
        load(ignore_columns=True),
        load(ignore_columns=["notes"]),
        load(ignore_columns=["Nope"]),
        load(ignore_columns="Notes"),
        load(ignore_columns=["Notes"], dry_run=False),
        ("describe_model", {"dimension": "Employee"}),
        ("search_elements", {"dimension": "Employee", "query": "E7"}),
        ("load_dimension", {"dimension": "Fresh", "rows": [{"child": "A"}, {"child": "B", "parent": "A"}], "ignore_columns": True}),
        ("describe_model", {"dimension": "Fresh"}),
        ("load_dimension", {"dimension": "Twice", "rows": [{"child": "A", "element": "B"}]}),
        ("load_dimension", {"dimension": "Typed", "rows": [{"child": "Qty", ":nodetype": "fixed(1)"}, {"child": "Note", "nodetype": "text"}]}),
        ("load_dimension", {"dimension": "Typed2", "rows": [{"child": "Qty", ":nodetype": "fixed(1)"}]}),
        ("describe_model", {"dimension": "Typed2"}),
        ("load_dimension", {"dimension": "Imported", "rows": [{"element": "Total", "nodetype": "C"}, {"element": "Sales", "parent": "Total", "nodetype": "N"},
                                                          {"element": "Note", "nodetype": "S"}]}),
        ("describe_model", {"dimension": "Imported"}),
        ("load_dimension", {"dimension": "CF", "rows": [{":child": "Total CF", "nodetype": "C", "Description": "All", "Description@de_DE": "Gesamt"},
                                                         {":child": "Ops", ":parent": "Total CF", "nodetype": "N", "Description": "Operating"}]}),
        ("read_cells", {"cube": "#_CF", "cells": [{"CF": e, "#_CF_": a} for e in ("Total CF", "Ops") for a in ("Description", "Description@de_DE")]}),
    ]


def test_reference_answers(tmp_path):
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    from niisa_ref.errors import NiisaError
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    api = Api(model, data)
    r = api.load_dimension("Employee", rows=ROWS, dry_run=True)
    assert r["elements_added"] == 3 and r["attribute_values"] == 6, r
    r = api.load_dimension("Employee", rows=ROWS, dry_run=True, ignore_columns=True)
    assert r["attribute_values"] == 0, r
    r = api.load_dimension("Employee", rows=ROWS, dry_run=True, ignore_columns=["Notes"])
    assert r["attribute_values"] == 3, r
    for bad in (["Nope"], "Notes"):
        try:
            api.load_dimension("Employee", rows=ROWS, dry_run=True, ignore_columns=bad)
            raise AssertionError(bad)
        except NiisaError:
            pass


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)
