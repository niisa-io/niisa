# SPDX-License-Identifier: AGPL-3.0-only
"""A cube's type_dimensions through set_metadata (Dec 5, docs/cube-restructure.md G1). An element's
type sets cell types only in cubes whose type_dimensions list its dimension; agents could give
them only in add_cube, so on a cube made without them set_metadata answered "set" and no cell
changed. Now set_metadata takes type_dimensions for a cube (cells retype as type changes do), and
an element type that no cube uses comes with a warning. The Rust server answers as the reference."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir  # the payroll model, no type_dimensions
from test_rust_server import check_parity

CELLS = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"} for e in ("E1", "E2")]
EL = {"dimension": "Payroll Measure", "element": "FTE"}


def fte(sandbox, *values):
    return ("write_cells", {"sandbox": sandbox, "cube": "Payroll", "cells": [{"cell": c, "value": v} for c, v in zip(CELLS, values)]})


def read(sandbox=None):
    return ("read_cells", {"cube": "Payroll", "cells": CELLS, **({"sandbox": sandbox} if sandbox else {})})


def meta(sandbox, **a):
    return ("set_metadata", {"sandbox": sandbox, **a})


def calls():
    return [
        read(), ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "w"}),
        meta("w", **EL, type="fixed(4)"),                                   # warns: no cube takes types from Payroll Measure
        fte("w", "1.2345", "0.5"),                                          # refused: still fixed(2)
        meta("w", cube="Payroll", type_dimensions=["payroll measure"]),
        fte("w", "1.2345", "0.5"),
        meta("w", **EL, type="fixed(4)"),                                   # no warning now
        read("w"), ("diff_sandbox", {"sandbox": "w"}),
        ("commit_sandbox", {"sandbox": "w"}),
        read(), ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "bad"}),
        meta("bad", cube="Payroll", type_dimensions="Payroll Measure"),
        meta("bad", cube="Payroll", type_dimensions=["Nope"]),
        meta("bad", cube="Payroll", type_dimensions=["Payroll Measure", "Payroll Measure"]),
        meta("bad", cube="Payroll", type_dimensions=[1]),
        meta("bad", **EL, type_dimensions=["Payroll Measure"]),
        ("discard_sandbox", {"sandbox": "bad"}),
        ("create_sandbox", {"name": "off"}),
        meta("off", cube="Payroll", type_dimensions=[]),                     # 1.2345 back to fixed(2): refused
        meta("off", cube="Payroll", type_dimensions=[], round=True),
        read("off"), ("diff_sandbox", {"sandbox": "off"}),
        ("commit_sandbox", {"sandbox": "off"}),
        read(), ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "undo", "revert_version": 2}),
        ("commit_sandbox", {"sandbox": "undo"}),
        read(), ("describe_model", {"cube": "Payroll"}),
    ]


def run_reference(path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(path)
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    return out


def test_reference_answers(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"))
    errors = [i for i, (e, _) in enumerate(out) if e]
    assert errors == [4, 14, 15, 16, 17, 18, 21], [(i, out[i][1].get("problem")) for i in errors]

    def values(i):
        return [c["value"] for c in out[i][1]["cells"]]

    assert "No cube takes cell types from 'Payroll Measure'" in out[3][1]["warnings"][0]
    assert "more decimals" in out[4][1]["problem"]
    assert "warnings" not in out[7][1]
    assert values(8) == ["1.2345", "0.5000"] and values(11) == values(8)
    assert values(23) == ["1.23", "0.50"] and values(26) == values(23)
    assert values(30) == ["1.2345", "0.5000"]  # the narrowing reverted


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_type_dimensions_survive_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        for tool, args in calls()[:12]:
            run(s, tool, args)
    finally:
        s.close()
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            tool, args = read()
            assert [c["value"] for c in run(s, tool, args)["cells"]] == ["1.2345", "0.5000"]
            if checkpoint:
                w = run(s, "write_cells", {"cube": "Payroll", "cells": [{"cell": CELLS[1], "value": "0.5000"}, {"cell": CELLS[0], "value": "2.3456"}]})
                assert not w.get("error"), w  # still fixed(4) after the restart
        finally:
            s.close()
