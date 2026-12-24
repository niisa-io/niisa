# SPDX-License-Identifier: AGPL-3.0-only
"""Deleting cubes, dimensions and attributes (stage plan 8b) on the Rust server, against the
reference: the same calls give the same answers; a committed delete survives a restart."""

from __future__ import annotations

import json

from test_delete_objects_8b import BUDGET, doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity


def model_dir(path):
    path.mkdir(parents=True)
    (path / "data").mkdir()
    (path / "model.json").write_text(json.dumps(doc()))
    (path / "data" / "Payroll.csv").write_text("Version,Month,Employee,Cost Centre,Payroll Measure,value\nBudget,Jul-26,E1,CC1,FTE,1\n")
    return path


def read(cube, sandbox=None):
    return ("read_cells", {"cube": cube, "cells": [BUDGET], **({"sandbox": sandbox} if sandbox else {})})


def cube_calls():
    return [
        ("create_sandbox", {"name": "d"}),
        ("delete_cube", {"sandbox": "sb1", "cube": "Payroll"}),  # Copy's rule reads it
        ("delete_cube", {"sandbox": "sb1", "cube": "#_Employee"}),
        ("delete_cube", {"sandbox": "sb1", "cube": "Nope"}),
        ("delete_cube", {"sandbox": "sb1", "cube": "copy"}),
        ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": "rule x for leaves: [Version:Forecast] = Copy![]"}),
        ("delete_cube", {"sandbox": "sb1", "cube": "Payroll"}),
        read("Payroll", "sb1"), ("describe_model", {"sandbox": "sb1"}), ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        read("Payroll"), ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        read("Payroll"), read("Copy"), ("describe_model", {}),
    ]


def test_cube_deletes_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), cube_calls(), guard=False)


def test_a_deleted_cube_survives_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        sb = call(s, "create_sandbox", name="d")["sandbox"]
        call(s, "delete_cube", sandbox=sb, cube="Copy")
        assert call(s, "delete_cube", sandbox=sb, cube="Payroll")["cells_kept"] == 1
        call(s, "commit_sandbox", sandbox=sb)
    finally:
        s.close()
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert call(s, "read_cells", cube="Payroll", cells=[BUDGET]).get("error"), checkpoint
            assert [c["name"] for c in call(s, "describe_model")["cubes"]] == ["#_Month", "#_Employee"]
        finally:
            s.close()
    s = RustServer(binary, engine, durable=True)
    try:
        rv = call(s, "create_sandbox", name="back", revert_version=1)["sandbox"]
        call(s, "commit_sandbox", sandbox=rv)
        assert call(s, "read_cells", cube="Payroll", cells=[BUDGET])["cells"][0]["value"] == "1.00"
    finally:
        s.close()


def dimension_calls():
    return [
        ("create_sandbox", {"name": "d"}),
        ("delete_dimension", {"sandbox": "sb1", "dimension": "Employee"}),  # cubes use it
        ("delete_dimension", {"sandbox": "sb1", "dimension": "#_Employee_"}),
        ("delete_dimension", {"sandbox": "sb1", "dimension": "Nope"}),
        ("delete_dimension", {"sandbox": "sb1", "dimension": "spare"}),
        ("search_elements", {"sandbox": "sb1", "query": "A", "dimension": "Spare"}),
        ("add_cube", {"sandbox": "sb1", "cube": {"name": "New", "dimensions": ["Spare", "Version"]}}),
        ("delete_cube", {"sandbox": "sb1", "cube": "Copy"}), ("delete_cube", {"sandbox": "sb1", "cube": "Payroll"}),
        ("delete_dimension", {"sandbox": "sb1", "dimension": "Employee"}),
        ("describe_model", {"sandbox": "sb1"}), ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("describe_model", {}), read("Payroll"),
        ("read_cells", {"cube": "#_Employee", "cells": [{"Employee": "E2", "#_Employee_": "Monthly Salary"}]}),
    ]


def test_dimension_deletes_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), dimension_calls(), guard=False)


def attribute_calls():
    year = lambda sb=None: ("read_cells", {"cube": "#_Month", "cells": [{"Month": "Jul-26", "#_Month_": "Year"}], **({"sandbox": sb} if sb else {})})  # noqa: E731
    return [
        ("create_sandbox", {"name": "a"}),
        ("delete_attribute", {"sandbox": "sb1", "dimension": "Employee", "attribute": "Monthly Salary"}),  # rule gross reads it
        ("delete_attribute", {"sandbox": "sb1", "dimension": "Month", "attribute": "Nope"}),
        ("delete_attribute", {"sandbox": "sb1", "dimension": "Month", "attribute": "year"}),
        year("sb1"), ("describe_model", {"sandbox": "sb1", "dimension": "Month"}),
        ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": 'rule y for leaves: [Payroll Measure:FTE, Version:Forecast] = if(attr(Month, "Year") = "2026", 1, 0)'}),
        ("read_slice", {"sandbox": "sb1", "cube": "#_Month", "rows": {"dimension": "Month"}, "columns": {"dimension": "#_Month_"}}),
        ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        year(), ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        year(), ("describe_model", {"dimension": "Month"}),
    ]


def test_attribute_deletes_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), attribute_calls(), guard=False)


def test_a_link_in_another_model_holds_an_attribute(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, [("create_sandbox", {"model": "HR", "name": "a"}),
                           ("delete_attribute", {"model": "HR", "sandbox": "sb1", "dimension": "Month", "attribute": "Year"})])
    finally:
        rust.close()


def only_attribute_calls():
    """A dimension's only attribute deleted (Dec 5): its attribute dimension keeps one element,
    deleted, and the standard subset #_Default named it, so the delete was refused."""
    return [
        ("create_sandbox", {"name": "a"}),
        ("add_attribute", {"sandbox": "a", "dimension": "Cost Centre", "name": "Owner", "kind": "text"}),
        ("commit_sandbox", {"sandbox": "a"}),
        ("write_cells", {"cube": "#_Cost Centre", "cells": [{"cell": {"Cost Centre": "CC1", "#_Cost Centre_": "Owner"}, "value": "Ann"}]}),
        ("create_sandbox", {"name": "d"}),
        ("delete_attribute", {"sandbox": "d", "dimension": "Cost Centre", "attribute": "Owner"}),
        ("describe_model", {"sandbox": "d", "dimension": "Cost Centre"}),
        ("commit_sandbox", {"sandbox": "d"}),
        ("describe_model", {"dimension": "Cost Centre"}),
        ("create_sandbox", {"name": "again"}),
        ("add_attribute", {"sandbox": "again", "dimension": "Cost Centre", "name": "Region", "kind": "text"}),
        ("commit_sandbox", {"sandbox": "again"}),
        ("describe_model", {"dimension": "Cost Centre"}),
    ]


def test_a_dimensions_only_attribute_can_be_deleted(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), only_attribute_calls(), guard=False)


def test_a_deleted_only_attribute_survives_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        assert not out["result"].get("isError"), out
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        for tool, args in only_attribute_calls()[:8]:
            call(s, tool, **args)
    finally:
        s.close()
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            d = call(s, "describe_model", dimension="Cost Centre")["dimensions"][0]
            assert not d.get("attributes") and "Owner" not in json.dumps(d)
        finally:
            s.close()
