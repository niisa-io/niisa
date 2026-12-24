# SPDX-License-Identifier: AGPL-3.0-only
"""MCP gaps closed in 8b: set_metadata sets a dimension's default element and display alias, and
list_functions lists what rules can call; the Rust server answers as the reference does."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_deletes_8b import model_dir
from test_rust_server import check_parity


def calls():
    return [
        ("list_functions", {}),
        ("create_sandbox", {"name": "m"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Employee", "default": "e1"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Employee", "default": "Nope"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Employee", "display_alias": "Monthly Salary"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Employee", "default": 3}),
        ("set_metadata", {"sandbox": "sb1", "element": "E1", "dimension": "Employee", "default": "E2"}),
        ("read_cells", {"sandbox": "sb1", "cube": "Payroll", "cells": [{"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1", "Payroll Measure": "FTE"}]}),
        ("describe_model", {"sandbox": "sb1", "dimension": "Employee"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "clear"}),
        ("set_metadata", {"sandbox": "sb2", "dimension": "Employee", "default": ""}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("commit_sandbox", {"sandbox": "sb3"}),
        ("describe_model", {"dimension": "Employee"}),
    ]


def test_gaps_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)
