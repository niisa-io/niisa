# SPDX-License-Identifier: AGPL-3.0-only
"""Calls the Rust server answers inside a sandbox see the sandbox's own model (Dec 5): its meta is
swapped in while the call is entered, so code that took the sandbox's Side meta then read the
base's. set_metadata on a dimension or an element the sandbox added was refused, and a second
add_elements listed the first one's elements as added again. The Rust server answers as the
reference does."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity


def calls():
    region = {"name": "Region", "hierarchies": {"Regions": ["All Regions", "  North", "  South"]}}
    return [
        ("create_sandbox", {"name": "x"}),
        ("add_dimension", {"sandbox": "sb1", "dimension": region}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Region", "default": "North"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Region", "description": "Sales regions"}),
        ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["E9"]}),
        ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["E10"], "under": "Team B"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Employee", "default": "E9"}),
        ("set_metadata", {"sandbox": "sb1", "dimension": "Employee", "element": "E10", "description": "new"}),
        ("describe_model", {"sandbox": "sb1", "dimension": "Region"}),
        ("describe_model", {"sandbox": "sb1", "dimension": "Employee"}),
        ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("describe_model", {"dimension": "Region"}),
        ("describe_model", {"dimension": "Employee"}),
    ]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)
