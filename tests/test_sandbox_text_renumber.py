# SPDX-License-Identifier: AGPL-3.0-only
"""A sandbox's text cells after its structure changes (Nov 30): a sandbox loads a dimension's
text attribute, a cube's rule looks elements up through it, then another add_cube renumbers the
cubes. The rebuilt engine must read the attribute values under the new numbers: it read another
cube's cells before, and panicked ("index out of bounds", add_cube of Rebates in niisa-sales).
The Rust server answers as the reference does (whose engine now loads attribute values first: it
left those rule cells empty too). Changing a lookup's value later is left out: the reference does
not yet find the rule cells a changed lookup newly reaches (Rust does; roadmap)."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import FTE, fte

SB = {"model": "HR", "sandbox": "sb2"}  # sb1 was the write before it
TEAM_COST = {**SB, "cube": "Team Cost", "cells": [{"Version": "Budget", "Month": m, "Team": t, "Payroll Measure": "Gross Salary"}
                                                  for m in ("Jul-26", "Aug-26") for t in ("T1", "T2", "All Teams")]}

REGION_COST = {**SB, "cube": "Region Cost", "cells": [{"Version": "Budget", "Month": "Jul-26", "Region": r, "Payroll Measure": "Gross Salary"}
                                                      for r in ("R1", "R2", "R12", "All Regions")]}


def calls():
    rule = 'rule lead for leaves: [Gross Salary] = Payroll![Gross Salary, Employee:attr(Team, "Lead"), Cost Centre:All Cost Centres]'
    return [
        ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
        ("create_sandbox", {"model": "HR", "name": "teams"}),
        # two new dimensions with a text attribute, loaded as an agent does (load_dimension); the
        # larger one's cells must never land in the smaller one's attribute cube
        ("load_dimension", {**SB, "dimension": "Team", "rows": [{"element": "All Teams"}] + [
            {"element": t, "parent": "All Teams", "Lead": lead} for t, lead in (("T1", "E1"), ("T2", "E2"))]}),
        ("load_dimension", {**SB, "dimension": "Region", "rows": [{"element": "All Regions"}] + [
            {"element": f"R{i}", "parent": "All Regions", "Head": "E2" if i % 2 else "E1"} for i in range(1, 13)]}),
        ("add_cube", {**SB, "cube": {"name": "Team Cost", "dimensions": ["Version", "Month", "Team", "Payroll Measure"], "rules": [rule]}}),
        ("add_cube", {**SB, "cube": {"name": "Region Cost", "dimensions": ["Version", "Month", "Region", "Payroll Measure"],
                                     "rules": ['rule head for leaves: [Gross Salary] = Payroll![Gross Salary, Employee:attr(Region, "Head"), Cost Centre:All Cost Centres]']}}),
        ("read_cells", REGION_COST),
        ("read_cells", TEAM_COST),
        ("read_cells", REGION_COST),
        # a second cube: the cubes are numbered again, the Team attribute's with them
        ("add_cube", {**SB, "cube": {"name": "Other", "dimensions": ["Team", "Version"], "rules": []}}),
        ("read_cells", TEAM_COST),
        ("read_cells", REGION_COST),
        ("add_cube", {**SB, "cube": {"name": "Third", "dimensions": ["Version", "Team"], "rules": []}}),
        ("read_cells", TEAM_COST),
        ("read_cells", REGION_COST),
        ("commit_sandbox", SB),
        ("read_cells", {k: v for k, v in TEAM_COST.items() if k != "sandbox"}),
        ("read_cells", {k: v for k, v in REGION_COST.items() if k != "sandbox"}),
    ]


def test_text_cells_follow_a_renumbering(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, calls())
    finally:
        rust.close()
