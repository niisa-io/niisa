# SPDX-License-Identifier: AGPL-3.0-only
"""Dimensions as weighted graphs: several parents per element (across
hierarchies and within one, at different levels), several roots, exact fractional weights,
a named default element, and the errors for what stays invalid (cycles, a child listed twice
under one parent, an element given two different sets of children)."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

import pytest

from conftest import build, cell, model_doc
from niisa_ref import Model, ModelError, RuleError
from niisa_ref.api import Api, ApiError
from niisa_ref.model import parse_weight, weight_text


def graph_doc(default=None):
    doc = model_doc()
    time = {
        "name": "Time",
        "hierarchies": {
            # Jan sits under H1, under Feb YTD and straight under FY (weight 0): three parents in one hierarchy.
            "Calendar": ["FY", "  H1", "    Jan", "    Feb", "  ~Feb YTD", "    Jan", "    Feb", "  ~Jan"],
        },
        # A second root defined directly, with fractional weights in both notations.
        "consolidations": {"Avg": [["Jan", "1/2"], ["Feb", 0.5]]},
    }
    if default:
        time["default"] = default
    doc["dimensions"][3] = time
    # A consolidated element shared by two hierarchies (its children given once).
    doc["dimensions"][2]["hierarchies"]["Other"] = ["Everything", "  Back Office", "  Sales Dept"]
    return doc


def api_for(doc):
    model, ev = build(doc)
    return Api(model, {c: dict(ev.states[c].inputs) for c in model.cubes})


def read(api, sandbox=None, **kw):
    c = {"Measure": "Local Amt", **{k.capitalize() if k != "ccy" else "Currency": v for k, v in kw.items()}}
    out = api.read_cells("Finance", [c], sandbox=sandbox)["cells"][0]["value"]
    return None if out is None else Decimal(out)


def test_weights_parse_exactly():
    assert parse_weight("1/24", "x") == Fraction(1, 24)
    assert parse_weight(0.001, "x") == Fraction(1, 1000)
    assert parse_weight("-1", "x") == -1 and isinstance(parse_weight("2/2", "x"), int)
    assert weight_text(Fraction(1, 2)) == "0.5" and weight_text(Fraction(1, 24)) == "1/24" and weight_text(-1) == -1
    with pytest.raises(ModelError):
        parse_weight("abc", "x")


def test_structure():
    model = Model.from_dict(graph_doc())
    time = model.dimensions["Time"]
    jan = time.resolve("Jan")
    assert [time.elements[p].name for p, _ in jan.parents] == ["FY", "H1", "Feb YTD", "Avg"]
    assert [time.elements[r].name for r in time.roots] == ["FY", "Avg"]
    assert time.leaves_under(time.resolve("FY").id) == {jan.id: 1, time.resolve("Feb").id: 1}
    assert time.leaves_under(time.resolve("Avg").id) == {jan.id: Fraction(1, 2), time.resolve("Feb").id: Fraction(1, 2)}
    dept = model.dimensions["Department"]
    back = dept.resolve("Back Office")
    assert [dept.elements[p].name for p, _ in back.parents] == ["All Functions", "Everything"]
    assert dept.leaves_under(dept.resolve("Everything").id).keys() == {dept.resolve(n).id for n in ("Ops", "Corporate", "Sales Dept")}


def test_values_with_shared_elements_and_fractional_weights():
    model, ev = build(graph_doc())
    names = dict(account="Sales", dept="Sales Dept", measure="Local Amt")
    assert ev.read("Finance", cell(entity="AU01", ccy="AUD", month="FY", **names)) == Decimal("3000.00")
    assert ev.read("Finance", cell(entity="AU01", ccy="AUD", month="Feb YTD", **names)) == Decimal("3000.00")
    assert ev.read("Finance", cell(entity="AU01", ccy="AUD", month="Avg", **names)) == Decimal("1500.00")
    # 1000.33 / 2 = 500.165: exact, then rounded half-even at the cell's 2 places.
    assert ev.read("Finance", cell(entity="NZ01", ccy="NZD", month="Avg", **names)) == Decimal("500.16")
    # Rounded once, at the total: 1500 + 500.165 = 2000.165 -> 2000.16 (not 1500.00 + 500.16 + rounding drift).
    assert ev.read("Finance", cell(entity="Group", ccy="All Currencies", month="Avg", **names)) == Decimal("2000.16")
    # Shared consolidated element: Everything = Back Office (Ops, Corporate) + Sales Dept.
    assert ev.read("Finance", cell(month="Jan", dept="Everything", account="Salaries", measure="Local Amt",
                                   entity="AU01", ccy="AUD")) == Decimal("300.00")


def test_api_agrees_after_writes():
    api = api_for(graph_doc())
    base = dict(entity="NZ01", account="Sales", department="Sales Dept", ccy="NZD")
    assert read(api, time="Avg", **base) == Decimal("500.16")
    sb = api.create_sandbox("t")["sandbox"]
    api.write_cells(cube="Finance", cells=[{"cell": {"Entity": "NZ01", "Account": "Sales", "Department": "Sales Dept", "Time": "Feb",
                                          "Currency": "NZD", "Measure": "Local Amt"}, "value": "0.01"}], sandbox=sb)
    assert read(api, sandbox=sb, time="Avg", **base) == Decimal("500.17")  # 500.17 exactly
    assert read(api, sandbox=sb, time="Feb YTD", **base) == Decimal("1000.34")
    assert read(api, sandbox=sb, time="FY", **base) == Decimal("1000.34")


def test_api_describes_graph():
    api = api_for(graph_doc())
    dims = {d["name"]: d for d in api.describe_model()["dimensions"]}
    outline = dims["Time"]["outline"]
    assert outline["Calendar"][-1] == "  ~Jan" and outline["Avg"] == ["Avg", "  *0.5 Jan", "  *0.5 Feb"]
    assert dims["Time"]["default"] == "FY" and dims["Time"]["roots"] == 2
    match = api.search_elements("Jan", dimension="Time")["matches"][0]
    assert match["parents"] == ["FY", "H1", "Feb YTD", "Avg"]
    rows = api.drill_through("Finance", {"Entity": "NZ01", "Account": "Sales", "Department": "Sales Dept", "Time": "Avg",
                                         "Currency": "NZD", "Measure": "Local Amt"})["rows"]
    assert rows[0]["weight"] == "0.5"


def test_default_element():
    api = api_for(graph_doc(default="Avg"))
    assert read(api, entity="NZ01", account="Sales", department="Sales Dept", ccy="NZD") == Decimal("500.16")


def test_spread_onto_fractional_total_is_refused():
    api = api_for(graph_doc())
    sb = api.create_sandbox("t")["sandbox"]
    target = {"Entity": "AU01", "Account": "Sales", "Department": "Sales Dept", "Currency": "AUD", "Measure": "Local Amt"}
    with pytest.raises(ApiError) as info:
        api.write_cells(cube="Finance", cells=[{"cell": {**target, "Time": "Avg"}, "value": "10"}], sandbox=sb, spread="equal")
    assert "weights other than 1 and -1" in info.value.problem
    out = api.write_cells(cube="Finance", cells=[{"cell": {**target, "Time": "Feb YTD"}, "value": "10"}], sandbox=sb, spread="equal")
    assert read(api, sandbox=sb, entity="AU01", account="Sales", department="Sales Dept", ccy="AUD", time="Jan") == Decimal("5.00")
    assert out


@pytest.mark.parametrize("change, fragment", [
    (lambda d: d["dimensions"][4].update(consolidations={"A": ["B"], "B": ["A"]}), "cycle"),
    (lambda d: d["dimensions"][4].update(consolidations={"A": ["Actual", ["Actual", 2]]}), "listed twice"),
    (lambda d: d["dimensions"][2]["hierarchies"].update(Other=["Everything", "  Back Office", "    Ops"]), "different children"),
    (lambda d: d["dimensions"][4].update(consolidations={"A": [["Actual", "x"]]}), "not a number"),
    (lambda d: d["dimensions"][4].update(default="Nope"), "not an element"),
])
def test_invalid_graphs(change, fragment):
    doc = graph_doc()
    change(doc)
    with pytest.raises(ModelError) as info:
        Model.from_dict(doc)
    assert fragment in info.value.problem


def test_totals_only_rule():
    """A totals_only rule (for totals) calculates cells with a consolidated element; the target's
    leaves keep their inputs and can still be written."""
    doc = model_doc()
    doc["cubes"][0]["rules"] = doc["cubes"][0]["rules"] + [
        "rule hc_total at totals_only: [Headcount, Local Amt] = [Sales, Local Amt] * 0.01"]
    model, ev = build(doc)
    names = dict(entity="AU01", account="Headcount", ccy="AUD", measure="Local Amt")
    assert ev.read("Finance", cell(dept="Ops", **names)) == Decimal("1.0")  # the leaf input stays
    assert ev.read("Finance", cell(dept="All Departments", **names)) == Decimal("10.0")  # Sales 1000 x 0.01
    api = api_for(doc)
    sb = api.create_sandbox("t")["sandbox"]
    api.write_cells(cube="Finance", cells=[{"cell": {"Entity": "AU01", "Account": "Headcount", "Department": "Corporate", "Time": "Jan",
                                                     "Currency": "AUD", "Measure": "Local Amt"}, "value": "3"},
                                           {"cell": {"Entity": "AU01", "Account": "Sales", "Department": "Sales Dept", "Time": "Jan",
                                                     "Currency": "AUD", "Measure": "Local Amt"}, "value": "2000"}], sandbox=sb)
    assert read(api, sandbox=sb, entity="AU01", account="Headcount", department="Corporate", ccy="AUD", time="Jan") == Decimal("3.0")
    assert read(api, sandbox=sb, entity="AU01", account="Headcount", department="All Departments", ccy="AUD", time="Jan") == Decimal("20.0")
    with pytest.raises(RuleError) as info:
        bad = model_doc()
        bad["cubes"][0]["rules"] = ["rule x at totals: [Headcount] = 1"]
        Model.from_dict(bad)
    assert "totals_only" in info.value.valid_options
