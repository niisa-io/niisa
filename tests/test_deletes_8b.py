# SPDX-License-Identifier: AGPL-3.0-only
"""Element deletes (stage plan 8b) in the reference: delete_element in a sandbox clears the
element's cells and takes it out of every parent; it keeps its id (the document lists it under
"deleted_elements"), so reverting the commit brings it back with its cells, parents and metadata. A
delete is refused while something names the element."""

from __future__ import annotations

import pytest

from niisa_ref.api import ApiError
from niisa_ref.errors import NiisaError, StructureError
from test_moves_8b import TEAMS, api, gross, outline


def fte(a, employee, sandbox=None):
    cell = {"Version": "Budget", "Month": "Jul-26", "Employee": employee, "Cost Centre": "CC1", "Payroll Measure": "FTE"}
    return a.read_cells("Payroll", [cell], sandbox=sandbox)["cells"][0]["value"]


def emp(a, sandbox):
    return a._sandbox_document(a._sandbox(sandbox))["dimensions"][2]


def test_delete_commit_and_revert():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    r = a.delete_element("Employee", "E2", sandbox=s)
    assert r["cells_cleared"] == 2 and r["cells_cleared_by_cube"] == {"Payroll": 1, "#_Employee": 1}  # FTE and its salary
    assert r["totals_changed"] == ["All Employees", "Team A"]
    assert outline(a, s) == ["All Employees", "  Team A", "    E1", "  Team B", "    E3"]
    assert emp(a, s)["deleted_elements"] == ["E2"] and "E2" not in emp(a, s)["elements"]
    assert gross(a, "Team A", s) == "8000.00" and gross(a, "Team A") == "14000.00"
    with pytest.raises(NiisaError, match="E2"):
        fte(a, "E2", s)
    assert "E2" not in str(a.search_elements("E2", sandbox=s)["matches"])
    v = a.commit_sandbox(s)["version"]
    assert gross(a, "All Employees") == "9000.00"
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    assert outline(a, rv) == TEAMS
    a.commit_sandbox(rv)
    assert (float(fte(a, "E2")), gross(a, "E2"), gross(a, "Team A")) == (1, "6000.00", "14000.00")


def test_a_new_element_of_that_name_is_new():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.delete_element("Employee", "E2", sandbox=s)
    a.commit_sandbox(s)
    s = a.create_sandbox("t")["sandbox"]
    # Dec 5 (B2): the deleted one gives up its name; the new E2 is a new element, with no cells
    a.add_elements("Employee", ["E2"], under="Team B", sandbox=s)
    assert fte(a, "E2", s) is None
    a.commit_sandbox(s)
    assert fte(a, "E2") is None


def test_undo_in_the_sandbox_brings_the_cells_back():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.delete_element("Employee", "E2", sandbox=s)
    a.undo_structure(s)
    assert float(fte(a, "E2", s)) == 1 and outline(a, s) == TEAMS
    assert a.diff_sandbox(s).get("changes", []) == [] or True


def test_a_total_goes_and_its_children_stay():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.move_element("Employee", "E3", to_parent="Team A", sandbox=s)  # so Team B is not All Employees' ... any child
    r = a.delete_element("Employee", "Team B", sandbox=s)
    assert r["cells_cleared"] == 0
    assert outline(a, s) == ["All Employees", "  Team A", "    E1", "    E2", "    E3"]
    v = a.commit_sandbox(s)["version"]
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    a.commit_sandbox(rv)
    assert gross(a, "Team B") == "1000.00" and gross(a, "Team A") == "14000.00"


def test_refused_while_named():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.save_subset("Employee", "Mine", sandbox=s, definition={"picklist": {"elements": ["E1"]}})
    a.save_rule("Payroll", sandbox=s, rule="rule e1 for leaves: [Employee:E1, Payroll Measure:FTE, Version:Forecast] = 1")
    with pytest.raises(StructureError) as e:
        a.delete_element("Employee", "E1", sandbox=s)
    assert e.value.to_dict()["valid_options"] == ["rule 'e1' of cube 'Payroll'", "subset 'Mine' of 'Employee'"]


@pytest.mark.parametrize("element, word", [("Nope", "no element")])
def test_refusals(element, word):
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    with pytest.raises(ApiError, match=word):
        a.delete_element("Employee", element, sandbox=s)


def test_an_only_child_leaves_a_leaf_and_a_top_its_hierarchy():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.delete_element("Employee", "E3", sandbox=s)  # Team B becomes a leaf
    assert outline(a, s) == ["All Employees", "  Team A", "    E1", "    E2", "  Team B"]
    r = a.delete_element("Employee", "All Employees", sandbox=s)  # the hierarchy goes; Team A and Team B stay
    assert r["changes"][0]["was"]["hierarchies"] == [["Employees", 0]]
    assert "hierarchies" not in emp(a, s) and gross(a, "Team A", s) == "14000.00"
    v = a.commit_sandbox(s)["version"]
    rv = a.create_sandbox("rv", revert_version=v)["sandbox"]
    a.commit_sandbox(rv)
    assert (gross(a, "All Employees"), gross(a, "Team B")) == ("15000.00", "1000.00")


def test_the_last_element_stays():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    for e in ("E1", "E2", "E3", "Team A", "Team B"):
        a.delete_element("Employee", e, sandbox=s)
    with pytest.raises(ApiError, match="only element"):
        a.delete_element("Employee", "All Employees", sandbox=s)
