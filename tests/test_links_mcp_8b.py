# SPDX-License-Identifier: AGPL-3.0-only
"""Links through MCP (stage plan 8b): save_link adds or replaces a link in a sandbox, checked
against its source model by the server; delete_link hides it (refused while rules read it).
Both are filled on commit and reverted like other structure changes; the Rust server answers
the same as the reference."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import FTE, fte, wages

GROSS = {"name": "Gross", "model": "HR", "cube": "Payroll", "pins": {"Payroll Measure": "Gross Salary"},
         "map": {"Versions": "Version", "Years": {"dimension": "Month", "attribute": "Year"}, "Months": {"dimension": "Month", "attribute": "Month"}}}


def gross(sandbox=None):
    return ("read_cells", {"model": "Gearshop", "cube": "Gross", "cells": [{"Versions": "Budget", "Years": y, "Months": m} for y, m in [("2026", "Jul"), ("All Years", "Total Year")]],
                           **({"sandbox": sandbox} if sandbox else {})})


def b(tool, **a):
    return (tool, {"model": "Gearshop", **a})


def calls():
    return [
        ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
        b("create_sandbox", name="links"),
        b("save_link", sandbox="sb1", link={**GROSS, "model": "Nope"}),
        b("save_link", sandbox="sb1", link={**GROSS, "model": "Gearshop"}),
        b("save_link", sandbox="sb1", link={**GROSS, "cube": "Nope"}),
        b("save_link", sandbox="sb1", link={**GROSS, "pins": {"Payroll Measure": "Nope"}}),
        b("save_link", sandbox="sb1", link={**GROSS, "map": {"Nope": "Version"}}),
        b("save_link", sandbox="sb1", link={**GROSS, "name": "P_L"}),
        b("save_link", sandbox="sb1", link=GROSS),
        gross("sb1"),
        b("delete_link", sandbox="sb1", link="Payroll Link"),  # a rule reads it
        b("delete_link", sandbox="sb1", link="Nope"),
        b("diff_sandbox", sandbox="sb1"),
        b("commit_sandbox", sandbox="sb1"),
        gross(), b("describe_model", cube="Gross"),
        ("create_sandbox", {"model": "HR", "name": "back"}),
        ("save_link", {"model": "HR", "sandbox": "sb1", "link": {"name": "Back", "model": "Gearshop", "cube": "P_L", "map": {"Version": "Versions"}}}),
        b("create_sandbox", name="replace"),
        b("save_link", sandbox="sb2", link={**GROSS, "pins": {"Payroll Measure": "FTE"}}),
        b("save_rule", sandbox="sb2", cube="P_L", name="wages", delete=True),
        b("delete_link", sandbox="sb2", link="Payroll Link"),
        b("commit_sandbox", sandbox="sb2"),
        gross(), wages(), b("describe_model", document=True),
        b("create_sandbox", name="undo", revert_version=2),
        b("diff_sandbox", sandbox="sb3"),
        b("commit_sandbox", sandbox="sb3"),
        gross(), wages(), b("describe_model", document=True),
        b("create_sandbox", name="undo2", revert_version=1),
        b("commit_sandbox", sandbox="sb4"),
        gross(), b("describe_model"),
    ]


def test_reference_answers(tmp_path):
    from test_rust_links_4b5 import folder
    from test_models_8a6b import py_handle
    _, py = folder(tmp_path)
    out = []
    for i, (tool, args) in enumerate(calls()):
        r = py_handle(py, {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        text = json.loads(r["result"]["content"][0]["text"])
        out.append((tool, r["result"]["isError"], text))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == [2, 3, 4, 5, 6, 7, 10, 11, 17], [(i, out[i][0], out[i][2].get("problem")) for i in range(len(out)) if out[i][1] != (i in (2, 3, 4, 5, 6, 7, 10, 11, 17))]
    assert [c["value"] for c in out[9][2]["cells"]] == [None, None]  # empty in the sandbox
    assert [c["value"] for c in out[14][2]["cells"]] == ["11000.00", "19000.00"]  # filled on commit
    assert [c["value"] for c in out[23][2]["cells"]] == ["1.50", "2.50"]  # replaced: FTE
    assert [l.get("deleted") for l in out[25][2]["document"]["links"]] == [True, None]  # Payroll Link hidden, Gross kept
    assert [c["value"] for c in out[29][2]["cells"]] == ["11000.00", "19000.00"]  # reverted: Gross Salary again
    assert out[32][2]["structure_skipped"] == [{"link": "Gross"}]  # changed again later: a revert leaves it
    assert [c["value"] for c in out[34][2]["cells"]] == ["11000.00", "19000.00"]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, calls())
    finally:
        rust.close()


def test_a_saved_link_survives_a_restart(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path)

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = FolderServer(binary, root, durable=True)
    try:
        call(s, "write_cells", model="HR", cube="Payroll", cells=[fte(*f) for f in FTE])
        sb = call(s, "create_sandbox", model="Gearshop", name="l")["sandbox"]
        call(s, "save_link", model="Gearshop", sandbox=sb, link=GROSS)
        call(s, "commit_sandbox", model="Gearshop", sandbox=sb)
        tool, args = gross()
        before = [c["value"] for c in call(s, tool, **args)["cells"]]
    finally:
        s.close()
    assert before == ["11000.00", "19000.00"]
    s = FolderServer(binary, root, durable=True)
    try:
        assert [c["value"] for c in call(s, tool, **args)["cells"]] == before
    finally:
        s.close()
