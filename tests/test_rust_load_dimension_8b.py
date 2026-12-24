# SPDX-License-Identifier: AGPL-3.0-only
"""load_dimension (stage plan 8b) on the Rust server, against the reference: rows and files
(CSV and Parquet), adds, a second parent, moves, deletes, dry runs, a new dimension, refusals and
a revert give the same answers."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import EVERY, model_dir, read
from test_rust_server import Api, RustServer, check_parity, export_dir, load_model_dir, mcp_server, py_handle


def ld(**a):
    return ("load_dimension", {"dimension": "Employee", **a})


def calls():
    salary = lambda e: ("read_cells", {"cube": "#_Employee", "cells": [{"Employee": e, "#_Employee_": "Monthly Salary"}]})  # noqa: E731
    return [
        ld(rows=[{"element": "E2", "parent": "Team B"}], dry_run=True),
        ld(file="staff.csv"),
        read(*EVERY), salary("E4"), ("describe_model", {"document": True}),
        ld(file="staff.parquet", move=True),
        read(*EVERY), ("describe_model", {"dimension": "Employee"}),
        ld(rows=[{"element": e} for e in ("All Employees", "Team A", "Team B", "Team C", "E1", "E3", "E4", "E5")], delete=True),
        ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 3}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("describe_model", {"document": True}),
        ("load_dimension", {"dimension": "Region", "rows": [{"element": "World", "Code": "W"}, {"element": "AU", "parent": "World", "Code": "A"}]}),
        ("describe_model", {"dimension": "Region"}),
        ld(rows=[{"parent": "Team A"}]),
        ld(rows=[{"element": "E9", "parent": "E9"}]),
        ld(rows=[{"element": "E9", "parent": "E1"}]),
        ld(),
        ld(rows=[{"element": "E9"}], dry_run=True, sandbox="sb1"),
        ld(file="nope.csv"),
    ]


def test_load_dimension_matches_reference(binary, tmp_path, monkeypatch):  # noqa: F811
    import pyarrow as pa
    import pyarrow.parquet as pq
    imp = tmp_path / "import"
    imp.mkdir()
    (imp / "staff.csv").write_text("element,parent,weight,Monthly Salary\nE4,Team B,,2000\nTeam C,All Employees,,\nE5,Team C,,500\nE1,Team A,,8000\n")
    pq.write_table(pa.table({"element": ["E2", "E3"], "parent": ["Team C", "Team C"], "weight": ["1", "0.5"]}), imp / "staff.parquet")
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imp))
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def grouped_calls():
    """New elements under existing parents go in one step for each parent: elements with two parents
    (in either order), new totals below existing ones, weights, types, an element under its new total
    and beside it, standalone leaves around a new top, and refusals that must leave nothing behind."""
    doc = ("describe_model", {"document": True})
    return [
        ld(rows=[{"element": f"N{i}", "parent": ("Team A", "Team B")[i % 2], "weight": ("", "2", "-1")[i % 3]} for i in range(12)]), doc,
        # under B first through another element; its own rows name A, then B; it has children of its own
        ld(rows=[{"element": "X1", "parent": "Team B"}, {"element": "T1", "parent": "Team A"}, {"element": "T1", "parent": "Team B", "weight": "0.5"},
                 {"element": "K1", "parent": "T1"}, {"element": "K2", "parent": "T1", "weight": "-1"}]), doc, read(*EVERY),
        # K3 under a new total and also beside it, the total first and then the child first
        ld(rows=[{"element": "T2", "parent": "Team A"}, {"element": "K3", "parent": "T2"}, {"element": "K3", "parent": "Team A"}]), doc,
        ld(rows=[{"element": "K4", "parent": "Team B"}, {"element": "T3", "parent": "Team B"}, {"element": "K4", "parent": "T3"}]), doc,
        ld(rows=[{"element": "S1"}, {"element": "S2"}, {"element": "Top"}, {"element": "S3", "parent": "Top"}, {"element": "E1", "parent": "Top"}, {"element": "S4"}, {"element": "S5"}]), doc,
        ld(rows=[{"element": "P1", "parent": "Team A", "Monthly Salary": "5"}, {"element": "P2", "parent": "E1"}]), doc,
        # types, under a parent and standing alone
        ld(rows=[{"element": "Y1", "parent": "Team A", "weight": "0", "type": "text"}, {"element": "Y2", "parent": "Team A", "type": "fixed(3)"}, {"element": "Y3", "type": "text"},
                 {"element": "Y4", "type": "fixed(3)"}, {"element": "Y5", "parent": "Team B"}]), doc, ("describe_model", {"dimension": "Employee"}),
        # one parent however it is spelled: one step
        ld(rows=[{"element": f"V{i}", "parent": ("team a", "Team A", "TEAM  A")[i % 3]} for i in range(6)]), doc,
        ld(rows=[{"element": f"P{i}", "parent": "Team A", "Monthly Salary": str(i)} for i in range(1500)]), read(*EVERY),
        ("read_cells", {"cube": "#_Employee", "cells": [{"Employee": f"P{i}", "#_Employee_": "Monthly Salary"} for i in (0, 1, 999, 1000, 1499)]}),
        ("write_cells", {"cube": "#_Employee", "cells": [{"cell": {"Employee": "P1", "#_Employee_": "Monthly Salary"}, "value": 1}] * 1001}),
        ld(rows=[{"element": "A1", "parent": "Team B", "Nick": "one"}, {"element": "A2", "parent": "Team B", "Nick": "two"}]),
        ("create_sandbox", {"name": "undo", "revert_version": 1}), doc,
    ]


def test_grouped_adds_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), grouped_calls(), guard=False)


def alias_calls():
    """A clash among aliases is refused whether it is in one load or across loads, also in a
    dimension with many other attribute values."""
    n = 1200
    doc = ("describe_model", {"dimension": "Employee"})
    return [
        ("create_sandbox", {}),
        ("add_attribute", {"sandbox": "sb1", "dimension": "Employee", "name": "Code", "kind": "alias"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ld(rows=[{"element": f"Q{i}", "parent": "Team A", "Code": f"c{i}", "Note": f"n{i}"} for i in range(n)]),
        ("read_cells", {"cube": "#_Employee", "cells": [{"Employee": "c7", "#_Employee_": "Note"}]}),
        ld(rows=[{"element": "R1", "parent": "Team A", "Code": "c5"}]),  # taken
        ld(rows=[{"element": "R1", "parent": "Team A", "Code": "E1"}]),  # an element's name
        ld(rows=[{"element": "R1", "parent": "Team A", "Code": "same"}, {"element": "R2", "parent": "Team A", "Code": "same"}]),
        ld(rows=[{"element": "R1", "parent": "Team A", "Code": "new", "Note": "c5"}]), doc,
        ("write_cells", {"cube": "#_Employee", "cells": [{"cell": {"Employee": "Q1", "#_Employee_": "Code"}, "value": "c2"}]}),
        ("write_cells", {"cube": "#_Employee", "cells": [{"cell": {"Employee": "Q1", "#_Employee_": "Note"}, "value": "c2"}]}),
        ld(rows=[{"element": "Q1", "Code": "c2"}, {"element": "Q2", "Code": "c1"}]),  # swapped in one load
    ]


def test_aliases_in_a_load_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), alias_calls(), guard=False)


def test_aliases_of_an_attribute_added_in_the_sandbox_match_reference(binary, tmp_path):  # noqa: F811
    """The kind of an attribute is read as the sandbox has it, not as committed."""
    inside = lambda *rows: ("load_dimension", {"dimension": "Employee", "sandbox": "sb1", "rows": list(rows)})  # noqa: E731
    check_parity(binary, model_dir(tmp_path / "m"), [
        ("create_sandbox", {}),
        ("add_attribute", {"sandbox": "sb1", "dimension": "Employee", "name": "Code", "kind": "alias"}),
        inside({"element": "Q1", "parent": "Team A", "Code": "c1"}, {"element": "Q2", "parent": "Team A", "Code": "c2"}),
        inside({"element": "Q3", "parent": "Team A", "Code": "c1"}),
        ("write_cells", {"sandbox": "sb1", "cube": "#_Employee", "cells": [{"cell": {"Employee": "Q2", "#_Employee_": "Code"}, "value": "c1"}]}),
        ("validate_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ld(rows=[{"element": "Q4", "parent": "Team A", "Code": "c2"}]),
    ], guard=False)


def test_a_large_load_takes_few_steps_and_little_time(binary, tmp_path):  # noqa: F811
    """Every step replays the structure, so the steps must not grow with the elements, and neither
    may the time for each. 20,000 took hours as a step each; the bound is far above what it takes now."""
    import time
    s = RustServer(binary, export_dir(model_dir(tmp_path / "m")))

    def call(tool, args):
        m = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
        assert not m["isError"], m
        return json.loads(m["content"][0]["text"])
    try:
        took = []
        for n in (1_000, 20_000):
            start = time.monotonic()
            r = call("load_dimension", {"dimension": "Employee", "rows": [
                {"element": f"L{n}-{i}", "parent": ("Team A", "Team B")[i % 2], "Note": f"note {i}", "Grade": f"g{i % 9}"} for i in range(n)]})
            took.append(time.monotonic() - start)
            assert r["elements_added"] == n and r["attribute_values"] == 2 * n, r
            assert r["steps"] <= 5, r["steps"]
        assert took[1] < 20, took
    finally:
        s.close()


def test_children_matched_by_name_match_reference(binary, tmp_path):  # noqa: F811
    """After many children are added in one step: reweight, move, share, delete and refuse a second
    time, with lines added after a child in the middle, on outlines and on consolidations."""
    for consolidations in (False, True):
        sb = {"sandbox": "sb2", "dimension": "Employee"}
        doc = ("describe_model", {"document": True})
        calls = [
            ld(rows=[{"element": f"C{i}", "parent": "Team A"} for i in range(30)]), doc,
            ("create_sandbox", {}),
            ("add_elements", {**sb, "under": "Team A", "after": "C3", "elements": ["M1", "-M2", "M3"]}),
            ("add_elements", {**sb, "under": "Team A", "elements": ["C4"]}),
            ("add_elements", {**sb, "under": "Team B", "elements": ["New", "  C5"]}),
            ("move_element", {**sb, "element": "C7", "from": "Team A", "to": "Team A", "weight": -1}),
            ("move_element", {**sb, "element": "C9", "from": "Team A", "to": "Team B"}),
            ("move_element", {**sb, "element": "C1", "from": "Team A", "to": "Team A", "before": "C20"}),
            ("move_element", {**sb, "element": "C2", "to": "Team B", "before": "E3"}),
            ("delete_element", {**sb, "element": "C11"}),
            ("diff_sandbox", {"sandbox": "sb2"}), ("validate_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}),
            doc, read(*EVERY),
            ld(rows=[{"element": f"C{i}", "parent": "Team B", "weight": "2"} for i in range(12, 16)], move=True), doc,
        ]
        path = model_dir(tmp_path / str(consolidations), consolidations)
        check_parity(binary, path, calls, guard=False)
        # Guard against a vacuous pass: only the second C4 and the shared C5 are refused.
        reference = mcp_server.Server(Api(*load_model_dir(path)))
        refused = [i for i, (tool, args) in enumerate(calls) if py_handle(reference, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]["isError"]]
        assert refused == [4, 5]


def test_a_document_that_changes_children_is_refused_as_the_reference_does(binary, tmp_path):  # noqa: F811
    """Children matched by name when the document, not a move, reweights, drops and adds them."""
    path = model_dir(tmp_path / "m", True)
    changed = json.loads((path / "model.json").read_text())
    employee = changed["dimensions"][2]["consolidations"]
    employee["Team A"], employee["Team B"] = [["E2", -1], "N1", "E3"], [["N2", 2]]
    check_parity(binary, path, [("create_sandbox", {}), ("apply_model_document", {"sandbox": "sb1", "document": changed}),
                                ("diff_sandbox", {"sandbox": "sb1"})], guard=False)


def test_several_new_attributes_in_one_load_match_reference(binary, tmp_path):  # noqa: F811
    """A load's new attributes go in one rebuild (Nov 28: six took 54 s on niisa-retail, a rebuild
    each): the same answers as the reference, one at a time, including values, an existing
    attribute beside them, a dry run, a sandbox, and a column named twice."""
    doc = ("describe_model", {"document": True})
    cols = lambda i: {"Code": f"C{i}", "Band": str(i % 3), "Grade": "x" * (i % 2 + 1), "Monthly Salary": str(100 + i)}  # noqa: E731
    rows = [{"element": e, **cols(i)} for i, e in enumerate(("E1", "E2", "E3", "E4"))]
    salary = ("read_cells", {"cube": "#_Employee", "cells": [{"Employee": e, "#_Employee_": a} for e in ("E1", "E4") for a in ("Code", "Band", "Grade", "Monthly Salary")]})
    check_parity(binary, model_dir(tmp_path / "m"), [
        ld(rows=rows, dry_run=True), doc,
        ld(rows=rows), doc, salary, ("describe_model", {"dimension": "Employee"}),
        ("create_sandbox", {"name": "s"}),
        ld(rows=[{"element": "E1", "Office": "Syd", "Desk": "4"}], sandbox="sb2"), ("diff_sandbox", {"sandbox": "sb2"}),
        ld(rows=[{"element": "E1", "Floor": "1", "floor": "2"}]), doc,
        ("create_sandbox", {"name": "undo", "revert_version": 1}), doc,
    ], guard=False)
