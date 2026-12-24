# SPDX-License-Identifier: AGPL-3.0-only
"""Element moves (stage plan 8b) on the Rust server, against the reference: move, reweight,
share, take out, refusals, commit and revert give the same answers; a committed move survives a
restart and a checkpoint."""

from __future__ import annotations

import json

from test_moves_8b import doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity


def model_dir(path, consolidations=False):
    path.mkdir(parents=True)
    (path / "data").mkdir()
    (path / "model.json").write_text(json.dumps(doc(consolidations)))
    rows = "".join(f"Budget,Jul-26,{e},CC1,FTE,1\n" for e in ("E1", "E2", "E3"))
    (path / "data" / "Payroll.csv").write_text("Version,Month,Employee,Cost Centre,Payroll Measure,value\n" + rows)
    return path


def read(*employees, sandbox=None):
    return ("read_cells", {"cube": "Payroll", **({"sandbox": sandbox} if sandbox else {}),
                           "cells": [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "Gross Salary"}
                                     for e in employees]})


EVERY = ("All Employees", "Team A", "Team B", "E1", "E2", "E3")


def move(**a):
    return ("move_element", {"sandbox": "sb1", "dimension": "Employee", **a})


def scripted():
    return [
        read(*EVERY), ("create_sandbox", {"name": "m"}),
        move(element="E2", **{"from": "Team A", "to": "Team B"}),
        read(*EVERY, sandbox="sb1"),
        move(element="e1", **{"from": "Team A", "to": "Team A"}, weight=-1),
        move(element="E3", to="Team A", before="E1"),
        move(element="Team B", **{"from": "All Employees", "to": "Team A"}, weight="1/2"),
        read(*EVERY, sandbox="sb1"),
        ("describe_model", {"sandbox": "sb1", "dimension": "Employee"}),
        ("diff_sandbox", {"sandbox": "sb1"}),
        # refusals
        move(element="E1", to="E2"),
        move(element="Team A", **{"from": "All Employees", "to": "Team B"}),
        move(element="E1", to="Team A"),
        move(element="E1"),
        move(element="E1", **{"from": "Team B", "to": "Team A"}, weight=2),
        move(element="E1", **{"from": "Team A", "to": "Team A"}),
        move(element="E1", **{"from": "Team A", "to": "All Employees"}, before="Nope"),
        move(element="E1", **{"from": "Team A", "to": "All Employees"}, weight="abc"),
        move(element="Nope", to="Team A"),
        move(element="E1", **{"from": "Team A"}, weight=2),
        ("move_element", {"dimension": "Employee", "element": "E1", "to": "Team B"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        read(*EVERY), ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        read(*EVERY), ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "out"}),
        ("move_element", {"sandbox": "sb3", "dimension": "Employee", "element": "E2", "from": "Team A"}),
        ("commit_sandbox", {"sandbox": "sb3"}),
        read(*EVERY), ("describe_model", {"document": True}),
        # a total moved under a new total takes its children along (Web under a new Online)
        ("create_sandbox", {"name": "group"}),
        ("add_elements", {"sandbox": "sb4", "dimension": "Employee", "elements": ["Groups"], "under": "All Employees"}),
        ("move_element", {"sandbox": "sb4", "dimension": "Employee", "element": "Team B", "from": "All Employees", "to": "Groups"}),
        read(*EVERY, "Groups", sandbox="sb4"),
        ("commit_sandbox", {"sandbox": "sb4"}),
        read(*EVERY, "Groups"), ("describe_model", {"document": True}),
    ]


def test_moves_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), scripted(), guard=False)


def test_consolidations_match_reference(binary, tmp_path):  # noqa: F811
    calls = [("create_sandbox", {"name": "m"}), move(element="E2", **{"from": "Team A", "to": "Team B"}, weight="1/2"),
             move(element="E3", to="Team A", before="E1"), read(*EVERY, sandbox="sb1"),
             ("commit_sandbox", {"sandbox": "sb1"}), ("describe_model", {"document": True}),
             ("create_sandbox", {"name": "back", "revert_version": 1}), ("commit_sandbox", {"sandbox": "sb2"}),
             read(*EVERY), ("describe_model", {"document": True})]
    check_parity(binary, model_dir(tmp_path / "m", consolidations=True), calls, guard=False)


def test_a_committed_move_survives_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    tool, args = read(*EVERY)
    s = RustServer(binary, engine, durable=True)
    try:
        sb = call(s, "create_sandbox", name="m")["sandbox"]
        call(s, "move_element", sandbox=sb, dimension="Employee", element="E2", **{"from": "Team A", "to": "Team B"})
        call(s, "commit_sandbox", sandbox=sb)
        before = [c["value"] for c in call(s, tool, **args)["cells"]]
    finally:
        s.close()
    assert before == ["15000.00", "8000.00", "7000.00", "8000.00", "6000.00", "1000.00"]
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in call(s, tool, **args)["cells"]] == before, checkpoint
            rv = call(s, "create_sandbox", name="back", revert_version=1)
            assert rv.get("structure_changes") == 1, rv
            call(s, "discard_sandbox", sandbox=rv["sandbox"])
        finally:
            s.close()
