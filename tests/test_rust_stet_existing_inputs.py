# SPDX-License-Identifier: AGPL-3.0-only
"""A rule that stets, saved over cells that already hold inputs, is accepted by the Rust server as by
the reference (4b.2c): the inputs stay, held under the rule, and input([X]) reads them."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity

RULE = 'rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E1", stet, input([Payroll Measure:FTE]) * 2)'
FTE = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"} for e in ("E1", "E2", "E3")]


def test_a_stet_rule_over_inputs_matches_reference(binary, tmp_path):  # noqa: F811
    calls = [("create_sandbox", {"name": "s"}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULE}),
             ("read_cells", {"sandbox": "sb1", "cube": "Payroll", "cells": FTE}),
             ("commit_sandbox", {"sandbox": "sb1"}), ("read_cells", {"cube": "Payroll", "cells": FTE}),
             ("explain_cell", {"cube": "Payroll", "cell": FTE[1]})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)
