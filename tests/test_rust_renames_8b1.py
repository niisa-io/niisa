# SPDX-License-Identifier: AGPL-3.0-only
"""Renames (stage plan 8b.1) on the Rust server, against the reference: the same calls (renames of
every kind, reads under the new names, rewritten rules, refusals, commit and revert) give the
same answers."""

from __future__ import annotations

import json

from test_links_4b5 import hr_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import FTE
from test_rust_server import check_parity

CELL = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "Gross Salary"}


def model_dir(path):
    path.mkdir(parents=True)
    (path / "data").mkdir()
    doc = hr_doc()
    doc["cubes"][0]["rules"].append('rule x for leaves: [Payroll Measure:FTE, Employee:{E1, E2}, Version:Forecast] = '
                                    'Payroll![Version:Budget] * #_Employee![#_Employee_:Monthly Salary] / 8000')
    doc["dimensions"][2]["subsets"] = {"First": {"picklist": {"elements": ["E1"]}}}
    (path / "model.json").write_text(json.dumps(doc))
    rows = "".join(f"{v},{m},{e},{c},FTE,{f}\n" for v, m, e, c, f in FTE if v != "Forecast")
    (path / "data" / "Payroll.csv").write_text("Version,Month,Employee,Cost Centre,Payroll Measure,value\n" + rows)
    return path


def read(cell, sandbox=None):
    return ("read_cells", {"cube": "Payroll", "cells": [cell], **({"sandbox": sandbox} if sandbox else {})})


def renamed(**names):
    out = dict(CELL)
    for old, new in names.items():
        old = old.replace("_", " ")
        out = {(new if k == old else k): v for k, v in out.items()}
    return out


def scripted():
    staff = {**CELL, "Employee": "Ann"}
    after = {"Version": "Budget", "Month": "Jul-26", "Staff": "Ann", "Cost Centre": "CC1", "Measure": "Gross Salary"}
    return [
        read(CELL), ("create_sandbox", {"name": "r"}),
        ("rename", {"sandbox": "sb1", "kind": "element", "dimension": "Employee", "from": "e1", "to": "Ann"}),
        read(staff, "sb1"), read(CELL, "sb1"),
        ("rename", {"sandbox": "sb1", "kind": "attribute", "dimension": "Employee", "from": "Monthly Salary", "to": "Salary"}),
        ("rename", {"sandbox": "sb1", "kind": "dimension", "from": "Employee", "to": "Staff"}),
        ("rename", {"sandbox": "sb1", "kind": "dimension", "from": "Payroll Measure", "to": "Measure"}),
        ("rename", {"sandbox": "sb1", "kind": "cube", "from": "Payroll", "to": "Pay"}),
        ("read_cells", {"sandbox": "sb1", "cube": "Pay", "cells": [after, {**after, "Measure": "FTE", "Version": "Forecast"}]}),
        ("read_cells", {"sandbox": "sb1", "cube": "#_Staff", "cells": [{"Staff": "Ann", "#_Staff_": "Salary"}]}),
        ("describe_model", {"sandbox": "sb1", "cube": "Pay"}),
        ("describe_model", {"sandbox": "sb1", "dimension": "Staff"}),
        ("diff_sandbox", {"sandbox": "sb1"}),
        # refusals
        ("rename", {"sandbox": "sb1", "kind": "element", "dimension": "Staff", "from": "Ann", "to": "E2"}),
        ("rename", {"sandbox": "sb1", "kind": "element", "dimension": "Staff", "from": "Nope", "to": "X"}),
        ("rename", {"sandbox": "sb1", "kind": "element", "from": "Ann", "to": "X"}),
        ("rename", {"sandbox": "sb1", "kind": "dimension", "from": "Staff", "to": "Month"}),
        ("rename", {"sandbox": "sb1", "kind": "cube", "from": "#_Staff", "to": "X"}),
        ("rename", {"sandbox": "sb1", "kind": "cube", "from": "Pay", "to": "Pay"}),
        ("rename", {"sandbox": "sb1", "kind": "hierarchy", "from": "a", "to": "b"}),
        ("rename", {"sandbox": "sb1", "kind": "cube", "from": "", "to": "b"}),
        ("rename", {"kind": "cube", "from": "Pay", "to": "b"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("read_cells", {"cube": "Pay", "cells": [after]}), read(CELL),
        ("describe_model", {"document": True}),
        ("create_sandbox", {"name": "back", "revert_version": 1}),
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        read(CELL), ("describe_model", {"cube": "Payroll"}),
    ]


def test_renames_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), scripted(), guard=False)


def test_a_committed_rename_survives_a_restart(binary, tmp_path):  # noqa: F811
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    after = {"Version": "Budget", "Month": "Jul-26", "Staff": "Ann", "Cost Centre": "CC1", "Payroll Measure": "Gross Salary"}
    s = RustServer(binary, engine, durable=True)
    try:
        sb = call(s, "create_sandbox", name="r")["sandbox"]
        call(s, "rename", sandbox=sb, kind="element", dimension="Employee", **{"from": "E1", "to": "Ann"})
        call(s, "rename", sandbox=sb, kind="dimension", **{"from": "Employee", "to": "Staff"})
        call(s, "rename", sandbox=sb, kind="cube", **{"from": "Payroll", "to": "Pay"})
        call(s, "commit_sandbox", sandbox=sb)
        sb = call(s, "create_sandbox", name="w")["sandbox"]  # data written under the new names after the rename
        call(s, "write_cells", sandbox=sb, cube="Pay", cells=[{"cell": {**after, "Payroll Measure": "FTE", "Month": "Aug-26"}, "value": "0.5"}])
        call(s, "commit_sandbox", sandbox=sb)
        before = call(s, "read_cells", cube="Pay", cells=[after, {**after, "Month": "Aug-26"}])["cells"]
    finally:
        s.close()
    for checkpoint in (False, True):  # restarted from the log, then after folding it into the data files
        if checkpoint:
            import subprocess
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            again = call(s, "read_cells", cube="Pay", cells=[after, {**after, "Month": "Aug-26"}])["cells"]
            assert [c["value"] for c in again] == [c["value"] for c in before] == ["8000.00", "4000.00"], (checkpoint, before, again)
            assert "Staff" in [d["name"] for d in call(s, "describe_model")["dimensions"]]
        finally:
            s.close()


def links_calls():
    from test_rust_links_4b5 import FTE, fte, wages
    hr = lambda **a: ("rename", {"model": "HR", "sandbox": "sb2", **a})  # noqa: E731 (sb1: the direct write)
    gearshop_doc = ("describe_model", {"model": "Gearshop", "document": True})
    link_cell = ("explain_cell", {"model": "Gearshop", "cube": "Payroll Link", "cell": {"Versions": "Budget", "Years": "2026", "Months": "Jul"}})
    return [("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
            wages(), ("create_sandbox", {"model": "HR", "name": "r"}),
            hr(kind="dimension", **{"from": "Month", "to": "Period"}),  # mapped
            hr(kind="element", dimension="Payroll Measure", **{"from": "Gross Salary", "to": "Gross"}),  # pinned
            hr(kind="attribute", dimension="Period", **{"from": "Year", "to": "Cal Year"}),  # mapped attribute
            hr(kind="cube", **{"from": "Payroll", "to": "Pay"}),  # the cube it reads
            hr(kind="element", dimension="Employee", **{"from": "E1", "to": "Ann"}),  # not read
            wages(),  # Gearshop still reads HR's base until the commit
            ("commit_sandbox", {"model": "HR", "sandbox": "sb2"}),
            wages(), gearshop_doc, link_cell, ("describe_model", {"model": "Gearshop", "cube": "Payroll Link"}),
            ("write_cells", {"model": "HR", "cube": "Pay", "cells": [{"cell": {"Version": "Budget", "Period": "Jul-26", "Employee": "Ann", "Cost Centre": "CC1", "Payroll Measure": "FTE"}, "value": "0.5"}]}),
            wages(),  # the link follows HR's commits under the new names
            ("create_sandbox", {"model": "HR", "name": "back", "revert_version": 2}),
            ("commit_sandbox", {"model": "HR", "sandbox": "sb4"}),
            wages(), gearshop_doc,
            ("create_sandbox", {"model": "Gearshop", "name": "undo links", "revert_version": 1}),  # Gearshop's own revert of the relink
            ("diff_sandbox", {"model": "Gearshop", "sandbox": "sb3"})]


def test_links_in_other_models_follow_a_rename(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, links_calls())
    finally:
        rust.close()


def test_followed_links_survive_a_restart(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import FTE, folder, fte, wages
    root, _ = folder(tmp_path)

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = FolderServer(binary, root, durable=True)
    try:
        call(s, "write_cells", model="HR", cube="Payroll", cells=[fte(*f) for f in FTE])
        sb = call(s, "create_sandbox", model="HR", name="r")["sandbox"]
        call(s, "rename", model="HR", sandbox=sb, kind="dimension", **{"from": "Month", "to": "Period"})
        call(s, "rename", model="HR", sandbox=sb, kind="cube", **{"from": "Payroll", "to": "Pay"})
        assert call(s, "commit_sandbox", model="HR", sandbox=sb)["links_followed"][0]["model"] == "Gearshop"
        tool, args = wages()
        before = [c["value"] for c in call(s, tool, **args)["cells"]]
    finally:
        s.close()
    s = FolderServer(binary, root, durable=True)
    try:
        assert [c["value"] for c in call(s, tool, **args)["cells"]] == before and before[0] is not None
        link = call(s, "describe_model", model="Gearshop", document=True)["document"]["links"][0]
        assert link["cube"] == "Pay" and link["map"]["Years"]["dimension"] == "Period"
    finally:
        s.close()


def reused_name_script():
    """A cube renamed, then a new cube made under its old name (Dec 4, niisa-travel: "Trip Plan"
    renamed "Trip Plan Old", a new "Trip Plan" made): every later structure change moved the new
    cube's cells into the renamed one, by its old name (a panic when the dimension counts differ).
    Then the changes an agent makes to a hierarchy: a leaf made a total with children under it
    (its inputs moved to one), elements moved to other parents, a new hierarchy over them."""
    new_cell = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1"}
    return [
        read(CELL),
        ("create_sandbox", {"name": "old"}),
        ("rename", {"sandbox": "sb1", "kind": "cube", "from": "Payroll", "to": "Payroll Old"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {"name": "new"}),
        ("add_cube", {"sandbox": "sb2", "cube": {"name": "Payroll", "description": "made after the rename",
                                                 "dimensions": ["Version", "Month", "Employee", "Cost Centre"]}}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("write_cells", {"cube": "Payroll", "cells": [{"cell": new_cell, "value": "7"}]}),
        ("create_sandbox", {"name": "shape"}),
        ("add_elements", {"sandbox": "sb3", "dimension": "Employee", "elements": ["E3"], "under": "All Employees"}),
        ("read_cells", {"sandbox": "sb3", "cube": "Payroll", "cells": [new_cell]}),
        ("read_cells", {"sandbox": "sb3", "cube": "Payroll Old", "cells": [CELL, {**CELL, "Payroll Measure": "FTE"}]}),
        # a leaf made a total: E1's inputs move to E1a
        ("add_elements", {"sandbox": "sb3", "dimension": "Employee", "elements": ["E1a", "E1b"], "under": "E1", "move_to": "E1a"}),
        ("read_cells", {"sandbox": "sb3", "cube": "Payroll", "cells": [new_cell, {**new_cell, "Employee": "E1a"}]}),
        ("read_cells", {"sandbox": "sb3", "cube": "Payroll Old", "cells": [{**CELL, "Payroll Measure": "FTE"}, {**CELL, "Employee": "E1a", "Payroll Measure": "FTE"}]}),
        # moves: E2 under E1, E3 out of All Employees and back under E1b
        ("move_element", {"sandbox": "sb3", "dimension": "Employee", "element": "E2", "from": "All Employees", "to": "E1"}),
        ("add_elements", {"sandbox": "sb3", "dimension": "Employee", "elements": ["E1c"], "under": "E1b", "move_to": "E1c"}),
        ("move_element", {"sandbox": "sb3", "dimension": "Employee", "element": "E3", "from": "All Employees", "to": "E1b"}),
        ("add_elements", {"sandbox": "sb3", "dimension": "Employee", "hierarchy": "Teams", "elements": ["All Teams", "  E2", "  E3"]}),
        ("describe_model", {"sandbox": "sb3", "dimension": "Employee"}),
        ("read_cells", {"sandbox": "sb3", "cube": "Payroll", "cells": [{**new_cell, "Employee": e} for e in ["All Employees", "E1", "E1a", "E1b", "E2", "All Teams"]]}),
        ("read_cells", {"sandbox": "sb3", "cube": "Payroll Old", "cells": [{**CELL, "Employee": e, "Payroll Measure": "FTE"} for e in ["All Employees", "E1", "E1a", "E2", "All Teams"]]}),
        ("commit_sandbox", {"sandbox": "sb3"}),
        ("read_cells", {"cube": "Payroll", "cells": [{**new_cell, "Employee": e} for e in ["All Employees", "E1", "E1a", "E2", "All Teams"]]}),
        ("read_cells", {"cube": "Payroll Old", "cells": [{**CELL, "Employee": e, "Payroll Measure": "FTE"} for e in ["All Employees", "E1", "E1a", "E2", "All Teams"]]}),
        ("describe_model", {"dimension": "Employee"}),
    ]


def test_a_cube_made_under_a_renamed_cubes_old_name_keeps_its_cells(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), reused_name_script(), guard=False)


def test_after_a_restart_a_cube_under_a_renamed_cubes_old_name_keeps_its_cells(binary, tmp_path):  # noqa: F811
    """The same as niisa-travel on Dec 4: after a restart the base carries the rename in its
    history, and a sandbox's structure change moved the new cube's cells into the renamed cube
    (here fewer dimensions: they landed there; with more, the call panicked)."""
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        body = json.loads(out["result"]["content"][0]["text"])
        assert out["result"].get("isError") is not True, (tool, body)
        return body

    new_cell = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1"}
    s = RustServer(binary, engine, durable=True)
    try:
        old = call(s, "read_cells", cube="Payroll", cells=[{**CELL, "Payroll Measure": "FTE"}])["cells"][0]["value"]
        assert old is not None
        sb = call(s, "create_sandbox", name="old")["sandbox"]
        call(s, "rename", sandbox=sb, kind="cube", **{"from": "Payroll", "to": "Payroll Old"})
        call(s, "commit_sandbox", sandbox=sb)
        sb = call(s, "create_sandbox", name="new")["sandbox"]
        call(s, "add_cube", sandbox=sb, cube={"name": "Payroll", "description": "made after the rename",
                                              "dimensions": ["Version", "Month", "Employee", "Cost Centre"]})
        call(s, "commit_sandbox", sandbox=sb)
        call(s, "write_cells", cube="Payroll", cells=[{"cell": new_cell, "value": "7"}])
    finally:
        s.close()
    s = RustServer(binary, engine, durable=True)
    try:
        sb = call(s, "create_sandbox", name="shape")["sandbox"]
        call(s, "add_elements", sandbox=sb, dimension="Employee", elements=["E3"], under="All Employees")
        call(s, "add_elements", sandbox=sb, dimension="Employee", elements=["E1a", "E1b"], under="E1", move_to="E1a")
        call(s, "move_element", sandbox=sb, dimension="Employee", element="E2", **{"from": "All Employees", "to": "E1"})
        call(s, "commit_sandbox", sandbox=sb)
        new = [c["value"] for c in call(s, "read_cells", cube="Payroll", cells=[{**new_cell, "Employee": e} for e in ["E1a", "E1", "All Employees"]])["cells"]]
        assert new == ["7", "7", "7"] or [float(v) for v in new] == [7, 7, 7], new
        olds = call(s, "read_cells", cube="Payroll Old", cells=[{**CELL, "Employee": "E1a", "Payroll Measure": "FTE"}])["cells"][0]["value"]
        assert olds == old, (olds, old)
    finally:
        s.close()


def test_an_element_moved_then_renamed_matches_reference(binary, tmp_path):  # noqa: F811
    """Dec 10: an element moved and then renamed in one sandbox was refused ('existing element
    placed under existing total'): the check looked for the move under the element's new name."""
    team = {**CELL, "Employee": "Team"}
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["Team"], "under": "All Employees"}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["N2"], "under": "Team"}),
             ("commit_sandbox", {"sandbox": "sb1"}), ("create_sandbox", {}),
             ("move_element", {"sandbox": "sb2", "dimension": "Employee", "element": "N2", "to": "All Employees"}),
             ("rename", {"sandbox": "sb2", "kind": "element", "dimension": "Employee", "from": "N2", "to": "N2r"}),
             ("move_element", {"sandbox": "sb2", "dimension": "Employee", "element": "E2", "from": "All Employees", "to": "Team"}),
             ("rename", {"sandbox": "sb2", "kind": "element", "dimension": "Employee", "from": "E2", "to": "Bob"}),
             read(team, "sb2"), read({**CELL, "Employee": "Bob"}, "sb2"), ("diff_sandbox", {"sandbox": "sb2"}),
             ("commit_sandbox", {"sandbox": "sb2"}), read(team), read({**CELL, "Employee": "Bob"}),
             ("describe_model", {"dimension": "Employee"})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)
    # and neither refused: the reference alone, every call answered
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    from test_rust_server import py_handle
    py = mcp_server.Server(Api(*load_model_dir(model_dir(tmp_path / "m2"))))
    for i, (tool, args) in enumerate(calls, start=1):
        r = py_handle(py, {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        assert not r["result"]["isError"], (tool, r["result"]["content"][0]["text"])
