# SPDX-License-Identifier: AGPL-3.0-only
"""Two internal errors seen in Claude Desktop (Nov 29), each now an answer:
- add_attribute on a dimension added in the same sandbox, in a model holding deleted elements:
  the cells of deleted elements were looked up by the old cube positions, which a new
  dimension's attribute cube shifts.
- save_rule "for all" on a total only (Total Cost = Base Cost + Adjusted Cost, Total Cost the
  total of the two): the rule has no leaf cell to calculate."""

from __future__ import annotations

import json
import subprocess

from test_rules_4b2c import model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)


def run(binary, path, calls):
    lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i + 1, "method": "tools/call", "params": {"name": t, "arguments": a}}) + "\n"
                    for i, (t, a) in enumerate(calls))
    out = subprocess.run([str(binary), "serve", str(path / "engine"), "--memory-only"], input=lines, capture_output=True, text=True, timeout=60)
    answers = []
    for line in out.stdout.splitlines():
        r = json.loads(line)["result"]
        answers.append((json.loads(r["content"][0]["text"]), r["isError"]))
    return answers


def test_an_attribute_added_beside_deletes(binary, tmp_path):  # noqa: F811
    """As Claude Desktop did it: Supplier and a cube of it committed with data; then one sandbox
    adds suppliers, deletes the old ones and adds Supplier's first attribute (a new attribute cube)."""
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    answers = run(binary, path, [
        ("write_cells", {"cube": "C", "cells": [{"cell": {"Version": "Actual", "Product": "P1", "Measure": "Units"}, "value": "5"}]}),
        ("create_sandbox", {"name": "setup"}),
        ("add_dimension", {"sandbox": "setup", "dimension": {"name": "Supplier", "hierarchies": {"Suppliers": ["All Suppliers", "  Supplier 01", "  Supplier 02"]}}}),
        ("add_cube", {"sandbox": "setup", "cube": {"name": "Supplier", "dimensions": ["Product", "Supplier"]}}),
        ("commit_sandbox", {"sandbox": "setup"}),
        ("write_cells", {"cube": "Supplier", "cells": [{"cell": {"Product": "P1", "Supplier": "Supplier 01"}, "value": "3"},
                                                       {"cell": {"Product": "P2", "Supplier": "Supplier 02"}, "value": "4"}]}),
        ("create_sandbox", {"name": "suppliers"}),
        ("add_elements", {"sandbox": "suppliers", "dimension": "Supplier", "under": "All Suppliers", "elements": ["Dairy Suppliers", "  SUP-1", "  SUP-2"]}),
        ("delete_element", {"sandbox": "suppliers", "dimension": "Supplier", "element": "Supplier 01"}),
        ("delete_element", {"sandbox": "suppliers", "dimension": "Supplier", "element": "Supplier 02"}),
        ("add_attribute", {"sandbox": "suppliers", "dimension": "Supplier", "kind": "text", "name": "Name"}),
        ("add_attribute", {"sandbox": "suppliers", "dimension": "Supplier", "kind": "text", "name": "ABN"}),
        ("commit_sandbox", {"sandbox": "suppliers"}),
        ("read_cells", {"cube": "Supplier", "cells": [{"Product": "P1", "Supplier": "All Suppliers"}]}),
        ("read_cells", {"cube": "C", "cells": [{"Version": "Actual", "Product": "P1", "Measure": "Units"}]}),
    ])
    for body, err in answers:
        assert body.get("error") != "InternalError", body
    assert not any(err for _, err in answers), [a for a in answers if a[1]]
    assert answers[-2][0]["cells"][0]["value"] is None  # the deleted suppliers' cells are cleared
    assert float(answers[-1][0]["cells"][0]["value"]) == 5  # the other cubes keep theirs


def test_a_rule_for_all_on_a_total_only(binary, tmp_path):  # noqa: F811
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    cell = {"Supplier Measure": "Total Cost"}
    answers = run(binary, path, [
        ("create_sandbox", {"name": "p"}),
        ("add_dimension", {"sandbox": "p", "dimension": {"name": "Supplier Measure", "hierarchies": {"M": ["Total Cost", "  Base Cost", "  Adjusted Cost"]}}}),
        ("add_cube", {"sandbox": "p", "cube": {"name": "Pricing", "dimensions": ["Product", "Supplier Measure"]}}),
        ("save_rule", {"sandbox": "p", "cube": "Pricing", "rule": "rule t for all: [Supplier Measure:Total Cost] = [Supplier Measure:Base Cost] + [Supplier Measure:Adjusted Cost]"}),
        ("commit_sandbox", {"sandbox": "p"}),
        ("write_cells", {"cube": "Pricing", "cells": [{"cell": {"Product": "P1", "Supplier Measure": "Base Cost"}, "value": "10"},
                                                      {"cell": {"Product": "P1", "Supplier Measure": "Adjusted Cost"}, "value": "2.5"}]}),
        ("read_cells", {"cube": "Pricing", "cells": [{"Product": "P1", **cell}]}),
    ])
    for body, err in answers:
        assert body.get("error") != "InternalError", body
    assert not any(err for _, err in answers), answers
    assert float(answers[-1][0]["cells"][0]["value"]) == 12.5
