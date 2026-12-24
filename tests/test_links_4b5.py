# SPDX-License-Identifier: AGPL-3.0-only
"""Links between models (stage plan 4b.5), on the user's example: HR's Payroll Gross Salary feeds
Gearshop's P_L account Wages and salaries. HR's Version is Gearshop's Versions; HR's one Month (Jul-26)
is Gearshop's Years 2026 and Months Jul, through HR's attributes; HR's Employee and Cost Centre are
summed; salaries land on Gearshop's 'No Client'. Gross Salary is itself an HR rule."""

from __future__ import annotations

import json

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.errors import DataError, ModelError
from niisa_ref.mcp_server import Server

MONTHS = [("Jul-26", "2026", "Jul"), ("Aug-26", "2026", "Aug"), ("Jan-27", "2027", "Jan")]


def hr_doc():
    return {"format": 1, "name": "HR",
            "dimensions": [
                {"name": "Version", "elements": ["Actual", "Budget", "Forecast"]},
                {"name": "Month", "hierarchies": {"Calendar": ["FY27"] + [f"  {m}" for m, _, _ in MONTHS]},
                 "attributes": {"Year": {"kind": "text"}, "Month": {"kind": "text"}},
                 "elements": {m: {"attributes": {"Year": y, "Month": n}} for m, y, n in MONTHS}},
                {"name": "Employee", "hierarchies": {"Employees": ["All Employees", "  E1", "  E2"]},
                 "attributes": {"Monthly Salary": {"kind": "numeric", "type": "fixed(2)"}},
                 "elements": {"E1": {"attributes": {"Monthly Salary": 8000}}, "E2": {"attributes": {"Monthly Salary": 6000}}}},
                {"name": "Cost Centre", "hierarchies": {"Cost Centres": ["All Cost Centres", "  CC1", "  CC2"]}},
                {"name": "Payroll Measure", "elements": ["FTE", "Gross Salary"]}],
            "cubes": [{"name": "Payroll", "dimensions": ["Version", "Month", "Employee", "Cost Centre", "Payroll Measure"],
                       "rules": ['rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary")']}]}


def gearshop_doc(links=None, rules=None):
    return {"format": 1, "name": "Gearshop",
            "dimensions": [
                {"name": "Versions", "elements": ["Actual", "Budget", "Bud. rev."]},
                {"name": "Years", "hierarchies": {"Years": ["All Years", "  2026", "  2027"]}},
                {"name": "Months", "hierarchies": {"Year": ["Total Year", "  Jan", "  Jul", "  Aug"]}},
                {"name": "Client", "hierarchies": {"Clients": ["All Clients", "  10 Best Bike Seller AG", "  No Client"]}},
                {"name": "Profit_Loss", "hierarchies": {"P&L": ["Net income", "  Revenue", "  -Wages and salaries"]}}],
            "cubes": [{"name": "P_L", "dimensions": ["Versions", "Years", "Months", "Client", "Profit_Loss"],
                       "rules": rules if rules is not None else ["rule wages for leaves: [Wages and salaries, Client:No Client] = Payroll Link![]"]}],
            "links": links if links is not None else [
                {"name": "Payroll Link", "model": "HR", "cube": "Payroll", "pins": {"Payroll Measure": "Gross Salary"},
                 "map": {"Versions": "Version", "Years": {"dimension": "Month", "attribute": "Year"},
                         "Months": {"dimension": "Month", "attribute": "Month"}}}]}


def hr_data(model):
    cube = model.cubes["Payroll"]
    names = [("Budget", "Jul-26", "E1", "CC1"), ("Budget", "Jul-26", "E2", "CC2"), ("Budget", "Aug-26", "E1", "CC1"),
             ("Actual", "Jan-27", "E2", "CC1"), ("Forecast", "Jul-26", "E1", "CC1")]
    return {"Payroll": {cube.coord({"Version": v, "Month": m, "Employee": e, "Cost Centre": c, "Payroll Measure": "FTE"}): f
                        for (v, m, e, c), f in zip(names, ["1", "0.5", "1", "1", "1"])}}


def server(gearshop=None):
    hr = Model.from_dict(hr_doc())
    return Server(models={"HR": Api(hr, hr_data(hr)), "Gearshop": Api(Model.from_dict(gearshop or gearshop_doc()), {})})


def call(s, tool, **args):
    out = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    return json.loads(out["result"]["content"][0]["text"]), out["result"]["isError"]


def wages(s, sandbox=None, version="Budget", client="No Client"):
    cells = [{"Versions": version, "Years": y, "Months": m, "Client": client, "Profit_Loss": "Wages and salaries"}
             for y, m in [("2026", "Jul"), ("2026", "Aug"), ("2027", "Jan"), ("2026", "Total Year"), ("All Years", "Total Year")]]
    args = {"model": "Gearshop", "cube": "P_L", "cells": cells, **({"sandbox": sandbox} if sandbox else {})}
    return [c["value"] for c in call(s, "read_cells", **args)[0]["cells"]]


def test_gross_salary_lands_on_wages_and_salaries():
    s = server()
    # Budget Jul-26: E1 1 FTE x 8000 + E2 0.5 x 6000; Aug-26: 8000; summed over employees and cost centres
    assert wages(s) == ["11000.00", "8000.00", None, "19000.00", "19000.00"]
    assert wages(s, version="Actual") == [None, None, "6000.00", None, "6000.00"]
    # Forecast has no Gearshop element, so it is not read; other clients get nothing
    assert wages(s, client="10 Best Bike Seller AG") == [None] * 5
    net = call(s, "read_cells", model="Gearshop", cube="P_L", cells=[{"Versions": "Budget", "Years": "All Years", "Months": "Total Year",
                                                                    "Client": "All Clients", "Profit_Loss": "Net income"}])[0]
    assert net["cells"][0]["value"] == "-19000.00"


def test_a_commit_in_hr_moves_gearshop():
    s = server()
    sb, _ = call(s, "create_sandbox", model="Gearshop")
    out, err = call(s, "write_cells", model="HR", cube="Payroll", cells=[
        {"cell": {"Version": "Budget", "Month": "Jul-26", "Employee": "E2", "Cost Centre": "CC2", "Payroll Measure": "FTE"}, "value": "1"}])
    assert not err, out
    assert wages(s)[0] == "14000.00"
    # Gearshop's open sandbox keeps the base it branched from, until it is refreshed
    assert wages(s, sb["sandbox"])[0] == "11000.00"
    call(s, "refresh_sandbox", model="Gearshop", sandbox=sb["sandbox"])
    assert wages(s, sb["sandbox"])[0] == "14000.00"
    # HR's sandboxes are not read
    hsb, _ = call(s, "create_sandbox", model="HR")
    call(s, "write_cells", model="HR", sandbox=hsb["sandbox"], cube="Payroll", cells=[
        {"cell": {"Version": "Budget", "Month": "Aug-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}, "value": "2"}])
    assert wages(s)[1] == "8000.00"
    call(s, "commit_sandbox", model="HR", sandbox=hsb["sandbox"])
    assert wages(s)[1] == "16000.00"
    # an attribute change in HR moves it too: Jan-27 relabelled to 2026
    call(s, "write_cells", model="HR", cube="#_Month", cells=[{"cell": {"Month": "Jan-27", "#_Month_": "Year"}, "value": "2026"}])
    assert wages(s, version="Actual")[:3] == [None, None, None]


def test_the_link_is_read_only_and_explained():
    s = server()
    out, err = call(s, "write_cells", model="Gearshop", cube="Payroll Link", cells=[
        {"cell": {"Versions": "Budget", "Years": "2026", "Months": "Jul"}, "value": "1"}])
    assert err and "cannot be written" in out["problem"]
    e, _ = call(s, "explain_cell", model="Gearshop", cube="P_L", cell={"Versions": "Budget", "Years": "2026", "Months": "Jul",
                                                                    "Client": "No Client", "Profit_Loss": "Wages and salaries"})
    assert e["rule"] == "wages" and e["inputs"][0]["cube"] == "Payroll Link" and e["inputs"][0]["value"] == "11000.00"
    # and says where the link's value comes from: HR's cell, employees and cost centres summed
    assert e["inputs"][0]["from"] == {"model": "HR", "cube": "Payroll", "cells": [{"cell": {
        "Version": "Budget", "Month": "Jul-26", "Employee": "All Employees", "Cost Centre": "All Cost Centres", "Payroll Measure": "Gross Salary"},
        "value": "11000.00"}]}


def test_renaming_a_model_a_link_reads_is_refused():
    s = server()
    out, err = call(s, "rename_model", model="HR", name="People")
    assert err and "read by links" in out["problem"] and out["valid_options"] == ["Gearshop: Payroll Link"]


@pytest.mark.parametrize("link,message", [
    ({"name": "L", "model": "HR", "cube": "Payroll", "map": {"Nope": "Version"}}, "maps dimension 'Nope', which this model does not have"),
    ({"name": "L", "model": "HR", "map": {"Versions": "Version"}}, "needs a name, the model it reads and the cube there"),
    ({"name": "P_L", "model": "HR", "cube": "Payroll", "map": {"Versions": "Version"}}, "has the name of a cube"),
])
def test_link_declarations_are_checked(link, message):
    with pytest.raises(ModelError) as exc:
        Model.from_dict(gearshop_doc(links=[link], rules=[]))
    assert message in str(exc.value)


def test_links_to_unknown_sources_are_refused():
    """(Models linked both ways are allowed now; only rules that loop are refused: test_link_cycles.)"""
    bad = gearshop_doc(links=[{"name": "L", "model": "HR", "cube": "Payroll", "pins": {"Payroll Measure": "Salary"}, "map": {"Versions": "Version"}}], rules=[])
    with pytest.raises(ModelError) as exc:
        server(bad)
    assert "'Salary' is not an element of dimension 'Payroll Measure'" in str(exc.value)


def test_check_input_refuses_link_writes_directly():
    m = Model.from_dict(gearshop_doc())
    with pytest.raises(DataError):
        m.cubes["Payroll Link"].check_input((0, 0, 0), "1")
