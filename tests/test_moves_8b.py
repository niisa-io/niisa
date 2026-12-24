# SPDX-License-Identifier: AGPL-3.0-only
"""Element moves (stage plan 8b) in the reference: move_element takes an element (with what is
under it) from one parent to another, reweights it in place, shares it under a further parent or
takes it out of one, in a sandbox. Its id and input cells stay; totals change; reverting the
commit moves it back to where it was."""

from __future__ import annotations

import pytest

from test_links_4b5 import hr_doc
from niisa_ref.api import Api, ApiError
from niisa_ref.errors import StructureError
from niisa_ref.model import Model
from niisa_ref.structure import apply_to_document, undo_of

TEAMS = ["All Employees", "  Team A", "    E1", "    E2", "  Team B", "    E3"]


def doc(consolidations=False):
    d = hr_doc()
    emp = d["dimensions"][2]
    if consolidations:
        emp.pop("hierarchies")
        emp["consolidations"] = {"All Employees": ["Team A", "Team B"], "Team A": ["E1", "E2"], "Team B": [["E3", 1]]}
    else:
        emp["hierarchies"]["Employees"] = list(TEAMS)
    emp["elements"]["E3"] = {"attributes": {"Monthly Salary": 1000}}
    return d


def api(consolidations=False):
    m = Model.from_dict(doc(consolidations))
    cube = m.cubes["Payroll"]
    data = {"Payroll": {cube.coord({"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"}): "1"
                        for e in ("E1", "E2", "E3")}}
    a = Api(m, data)
    a.document = doc(consolidations)
    return a


def gross(a, employee, sandbox=None):
    cell = {"Version": "Budget", "Month": "Jul-26", "Employee": employee, "Cost Centre": "CC1", "Payroll Measure": "Gross Salary"}
    return a.read_cells("Payroll", [cell], sandbox=sandbox)["cells"][0]["value"]


def outline(a, sandbox):
    return a._sandbox_document(a._sandbox(sandbox))["dimensions"][2]["hierarchies"]["Employees"]


def test_move_commit_and_revert():
    a = api()
    assert (gross(a, "Team A"), gross(a, "Team B")) == ("14000.00", "1000.00")
    s = a.create_sandbox("s")["sandbox"]
    r = a.move_element("Employee", "E2", from_parent="Team A", to_parent="Team B", sandbox=s)
    assert r["totals_changed"] == ["Team A", "Team B"]
    assert outline(a, s) == ["All Employees", "  Team A", "    E1", "  Team B", "    E3", "    E2"]
    assert (gross(a, "Team A", s), gross(a, "Team B", s), gross(a, "E2", s), gross(a, "All Employees", s)) == \
        ("8000.00", "7000.00", "6000.00", "15000.00")
    v = a.commit_sandbox(s)["version"]
    assert gross(a, "Team B") == "7000.00"
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    assert outline(a, rv) == TEAMS  # back in its place, before nothing after E1
    a.commit_sandbox(rv)
    assert (gross(a, "Team A"), gross(a, "Team B")) == ("14000.00", "1000.00")


def test_reweight_keeps_its_place():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    r = a.move_element("Employee", "E1", from_parent="Team A", to_parent="Team A", weight=-1, sandbox=s)
    assert r["totals_changed"] == ["All Employees", "Team A"]
    assert outline(a, s)[2:4] == ["    -E1", "    E2"]
    assert gross(a, "Team A", s) == "-2000.00"


def test_before_share_and_take_out():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.move_element("Employee", "E3", to_parent="Team A", before="E1", sandbox=s)  # shared: under both
    assert outline(a, s)[1:5] == ["  Team A", "    E3", "    E1", "    E2"]
    assert (gross(a, "Team A", s), gross(a, "Team B", s)) == ("15000.00", "1000.00")
    a.move_element("Employee", "E2", from_parent="Team A", sandbox=s)  # out: a standalone leaf, cells kept
    assert gross(a, "E2", s) == "6000.00" and gross(a, "Team A", s) == "9000.00"
    assert "E2" in a._sandbox_document(a._sandbox(s))["dimensions"][2]["elements"]
    a.commit_sandbox(s)
    assert gross(a, "E2") == "6000.00"


def test_a_total_moves_with_its_children():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.move_element("Employee", "Team B", from_parent="All Employees", to_parent="Team A", sandbox=s)
    assert outline(a, s) == ["All Employees", "  Team A", "    E1", "    E2", "    Team B", "      E3"]
    assert (gross(a, "Team A", s), gross(a, "All Employees", s)) == ("15000.00", "15000.00")


def test_a_total_moves_with_its_children_under_a_new_total():
    """Moving Team B under a new Groups total brings E3 with it: E3 stays under Team B, so only
    Team B's place changes (the check used to count every element below as moved)."""
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.add_elements("Employee", ["Groups"], under="All Employees", sandbox=s)
    a.move_element("Employee", "Team B", from_parent="All Employees", to_parent="Groups", sandbox=s)
    emp = a._sandbox_document(a._sandbox(s))["dimensions"][2]
    assert outline(a, s) == ["All Employees", "  Team A", "    E1", "    E2", "  Groups"]
    assert emp["consolidations"] == {"Groups": ["Team B"], "Team B": [["E3", 1]]}
    assert (gross(a, "Groups", s), gross(a, "Team B", s), gross(a, "All Employees", s)) == ("1000.00", "1000.00", "15000.00")
    a.commit_sandbox(s)
    assert gross(a, "Groups") == "1000.00"


def test_consolidations_move_too():
    a = api(consolidations=True)
    s = a.create_sandbox("s")["sandbox"]
    a.move_element("Employee", "E2", from_parent="Team A", to_parent="Team B", weight="1/2", sandbox=s)
    cons = a._sandbox_document(a._sandbox(s))["dimensions"][2]["consolidations"]
    assert cons["Team A"] == ["E1"] and cons["Team B"] == [["E3", 1], ["E2", "1/2"]]
    assert gross(a, "Team B", s) == "4000.00"


def test_reorder_undo_puts_it_last_again():
    d = doc()
    op = {"op": "move_element", "dimension": "Employee", "element": "E2", "from": "Team A", "to": "Team A", "weight": 2, "before": "E1"}
    was = apply_to_document(d, op)
    assert d["dimensions"][2]["hierarchies"]["Employees"][2:4] == ["    *2 E2", "    E1"] and was == {"weight": 1, "before": None}
    apply_to_document(d, undo_of({**op, "was": was}))
    assert d["dimensions"][2]["hierarchies"]["Employees"] == TEAMS


def test_reweight_an_only_child():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.move_element("Employee", "E3", from_parent="Team B", to_parent="Team B", weight=2, sandbox=s)
    assert gross(a, "Team B", s) == "2000.00"


def test_undo_is_the_move_back():
    d = doc()
    op = {"op": "move_element", "dimension": "Employee", "element": "E1", "from": "Team A", "to": "Team B", "weight": None, "before": None}
    was = apply_to_document(d, op)
    assert was == {"weight": 1, "before": "E2"}
    apply_to_document(d, undo_of({**op, "was": was}))
    assert d["dimensions"][2]["hierarchies"]["Employees"] == TEAMS


@pytest.mark.parametrize("kw, word", [
    ({"element": "E1", "to_parent": "E2"}, "a total cannot hold input"),
    ({"element": "Team A", "from_parent": "All Employees", "to_parent": "Team A"}, "or under it"),
    ({"element": "E1", "to_parent": "Team A"}, "already under"),
    ({"element": "E1"}, "Give from"),
    ({"element": "E1", "from_parent": "Team B", "to_parent": "Team A"}, "is not under"),
    ({"element": "E1", "from_parent": "Team A", "to_parent": "Team A"}, "changes nothing"),
    ({"element": "E1", "from_parent": "Team A", "to_parent": "Team B", "before": "E2"}, "not a child"),
    ({"element": "E1", "from_parent": "Team A", "to_parent": "Team B", "weight": "abc"}, "not a number"),
    ({"element": "Nope", "to_parent": "Team A"}, "no element"),
])
def test_refusals(kw, word):
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    with pytest.raises((ApiError, StructureError), match=word):  # G2: a leaf holding inputs, refused unless move_to or clear
        a.move_element("Employee", sandbox=s, **kw)


def test_needs_a_sandbox():
    with pytest.raises(Exception, match="sandbox"):
        api().move_element("Employee", "E1", from_parent="Team A", to_parent="Team B")
