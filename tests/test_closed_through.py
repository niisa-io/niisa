# SPDX-License-Identifier: AGPL-3.0-only
"""closed_through (Dec 8, from the second agent trial: a half-year read holding a part month made
Actuals look 22% short to four agents): a dimension names the last element whose data is
complete. set_metadata sets and clears it in a sandbox, describe_model shows it, read_slice and
read_cells add a note when what they read reaches both closed and later elements, an element
rename carries it, and an element it names cannot be deleted. Both servers alike."""

from __future__ import annotations

import json

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

CELL = {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
FILTER = {k: v for k, v in CELL.items() if k != "Account"}


def reads(sandbox=None):
    sb = {"sandbox": sandbox} if sandbox else {}
    return [
        ("read_slice", {**sb, "cube": "Finance", "rows": {"dimension": "Account", "parent": "Revenue"}, "filter": {**FILTER, "Time": "FY"}}),  # a total over both
        ("read_slice", {**sb, "cube": "Finance", "rows": {"dimension": "Time", "parent": "FY"}, "filter": {**FILTER, "Account": "Sales"}}),  # Jan and Feb as rows
        ("read_slice", {**sb, "cube": "Finance", "rows": {"dimension": "Account", "parent": "Revenue"}, "filter": {**FILTER, "Time": "Jan"}}),  # closed only
        ("read_slice", {**sb, "cube": "Finance", "rows": {"dimension": "Account", "parent": "Revenue"}, "filter": {**FILTER, "Time": "Feb"}}),  # later only
        ("read_cells", {**sb, "cube": "Finance", "cells": [{**CELL, "Time": "Jan"}, {**CELL, "Time": "Feb"}]}),  # both, one cell each
        ("read_cells", {**sb, "cube": "Finance", "cells": [{**CELL, "Time": "Jan"}]}),
        ("describe_model", {**sb}),
    ]


def test_closed_through_alike(binary, tmp_path):
    d = hand_built_model_dir(tmp_path / "m")
    calls = reads() + [
        ("create_sandbox", {}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Time", "closed_through": "jan"}),  # matched like names
        *reads("sb1"),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Time", "closed_through": "Nope"}),  # refused: no such element
        ("set_metadata", {"sandbox": "sb1", "dimension": "Time", "closed_through": 3}),  # refused: not text
        ("set_metadata", {"sandbox": "sb1", "cube": "Finance", "closed_through": "Jan"}),  # refused: a dimension's
        ("commit_sandbox", {"sandbox": "sb1"}),
        *reads(),
        ("create_sandbox", {}),
        ("delete_element", {"sandbox": "sb2", "dimension": "Time", "element": "Jan"}),  # refused: closed_through names it
        ("rename", {"sandbox": "sb2", "kind": "element", "dimension": "Time", "from": "Jan", "to": "Jan-26"}),
        ("describe_model", {"sandbox": "sb2", "dimension": "Time"}),
        ("set_metadata", {"sandbox": "sb2", "dimension": "Time", "closed_through": "FY"}),  # a total: through its last leaf
        *reads("sb2"),
        ("set_metadata", {"sandbox": "sb2", "dimension": "Time", "closed_through": ""}),  # cleared
        *reads("sb2"),
        ("describe_model", {"sandbox": "sb2", "document": True}),
        ("discard_sandbox", {"sandbox": "sb2"}),
    ]
    check_parity(binary, d, calls, guard=False)


def test_the_reference_says_what_agents_need(tmp_path):
    d = hand_built_model_dir(tmp_path / "m")
    doc = json.loads((d / "model.json").read_text())
    next(x for x in doc["dimensions"] if x["name"] == "Time")["closed_through"] = "Jan"
    (d / "model.json").write_text(json.dumps(doc))
    api = Api(*load_model_dir(d))
    desc = api.describe_model()
    assert desc["closed_through"] == {"Time": "Jan"}
    assert next(x for x in desc["dimensions"] if x["name"] == "Time")["closed_through"] == "Jan"
    assert any("closed_through" in c for c in desc["conventions"])
    both = api.read_slice("Finance", {"dimension": "Account", "parent": "Revenue"}, filter={**FILTER, "Time": "FY"})
    assert both["notes"] == ["Time is closed through Jan: this read also covers later elements (Feb), whose data may be partial or missing."]
    assert "notes" not in api.read_slice("Finance", {"dimension": "Account", "parent": "Revenue"}, filter={**FILTER, "Time": "Feb"})
    assert "notes" not in api.read_cells("Finance", [{**CELL, "Time": "Jan"}])
    assert api.read_cells("Finance", [{**CELL, "Time": "Jan"}, {**CELL, "Time": "Feb"}])["notes"] == both["notes"]
    # The compiled model keeps it, as an element id, and a model without it has none.
    from niisa_ref.export import export_api
    time = next(x for x in export_api(api.model)["dimensions"] if x["name"] == "Time")
    assert time["elements"][time["closed_through"]]["name"] == "Jan"
