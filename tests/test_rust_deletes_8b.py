# SPDX-License-Identifier: AGPL-3.0-only
"""Element deletes (stage plan 8b) on the Rust server, against the reference: deletes, what they
clear, refusals, undo in the sandbox, commit and revert give the same answers; a committed
delete survives a restart and a checkpoint, and its revert brings the cells back."""

from __future__ import annotations

import json
import subprocess

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import EVERY, model_dir, read
from test_rust_server import check_parity


def delete(sandbox, element, dimension="Employee"):
    return ("delete_element", {"sandbox": sandbox, "dimension": dimension, "element": element})


def fte(*employees, sandbox=None):
    return ("read_cells", {"cube": "Payroll", **({"sandbox": sandbox} if sandbox else {}),
                           "cells": [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"}
                                     for e in employees]})


def scripted():
    return [
        read(*EVERY), ("create_sandbox", {"name": "d"}),
        delete("sb1", "e2"),
        read("All Employees", "Team A", "E1", sandbox="sb1"), fte("E2", sandbox="sb1"),
        ("search_elements", {"query": "E2", "sandbox": "sb1"}),
        ("describe_model", {"sandbox": "sb1", "dimension": "Employee"}),
        ("read_slice", {"sandbox": "sb1", "cube": "Payroll", "rows": {"dimension": "Employee", "subset": "All"},
                        "title": {"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1", "Payroll Measure": "Gross Salary"}}),
        ("diff_sandbox", {"sandbox": "sb1"}),
        ("undo_structure", {"sandbox": "sb1"}), fte("E2", sandbox="sb1"), ("diff_sandbox", {"sandbox": "sb1"}),
        delete("sb1", "E2"),
        # refusals
        delete("sb1", "Nope"), delete(None, "E1"),
        ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": "rule e1 for leaves: [Employee:E1, Payroll Measure:FTE, Version:Forecast] = 1"}),
        ("save_subset", {"sandbox": "sb1", "dimension": "Employee", "name": "Mine", "definition": {"picklist": {"elements": ["E1"]}}}),
        delete("sb1", "E1"),
        ("commit_sandbox", {"sandbox": "sb1"}),
        read("All Employees", "Team A", "Team B"), ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        read(*EVERY), fte("E2"), ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "total"}),
        ("move_element", {"sandbox": "sb3", "dimension": "Employee", "element": "E3", "to": "Team A"}),
        delete("sb3", "Team B"),
        ("commit_sandbox", {"sandbox": "sb3"}),
        read("All Employees", "Team A", "E3"), ("describe_model", {"dimension": "Employee"}),
        ("create_sandbox", {"name": "back2", "revert_version": 3}),
        ("commit_sandbox", {"sandbox": "sb4"}),
        read(*EVERY), ("describe_model", {"document": True}),
    ]


def test_deletes_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), scripted(), guard=False)


def test_consolidations_match_reference(binary, tmp_path):  # noqa: F811
    calls = [("create_sandbox", {"name": "d"}), delete("sb1", "E2"), delete("sb1", "Team B"), read("All Employees", "Team A", sandbox="sb1"),
             ("commit_sandbox", {"sandbox": "sb1"}), ("describe_model", {"document": True}),
             ("create_sandbox", {"name": "back", "revert_version": 1}), ("commit_sandbox", {"sandbox": "sb2"}),
             read(*EVERY), ("describe_model", {"document": True})]
    check_parity(binary, model_dir(tmp_path / "m", consolidations=True), calls, guard=False)


def test_a_committed_delete_survives_a_restart(binary, tmp_path):  # noqa: F811
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    tool, args = read("All Employees", "Team A", "Team B")
    s = RustServer(binary, engine, durable=True)
    try:
        sb = call(s, "create_sandbox", name="d")["sandbox"]
        assert call(s, "delete_element", sandbox=sb, dimension="Employee", element="E2")["cells_cleared"] == 2
        call(s, "commit_sandbox", sandbox=sb)
        before = [c["value"] for c in call(s, tool, **args)["cells"]]
    finally:
        s.close()
    assert before == ["9000.00", "8000.00", "1000.00"]
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in call(s, tool, **args)["cells"]] == before, checkpoint
            assert "E2" not in json.dumps(call(s, "search_elements", query="E2")["matches"])
        finally:
            s.close()
    s = RustServer(binary, engine, durable=True)
    try:
        rv = call(s, "create_sandbox", name="back", revert_version=1)["sandbox"]
        call(s, "commit_sandbox", sandbox=rv)
        assert [c["value"] for c in call(s, tool, **args)["cells"]] == ["15000.00", "14000.00", "1000.00"]
    finally:
        s.close()


def test_a_link_in_another_model_holds_the_element(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    hr = {"model": "HR", "sandbox": "sb1", "dimension": "Payroll Measure"}
    try:
        compare(py, rust, [("create_sandbox", {"model": "HR", "name": "d"}),
                           ("delete_element", {**hr, "element": "Gross Salary"}),  # Gearshop's link pins it
                           ("delete_element", {**hr, "element": "FTE"})])  # its rule names it
    finally:
        rust.close()


def test_tops_and_last_children_match_reference(binary, tmp_path):  # noqa: F811
    calls = [("create_sandbox", {"name": "d"}), delete("sb1", "E3"), delete("sb1", "All Employees"),
             read("Team A", "Team B", sandbox="sb1"), ("describe_model", {"sandbox": "sb1", "dimension": "Employee"}),
             delete("sb1", "E1"), delete("sb1", "E2"), delete("sb1", "Team A"), delete("sb1", "Team B"),  # the last one stays
             ("undo_structure", {"sandbox": "sb1", "steps": 3}),
             ("commit_sandbox", {"sandbox": "sb1"}), ("describe_model", {"document": True}),
             ("create_sandbox", {"name": "back", "revert_version": 1}), ("commit_sandbox", {"sandbox": "sb2"}),
             read(*EVERY), ("describe_model", {"document": True})]
    for consolidations in (False, True):
        check_parity(binary, model_dir(tmp_path / f"m{consolidations}", consolidations=consolidations), calls, guard=False)
