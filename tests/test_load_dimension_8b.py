# SPDX-License-Identifier: AGPL-3.0-only
"""load_dimension (stage plan 8b): a dimension's elements, parents, weights, types and attribute
values from a table, as the structure tools make them; move and delete only when asked."""

from __future__ import annotations

import pytest

from niisa_ref.api import ApiError
from niisa_ref.errors import NiisaError
from test_moves_8b import TEAMS, api, gross, outline


def rows(*r, cols=("element", "parent", "weight", "Monthly Salary")):
    return [dict(zip(cols, x)) for x in r]


def test_adds_new_elements_and_values_and_commits():
    a = api()
    r = a.load_dimension("Employee", rows=rows(("E4", "Team B", "", "2000"), ("Team C", "All Employees", "", ""), ("E5", "Team C", "", "500"),
                                               ("E1", "Team A", "", "8000")))
    assert (r["elements_added"], r["attribute_values"], r["version"]) == (3, 2, 1)  # E1's 8000 is unchanged
    assert gross(a, "Team B") == "1000.00" and gross(a, "All Employees") == "15000.00"  # no FTE for E4, E5 yet
    assert a.read_cells("#_Employee", [{"Employee": "E4", "#_Employee_": "Monthly Salary"}])["cells"][0]["value"] == "2000.00"


def test_a_second_parent_and_a_new_top_with_existing_children():
    a = api()
    s = a.create_sandbox("s")["sandbox"]
    a.load_dimension("Employee", sandbox=s, rows=rows(("E1", "By Grade", "", ""), ("E3", "By Grade", "", ""), ("By Grade", "", "", "")))
    doc = a._sandbox_document(a._sandbox(s))["dimensions"][2]["hierarchies"]
    assert doc["Employees"] == TEAMS and doc["By Grade"] == ["By Grade", "  E1", "  E3"]
    assert gross(a, "By Grade", s) == "9000.00"


def test_moves_only_when_asked():
    a = api()
    table = rows(("E2", "Team B", "", ""))
    r = a.load_dimension("Employee", rows=table, dry_run=True)
    assert r["not_applied"] == ["'E2': parents Team A in the dimension, Team B in the table (pass move: true to apply)"] and r["dry_run"]
    r = a.load_dimension("Employee", rows=table, move=True)
    assert r["moved"] == 1 and gross(a, "Team B") == "7000.00"


def test_existing_children_under_a_new_total_with_move():
    a = api()
    r = a.load_dimension("Employee", rows=rows(("Team D", "All Employees", "", ""), ("E1", "Team D", "", ""), ("E2", "Team D", "", "")), move=True)
    assert (r["elements_added"], r["moved"]) == (1, 2)
    assert (gross(a, "Team D"), gross(a, "Team A"), gross(a, "All Employees")) == ("14000.00", None, "15000.00")


def test_delete_what_the_table_does_not_list():
    a = api()
    r = a.load_dimension("Employee", rows=rows(*[(e, "", "", "") for e in ("All Employees", "Team A", "Team B", "E1", "E3")]), delete=True)
    assert r["deleted"] == 1 and outline(a, a.create_sandbox("x")["sandbox"])[2:4] == ["    E1", "  Team B"]


def test_a_new_dimension():
    a = api()
    r = a.load_dimension("Region", rows=rows(("World", "", "", ""), ("AU", "World", "", ""), ("NZ", "World", "", ""), cols=("element", "parent", "weight", "Code")))
    assert r["created"] and r["elements_added"] == 3
    assert a.describe_model(dimension="Region")["dimensions"][0]["elements"] == 3


@pytest.mark.parametrize("kw, word", [
    ({"rows": [{"parent": "Team A"}]}, "no 'element' column"),
    ({"rows": [{"element": "E9", "parent": "E9"}]}, "under itself"),
    ({"rows": [{"element": "E9", "parent": "Team A", "weight": "1"}, {"element": "E9", "parent": "Team A", "weight": "2"}]}, "weight"),
    ({}, "Give file"),
    ({"rows": [{"element": "E9", "parent": "E1"}]}, "becoming a total holds 1 input"),
])
def test_refusals(kw, word):
    with pytest.raises(NiisaError, match=word):
        api().load_dimension("Employee", **kw)
