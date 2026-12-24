# SPDX-License-Identifier: AGPL-3.0-only
"""Writes the rebuild path applies to cells where a rule stets go to the cube's companion
(#_input_C), where their inputs are held (4b.2c). Dec 6: they went to the cube itself, so the
companion's old input still won, and reverting a commit that both changed the structure and
wrote such a cell left the cell unchanged (Rust only; the reference was right)."""

from __future__ import annotations

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity

RULE = 'rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E1", stet, input([Payroll Measure:FTE]) * 2)'
AT = {"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1", "Payroll Measure": "FTE"}


def read(sb=None, **more):
    return ("read_cells", {"cube": "Payroll", "cells": [{**AT, "Employee": e, **more} for e in ("E1", "E2", "Team A", "All Employees")],
                           **({"sandbox": sb} if sb else {})})


def write(sb, value, **more):
    return ("write_cells", {"sandbox": sb, "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": "E1", **more}, "value": value}]})


STET = [("create_sandbox", {}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULE}), ("commit_sandbox", {"sandbox": "sb1"})]
PLAN = [("create_sandbox", {}), ("add_dimension", {"sandbox": "sb2", "dimension": {"name": "Plan", "elements": ["Only"]}}),
        ("commit_sandbox", {"sandbox": "sb2"})]
ADD = ("restructure_cube", {"sandbox": "sb3", "cube": "Payroll", "steps": [{"add": "Plan"}]})
REVERT_3 = [("commit_sandbox", {"sandbox": "sb3"}), read(Plan="Only"), ("create_sandbox", {"revert_version": 3}), read("sb4"),
            ("commit_sandbox", {"sandbox": "sb4"}), read()]

CASES = {
    "written, then a dimension added": STET + PLAN + [("create_sandbox", {}), write("sb3", "5"), ADD] + REVERT_3,
    "a dimension added, then written": STET + PLAN + [("create_sandbox", {}), ADD, write("sb3", "5", Plan="Only")] + REVERT_3,
    "elements added and written": STET + [("create_sandbox", {}), write("sb2", "5"), ("commit_sandbox", {"sandbox": "sb2"}),
                                          ("create_sandbox", {}), ("add_elements", {"sandbox": "sb3", "dimension": "Employee", "elements": ["E9"], "under": "Team A"}),
                                          write("sb3", "8"), ("commit_sandbox", {"sandbox": "sb3"}),
                                          ("create_sandbox", {"revert_version": 3}), read("sb4"), ("commit_sandbox", {"sandbox": "sb4"}), read()],
}


@pytest.mark.parametrize("name", list(CASES))
def test_a_revert_across_a_structure_change_restores_the_input(binary, tmp_path, name):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), CASES[name], guard=False)
