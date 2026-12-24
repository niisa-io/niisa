# SPDX-License-Identifier: AGPL-3.0-only
"""A sandbox sees the labels it branched with (Dec 8, found by the overwrite warning's random
test): a description or unit another sandbox commits later reaches it only when it refreshes,
as the reference has it. Before, the Rust server showed it the base's new labels at once."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir


def test_labels_committed_later_wait_for_a_refresh(binary, tmp_path):
    calls = [("create_sandbox", {}), ("create_sandbox", {}), ("create_sandbox", {}),
             ("set_metadata", {"sandbox": "sb3", "dimension": "Account", "element": "Sales", "unit": "EUR"}),  # its own label
             ("set_metadata", {"sandbox": "sb2", "cube": "Finance", "description": "P&L"}),
             ("set_metadata", {"sandbox": "sb2", "dimension": "Account", "element": "Sales", "unit": "AUD"}),
             ("commit_sandbox", {"sandbox": "sb2"}),
             ("describe_model", {"sandbox": "sb1"}), ("describe_model", {"sandbox": "sb3"}), ("describe_model", {}),
             ("describe_model", {"sandbox": "sb1", "dimension": "Account"}),
             ("create_sandbox", {}),  # sb4: the new labels
             ("set_metadata", {"sandbox": "sb4", "cube": "Finance", "description": "Profit and loss"}),
             ("commit_sandbox", {"sandbox": "sb4"}),
             ("describe_model", {"sandbox": "sb1"}),  # two commits back
             ("refresh_sandbox", {"sandbox": "sb1"}),
             ("describe_model", {"sandbox": "sb1"}),  # now the base's
             ("refresh_sandbox", {"sandbox": "sb3"}),
             ("describe_model", {"sandbox": "sb3", "dimension": "Account"}),
             ("commit_sandbox", {"sandbox": "sb3", "keep_mine": True}),
             ("describe_model", {"dimension": "Account"})]
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), calls, guard=False)
