# SPDX-License-Identifier: AGPL-3.0-only
"""export with rule_values never lists a deleted element (found Dec 21 on a real model: rule cells
under two deleted Month totals were exported, and read_cells refuses those names). A rule that
fills its whole target with a constant covers every leaf; deleting a total, or the only child of a
total, must leave the export naming live elements only. The Rust server answers as the reference."""

from __future__ import annotations

import csv
import io
import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity

CONSTANT = "rule one for leaves: [Version:Budget, Month:Jul-26, Cost Centre:CC2, Payroll Measure:FTE] = 1"


def calls(delete):
    sb = lambda n: {"sandbox": f"sb{n}"}  # noqa: E731
    out = [("create_sandbox", {"name": "rule"}), ("save_rule", {**sb(1), "cube": "Payroll", "rule": CONSTANT}), ("commit_sandbox", sb(1)),
           ("export", {"what": "cube", "name": "Payroll", "rule_values": True})]
    for i, element in enumerate(delete, start=2):
        out += [("create_sandbox", {"name": f"del{i}"}), ("delete_element", {**sb(i), "dimension": "Employee", "element": element}),
                ("commit_sandbox", sb(i)), ("export", {"what": "cube", "name": "Payroll", "rule_values": True})]
    return out


def employees(content):
    return {r["Employee"] for r in csv.DictReader(io.StringIO(content))}


def test_reference_lists_live_elements_only(tmp_path):
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    for delete, gone in ((["Team A"], {"Team A"}), (["E3"], {"E3"}), (["E3", "Team B"], {"E3", "Team B"})):
        model, data = load_model_dir(model_dir(tmp_path / "-".join(delete), True))
        api = Api(model, data)
        for tool, args in calls(delete):
            r = getattr(api, tool)(**args)
        names = employees(r["content"])
        assert not names & gone, (delete, names)
        assert names, delete


def test_rust_matches(binary, tmp_path):  # noqa: F811
    for delete in (["Team A"], ["E3"], ["E3", "Team B"]):
        check_parity(binary, model_dir(tmp_path / "-".join(delete), True), calls(delete), guard=False)
