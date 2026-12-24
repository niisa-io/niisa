# SPDX-License-Identifier: AGPL-3.0-only
"""Deleting cubes, dimensions and attributes (stage plan 8b) in the reference: each is hidden
and keeps its id and data, so reverting the commit brings it back as it was; a delete is
refused while something reads it."""

from __future__ import annotations

import pytest

from niisa_ref.api import Api, ApiError
from niisa_ref.errors import NiisaError, StructureError
from niisa_ref.model import Model
from test_moves_8b import doc as teams_doc

COPY = {"name": "Copy", "dimensions": ["Version", "Month", "Employee", "Cost Centre", "Payroll Measure"],
        "rules": ["rule c for leaves: [Payroll Measure:FTE] = Payroll![]"]}
BUDGET = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}


def doc():
    d = teams_doc()
    d["cubes"].append(dict(COPY))
    d["dimensions"].append({"name": "Spare", "elements": ["A", "B"]})
    return d


def api():
    m = Model.from_dict(doc())
    cube = m.cubes["Payroll"]
    a = Api(m, {"Payroll": {cube.coord(BUDGET): "1"}})
    a.document = doc()
    return a


def test_delete_a_cube_and_revert():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    with pytest.raises(StructureError, match="rule reads cube 'Payroll'"):
        a.delete_cube("Payroll", sandbox=s)
    r = a.delete_cube("Copy", sandbox=s)
    assert r["cells_kept"] == 0 and r["changes"][0] == {"op": "delete_cube", "cube": "Copy", "was": None}
    with pytest.raises(NiisaError, match="no cube 'Copy'"):  # no live rule reads a deleted cube
        a.save_rule("Payroll", sandbox=s, rule="rule x for leaves: [Version:Forecast] = Copy![]")
    r = a.delete_cube("Payroll", sandbox=s)  # nothing reads it now
    assert r["cells_kept"] == 1
    assert [c["name"] for c in a.describe_model(sandbox=s)["cubes"]] == ["#_Month", "#_Employee"]
    with pytest.raises(NiisaError, match="no cube 'Payroll'"):
        a.read_cells("Payroll", [BUDGET], sandbox=s)
    v = a.commit_sandbox(s)["version"]
    with pytest.raises(NiisaError):
        a.read_cells("Payroll", [BUDGET])
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    a.commit_sandbox(rv)
    assert a.read_cells("Payroll", [BUDGET])["cells"][0]["value"] in ("1", "1.00")
    assert a.read_cells("Copy", [BUDGET])["cells"][0]["value"] in ("1", "1.00")


def test_a_generated_cube_is_not_deleted():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    with pytest.raises(ApiError, match="generated"):
        a.delete_cube("#_Employee", sandbox=s)


def test_delete_a_dimension_and_revert():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    with pytest.raises(StructureError, match="use dimension 'Employee'"):
        a.delete_dimension("Employee", sandbox=s)
    r = a.delete_dimension("Spare", sandbox=s)
    assert r["cells_kept"] == 0
    assert "Spare" not in [d["name"] for d in a.describe_model(sandbox=s)["dimensions"]]
    with pytest.raises(NiisaError, match="no dimension 'Spare'"):
        a.search_elements("A", dimension="Spare", sandbox=s)
    with pytest.raises(NiisaError, match="unknown dimension 'Spare'"):
        a.add_cube({"name": "New", "dimensions": ["Spare", "Version"]}, sandbox=s)
    v = a.commit_sandbox(s)["version"]
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    a.commit_sandbox(rv)
    assert "Spare" in [d["name"] for d in a.describe_model()["dimensions"]]


def test_a_dimension_with_attributes_takes_them_along():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.delete_cube("Copy", sandbox=s)
    a.delete_cube("Payroll", sandbox=s)
    r = a.delete_dimension("Employee", sandbox=s)
    assert r["cells_kept"] == 3  # E1, E2 and E3's salaries
    names = [c["name"] for c in a.describe_model(sandbox=s)["cubes"]]
    assert names == ["#_Month"]
    v = a.commit_sandbox(s)["version"]
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    a.commit_sandbox(rv)
    assert a.read_cells("#_Employee", [{"Employee": "E2", "#_Employee_": "Monthly Salary"}])["cells"][0]["value"] == "6000.00"


def test_delete_an_attribute_and_revert():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    with pytest.raises(StructureError, match="rule 'gross'"):
        a.delete_attribute("Employee", "Monthly Salary", sandbox=s)
    r = a.delete_attribute("Month", "year", sandbox=s)
    assert r["cells_cleared"] == 3 and r["changes"][0]["attribute"] == "Year"
    month = next(d for d in a.describe_model(sandbox=s)["dimensions"] if d["name"] == "Month")
    assert [x["name"] for x in month["attributes"]] == ["Month"]
    with pytest.raises(NiisaError, match="no attribute 'Year'"):
        a.save_rule("Payroll", sandbox=s, rule='rule y for leaves: [Payroll Measure:FTE, Version:Forecast] = if(attr(Month, "Year") = "2026", 1, 0)')
    with pytest.raises(NiisaError):
        a.read_cells("#_Month", [{"Month": "Jul-26", "#_Month_": "Year"}], sandbox=s)
    assert a.read_cells("#_Month", [{"Month": "Jul-26", "#_Month_": "Month"}], sandbox=s)["cells"][0]["value"] == "Jul"
    v = a.commit_sandbox(s)["version"]
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    a.commit_sandbox(rv)
    assert a.read_cells("#_Month", [{"Month": "Jul-26", "#_Month_": "Year"}])["cells"][0]["value"] == "2026"
