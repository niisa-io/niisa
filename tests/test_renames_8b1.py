# SPDX-License-Identifier: AGPL-3.0-only
"""Renames (stage plan 8b.1) in the reference: an element, dimension, cube or attribute renamed in
a sandbox keeps its id and data; everything that names it follows, rule texts rewritten only
where they name it; commit and revert (the rename back) keep every value."""

from __future__ import annotations

import pytest

from test_links_4b5 import hr_data, hr_doc
from niisa_ref.api import Api, ApiError
from niisa_ref.errors import NiisaError
from niisa_ref.model import Model
from niisa_ref.renames import Renames, rename_document, rename_rule

R1 = 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary")'
R2 = ("rule x for leaves: [Payroll Measure:Gross Salary, Employee:{E1, E2}] = #_Employee![#_Employee_:Monthly Salary]"
      " * Payroll![Payroll Measure:FTE, Month:prev(Month)]")


def op(kind, old, new, dimension=None):
    return {"op": "rename", "kind": kind, "from": old, "to": new, **({"dimension": dimension} if dimension else {})}


@pytest.mark.parametrize("rule, rename, want", [
    (R1, op("element", "FTE", "Full Time Eq", "Payroll Measure"), R1.replace("[FTE]", "[Full Time Eq]")),
    (R1, op("element", "Gross Salary", "Gross", "Payroll Measure"), R1.replace("[Gross Salary]", "[Gross]")),
    (R1, op("dimension", "Employee", "Staff"), R1.replace("attr(Employee", "attr(Staff")),
    (R1, op("attribute", "Monthly Salary", "Pay", "Employee"), R1.replace('"Monthly Salary"', '"Pay"')),
    (R1, op("element", "E1", "Ann", "Employee"), R1),  # names nothing it reads
    (R2, op("element", "E1", "Ann", "Employee"), R2.replace("{E1, E2}", "{Ann, E2}")),
    (R2, op("dimension", "Employee", "Staff"), R2.replace("Employee:", "Staff:").replace("#_Employee!", "#_Staff!").replace("#_Employee_:", "#_Staff_:")),
    (R2, op("cube", "Payroll", "Pay"), R2.replace("Payroll![", "Pay![")),
    (R2, op("dimension", "Month", "Period"), R2.replace("Month:prev(Month)", "Period:prev(Period)")),
    (R2, op("attribute", "Monthly Salary", "MS", "Employee"), R2.replace("#_Employee_:Monthly Salary", "#_Employee_:MS")),
], ids=["element", "target element", "attr dimension", "attr name", "untouched", "element list", "dimension everywhere",
        "cube", "prev", "full attribute form"])
def test_rule_texts_change_only_where_they_name_it(rule, rename, want):
    assert rename_rule(rule, "Payroll", Model.from_dict(hr_doc()), rename) == want


def test_renames_translate_forward_and_back():
    r = Renames([op("dimension", "Employee", "Staff"), op("element", "E1", "Ann", "Staff"),
                 op("attribute", "Monthly Salary", "Pay", "Staff"), op("cube", "Payroll", "Pay")])
    assert (r.dimension("Employee"), r.dimension("#_Employee_"), r.cube("#_Employee"), r.cube("#_input_Payroll")) == \
        ("Staff", "#_Staff_", "#_Staff", "#_input_Pay")
    assert (r.element("Employee", "E1"), r.attribute("Employee", "Monthly Salary")) == ("Ann", "Pay")
    assert (r.element("Staff", "Ann", back=True), r.element("Staff", "E2", back=True)) == ("E1", "E2")


def test_the_document_follows():
    doc = hr_doc()
    doc["dimensions"][2]["default"] = "E1"
    doc["dimensions"][2]["subsets"] = {"First": {"picklist": {"elements": ["E1"]}, "sort": {"by": "attribute", "attribute": "Monthly Salary"}}}
    rename_document(doc, op("element", "E1", "Ann", "Employee"))
    emp = doc["dimensions"][2]
    assert emp["hierarchies"]["Employees"] == ["All Employees", "  Ann", "  E2"] and "Ann" in emp["elements"] and emp["default"] == "Ann"
    assert emp["subsets"]["First"]["picklist"]["elements"] == ["Ann"]
    rename_document(doc, op("attribute", "Monthly Salary", "Pay", "Employee"))
    assert "Pay" in emp["attributes"] and emp["elements"]["Ann"]["attributes"] == {"Pay": 8000}
    assert emp["subsets"]["First"]["sort"]["attribute"] == "Pay"
    rename_document(doc, op("dimension", "Payroll Measure", "Measure"))
    assert doc["cubes"][0]["dimensions"][-1] == "Measure"


def api():
    m = Model.from_dict(hr_doc())
    a = Api(m, hr_data(m))
    a.document = hr_doc()
    return a


CELL = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "Gross Salary"}
RENAMED = {**{k: v for k, v in CELL.items() if k != "Payroll Measure"}, "Employee": "Ann", "Measure": "Gross Salary"}


def value(a, cell, sandbox=None):
    return a.read_cells("Payroll", [cell], sandbox=sandbox)["cells"][0]["value"]


def test_data_stays_through_commit_and_revert():
    a = api()
    assert value(a, CELL) == "8000.00"
    s = a.create_sandbox("s")["sandbox"]
    a.rename("element", "E1", "Ann", dimension="Employee", sandbox=s)
    a.rename("dimension", "Payroll Measure", "Measure", sandbox=s)
    r = a.rename("attribute", "Monthly Salary", "Salary", dimension="Employee", sandbox=s)
    assert r["rules_rewritten"][0]["now"] == R1.replace('"Monthly Salary"', '"Salary"')
    assert value(a, RENAMED, s) == "8000.00" and value(a, CELL) == "8000.00"  # the base keeps its names until commit
    v = a.commit_sandbox(s)["version"]
    assert value(a, RENAMED) == "8000.00"
    with pytest.raises(NiisaError, match="Payroll Measure"):  # the old name is gone
        value(a, CELL)
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    assert [x["to"] for x in a.diff_sandbox(rv)["structure"]] == ["Monthly Salary", "Payroll Measure", "E1"]
    a.commit_sandbox(rv)
    assert value(a, CELL) == "8000.00"


@pytest.mark.parametrize("args, word", [
    (("element", "E1", "E2", "Employee"), "already names"),
    (("element", "Nope", "X", "Employee"), "no element"),
    (("element", "E1", "X", None), "needs its dimension"),
    (("dimension", "Employee", "Month", None), "already a dimension"),
    (("cube", "#_Employee", "X", None), "#_"),
    (("attribute", "Monthly Salary", "#_X", "Employee"), "#_"),
    (("cube", "Payroll", "Payroll", None), "already has that name"),
    (("hierarchy", "a", "b", None), "Cannot rename"),
])
def test_refusals(args, word):
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    kind, old, new, dim = args
    with pytest.raises(ApiError, match=word):
        a.rename(kind, old, new, dimension=dim, sandbox=s)
