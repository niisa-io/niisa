# SPDX-License-Identifier: AGPL-3.0-only
"""add_attribute with kind date (the user, Dec 14; a rough edge a fresh agent hit, Dec 9): the
model format had date attributes, the tool did not. Values are written as "2025-11-13" or
"13 Nov 2025" and kept as 2025-11-13; all-number forms are refused; rules read a day number. The
reference, and Rust at parity."""

from __future__ import annotations

import json
from pathlib import Path

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)


def doc():
    return {"format": 1, "name": "dates",
            "dimensions": [{"name": "Employee", "elements": {"Ann": {}, "Bob": {}}},
                           {"name": "Measure", "elements": ["Days"]}],
            "cubes": [{"name": "Staff", "dimensions": ["Employee", "Measure"], "default_type": "fixed(0)"}]}


def model_dir(path: Path) -> Path:
    (path / "data").mkdir(parents=True, exist_ok=True)
    (path / "model.json").write_text(json.dumps(doc()))
    return path


START = [{"cell": {"Employee": "Ann", "#_Employee_": "Start"}, "value": "2025-11-13"},
         {"cell": {"Employee": "Bob", "#_Employee_": "Start"}, "value": "1 Dec 2025"}]
RULE = 'rule days for leaves: [Days] = days(attr(Employee, "Start"), date("2025-12-31"))'


def test_the_reference(tmp_path):
    api = Api(*load_model_dir(model_dir(tmp_path / "m")))
    api.create_sandbox(name="s")
    api.add_attribute(sandbox="sb1", dimension="Employee", name="Start", kind="date", description="First day of employment.")
    api.write_cells(sandbox="sb1", cube="#_Employee", cells=START)
    import pytest
    with pytest.raises(Exception, match="(?i)date"):  # day and month order differ by country
        api.write_cells(sandbox="sb1", cube="#_Employee", cells=[{"cell": START[0]["cell"], "value": "11/12/2025"}])
    api.save_rule(sandbox="sb1", cube="Staff", rule=RULE)
    api.commit_sandbox(sandbox="sb1")
    emp = next(d for d in api.describe_model()["dimensions"] if d["name"] == "Employee")
    assert emp["attributes"] == [{"name": "Start", "kind": "date", "description": "First day of employment."}]
    kept = api.read_cells(cube="#_Employee", cells=[c["cell"] for c in START])["cells"]
    assert [c["value"] for c in kept] == ["2025-11-13", "2025-12-01"]
    days = api.read_cells(cube="Staff", cells=[{"Employee": e, "Measure": "Days"} for e in ("Ann", "Bob")])["cells"]
    assert [c["value"] for c in days] == ["48", "30"]


def test_rust_matches(binary, tmp_path):  # noqa: F811 (the fixture)
    from test_rust_server import check_parity
    calls = [("create_sandbox", {"name": "s"}),
             ("add_attribute", {"sandbox": "sb1", "dimension": "Employee", "name": "Start", "kind": "date", "description": "First day of employment."}),
             ("add_attribute", {"sandbox": "sb1", "dimension": "Employee", "name": "Bad", "kind": "day"}),
             ("write_cells", {"sandbox": "sb1", "cube": "#_Employee", "cells": START}),
             ("write_cells", {"sandbox": "sb1", "cube": "#_Employee", "cells": [{"cell": {"Employee": "Ann", "#_Employee_": "Start"}, "value": "11/12/2025"}]}),
             ("save_rule", {"sandbox": "sb1", "cube": "Staff", "rule": RULE}),
             ("describe_model", {"sandbox": "sb1"}),
             ("diff_sandbox", {"sandbox": "sb1"}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             ("describe_model", {}),
             ("read_cells", {"cube": "#_Employee", "cells": [c["cell"] for c in START]}),
             ("read_cells", {"cube": "Staff", "cells": [{"Employee": e, "Measure": "Days"} for e in ("Ann", "Bob")]}),
             ("explain_cell", {"cube": "Staff", "cell": {"Employee": "Ann", "Measure": "Days"}})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)
