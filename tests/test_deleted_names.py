# SPDX-License-Identifier: AGPL-3.0-only
"""A deleted object gives up its name (Dec 5, docs/cube-restructure.md B2). A deleted cube,
dimension, element or attribute keeps its id, cells and history, hidden, so a revert brings it
back; but it kept its name, so a new cube 'Copy' was refused ("There is already a cube 'Copy'")
while reads said there was no cube 'Copy'. Now the new object takes the name and the deleted one
moves to a free one ('Copy (deleted)'). The new object starts empty: nothing of the old one leaks
into it. Reverting the delete brings the old one back under its name when that is free, under
rename_to's name when not, and is refused otherwise. The Rust server answers as the reference."""

from __future__ import annotations

import json

from test_delete_objects_8b import BUDGET
from test_rust_delete_objects_8b import model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity

GROSS = {**BUDGET, "Payroll Measure": "Gross Salary"}
E3 = {**BUDGET, "Employee": "E3"}
SMALL = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1"}


def read(cube, cell, sandbox=None):
    return ("read_cells", {"cube": cube, "cells": [cell], **({"sandbox": sandbox} if sandbox else {})})


def calls():
    return [
        ("write_cells", {"cube": "Copy", "cells": [{"cell": GROSS, "value": "5"}]}),          # v1
        ("write_cells", {"cube": "Payroll", "cells": [{"cell": E3, "value": "2"}]}),          # v2
        # a cube
        ("create_sandbox", {"name": "d"}),
        ("delete_cube", {"sandbox": "d", "cube": "Copy"}),
        ("commit_sandbox", {"sandbox": "d"}),                                               # v3
        ("create_sandbox", {"name": "n"}),
        ("add_cube", {"sandbox": "n", "cube": {"name": "copy", "description": "new", "dimensions": ["Version", "Month", "Employee"]}}),
        read("copy", SMALL, "n"),
        ("write_cells", {"sandbox": "n", "cube": "copy", "cells": [{"cell": SMALL, "value": "7"}]}),
        ("diff_sandbox", {"sandbox": "n"}),
        ("commit_sandbox", {"sandbox": "n"}),                                               # v4
        read("copy", SMALL), ("describe_model", {"cube": "copy"}),
        ("create_sandbox", {"name": "back", "revert_version": 3}),                          # 13: refused, 'copy' holds the name
        ("create_sandbox", {"name": "back", "revert_version": 3, "rename_to": {"Copy": "Copy Old"}}),
        ("commit_sandbox", {"sandbox": "back"}),                                            # v5
        read("Copy Old", GROSS), read("copy", SMALL), ("describe_model", {}),
        # a dimension
        ("create_sandbox", {"name": "dd"}),
        ("delete_dimension", {"sandbox": "dd", "dimension": "Spare"}),
        ("commit_sandbox", {"sandbox": "dd"}),                                              # v6
        ("create_sandbox", {"name": "nd"}),
        ("add_dimension", {"sandbox": "nd", "dimension": {"name": "Spare", "description": "new", "hierarchies": {}, "elements": {"X": {}, "Y": {}}}}),
        ("commit_sandbox", {"sandbox": "nd"}),                                              # v7
        ("describe_model", {"dimension": "Spare"}),
        # an element: its old cell does not come back on the new one
        ("create_sandbox", {"name": "de"}),
        ("delete_element", {"sandbox": "de", "dimension": "Employee", "element": "E3"}),
        ("commit_sandbox", {"sandbox": "de"}),                                              # v8
        ("create_sandbox", {"name": "ne"}),
        ("add_elements", {"sandbox": "ne", "dimension": "Employee", "under": "Team B", "elements": ["E3"]}),
        ("commit_sandbox", {"sandbox": "ne"}),                                              # v9
        read("Payroll", E3),
        # an attribute
        ("create_sandbox", {"name": "aa"}),
        ("add_attribute", {"sandbox": "aa", "dimension": "Cost Centre", "name": "Owner", "kind": "text"}),
        ("add_attribute", {"sandbox": "aa", "dimension": "Cost Centre", "name": "Site", "kind": "text"}),
        ("commit_sandbox", {"sandbox": "aa"}),                                              # v10
        ("create_sandbox", {"name": "da"}),
        ("delete_attribute", {"sandbox": "da", "dimension": "Cost Centre", "attribute": "Owner"}),
        ("commit_sandbox", {"sandbox": "da"}),                                              # v11
        ("create_sandbox", {"name": "na"}),
        ("add_attribute", {"sandbox": "na", "dimension": "Cost Centre", "name": "Owner", "kind": "text"}),
        ("commit_sandbox", {"sandbox": "na"}),                                              # v12
        ("describe_model", {"dimension": "Cost Centre"}),
        # renaming onto a deleted cube's name; then the old one back under its own name, once free
        ("create_sandbox", {"name": "r"}),
        ("rename", {"sandbox": "r", "kind": "cube", "from": "copy", "to": "Spare Cube"}),
        ("commit_sandbox", {"sandbox": "r"}),                                               # v13
        ("create_sandbox", {"name": "x"}),
        ("delete_cube", {"sandbox": "x", "cube": "Copy Old"}),
        ("commit_sandbox", {"sandbox": "x"}),                                               # v14
        ("create_sandbox", {"name": "y"}),
        ("add_cube", {"sandbox": "y", "cube": {"name": "Copy Old", "description": "again", "dimensions": ["Version", "Employee"]}}),
        ("rename", {"sandbox": "y", "kind": "cube", "from": "Copy Old", "to": "Plain"}),
        ("commit_sandbox", {"sandbox": "y"}),                                               # v15
        ("create_sandbox", {"name": "z", "revert_version": 14}),
        ("commit_sandbox", {"sandbox": "z"}),                                               # v16
        read("Copy Old", GROSS), ("describe_model", {}),
    ]


def stale_calls():
    """Sandboxes opened before the deletes wrote to the old cube and element; a new cube and
    element took their names since. Refresh drops those writes, saying why; commit refreshes
    first, so it stops once with them listed, then commits. Nothing lands in the new objects."""
    return [
        ("create_sandbox", {"name": "w"}),
        ("write_cells", {"sandbox": "w", "cube": "Copy", "cells": [{"cell": GROSS, "value": "9"}]}),
        ("write_cells", {"sandbox": "w", "cube": "Payroll", "cells": [{"cell": E3, "value": "4"}]}),
        ("create_sandbox", {"name": "v"}),
        ("write_cells", {"sandbox": "v", "cube": "Copy", "cells": [{"cell": GROSS, "value": "8"}]}),
        ("create_sandbox", {"name": "d"}),
        ("delete_cube", {"sandbox": "d", "cube": "Copy"}),
        ("delete_element", {"sandbox": "d", "dimension": "Employee", "element": "E3"}),
        ("commit_sandbox", {"sandbox": "d"}),                                               # v1
        ("create_sandbox", {"name": "n"}),
        ("add_cube", {"sandbox": "n", "cube": {"name": "Copy", "description": "new",
                                               "dimensions": ["Version", "Month", "Employee", "Cost Centre", "Payroll Measure"]}}),
        ("add_elements", {"sandbox": "n", "dimension": "Employee", "under": "Team B", "elements": ["E3"]}),
        ("commit_sandbox", {"sandbox": "n"}),                                               # v2
        ("refresh_sandbox", {"sandbox": "w"}),                                              # 13: drops both
        ("commit_sandbox", {"sandbox": "w"}),                                               # v3, nothing
        ("commit_sandbox", {"sandbox": "v"}),                                               # 15: stops, refreshed
        ("commit_sandbox", {"sandbox": "v"}),                                               # v4
        read("Copy", GROSS), read("Payroll", E3),
    ]


def run_reference(path, script=calls):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(path)
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(script()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    return out


def test_reference_answers(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"))
    errors = [i for i, (e, _) in enumerate(out) if e]
    assert errors == [13], [(i, out[i][1].get("problem")) for i in errors]

    def value(i):
        return out[i][1]["cells"][0]["value"]

    assert value(7) is None and value(11) == "7.00"                     # the new cube starts empty
    assert "Copy" in out[13][1]["problem"] and "rename_to" in out[13][1]["suggestion"]
    assert value(16) == "5.00" and value(17) == "7.00"                  # the old one back, beside the new
    cubes = [c["name"] for c in out[18][1]["cubes"]]
    assert "Copy Old" in cubes and "copy" in cubes and not any("deleted" in c for c in cubes)
    assert out[25][1]["dimensions"][0]["elements_list"] == ["X", "Y"]
    assert value(32) is None                                            # the new E3 is empty
    assert "Owner" in json.dumps(out[43][1]) and "deleted" not in json.dumps(out[43][1])
    assert value(56) == "5.00"                                          # back under its own name, once free


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_reference_drops_writes_to_deleted_objects(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"), stale_calls)
    errors = [i for i, (e, _) in enumerate(out) if e]
    assert errors == [15], [(i, out[i][1].get("problem")) for i in errors]
    assert [d["deleted"] for d in out[13][1]["writes_dropped"]] == [
        "cube 'Copy' was deleted in version 1", "element 'E3' of 'Employee' was deleted in version 1"]
    assert out[13][1]["context"]["sandbox_writes"] == 0
    assert out[14][1]["cells_changed"] == 0
    assert "(cube 'Copy' was deleted in version 1)" in out[15][1]["problem"]
    assert out[16][1]["cells_changed"] == 0
    assert out[17][1]["cells"][0]["value"] is None and out[18][1]["cells"][0]["value"] is None


def test_rust_drops_writes_to_deleted_objects_as_the_reference_does(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), stale_calls(), guard=False)


def test_freed_names_survive_a_restart_and_a_checkpoint(binary, tmp_path):  # noqa: F811
    """After a restart, and after a checkpoint, each object under a freed name holds only its own
    cells (#191's stem~id keeps a new cube's data file apart from the deleted one's), the old cube
    is back under its name, and the retired names stay out of every listing."""
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return out["result"].get("isError"), json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        for i, (tool, args) in enumerate(calls()):
            error, body = call(s, tool, **args)
            assert bool(error) == (i == 13), (i, tool, body)
    finally:
        s.close()

    def value(s, cube, cell):
        error, body = call(s, "read_cells", cube=cube, cells=[cell])
        assert not error, body
        v = body["cells"][0]["value"]
        return None if v is None else float(v)

    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert value(s, "Copy Old", GROSS) == 5
            assert value(s, "Spare Cube", SMALL) == 7
            assert value(s, "Payroll", E3) is None
            model = call(s, "describe_model")[1]
            assert "deleted" not in json.dumps([c["name"] for c in model["cubes"]])
            spare = call(s, "describe_model", dimension="Spare")[1]["dimensions"][0]
            assert spare["elements_list"] == ["X", "Y"]
            assert "deleted" not in json.dumps(call(s, "describe_model", dimension="Cost Centre")[1])
        finally:
            s.close()


def taken_name_calls():
    """A new cube takes a deleted cube's name (by case: 'copy' for 'Copy') while the delete's rename
    is still the sandbox's own. Dec 5: the Rust server mapped the new cube onto the deleted one, a
    cube of other dimensions, so diff_sandbox read a total of the old cube's FTE inputs as the new
    cell's base value (a panic in debug builds). The new cube has no base value anywhere."""
    fte = {**BUDGET, "Employee": "E1", "Payroll Measure": "FTE"}
    return [
        ("write_cells", {"cube": "Copy", "cells": [{"cell": fte, "value": "4"}, {"cell": {**fte, "Cost Centre": "CC2"}, "value": "3"}]}),
        ("create_sandbox", {"name": "d"}), ("delete_cube", {"sandbox": "d", "cube": "Copy"}), ("commit_sandbox", {"sandbox": "d"}),
        ("create_sandbox", {"name": "n"}),
        ("add_cube", {"sandbox": "n", "cube": {"name": "copy", "dimensions": ["Version", "Month", "Employee"]}}),
        ("write_cells", {"sandbox": "n", "cube": "copy", "cells": [{"cell": SMALL, "value": "7"}]}),
        ("diff_sandbox", {"sandbox": "n"}),
        read("copy", SMALL, "n"),
        ("commit_sandbox", {"sandbox": "n"}),
        read("copy", SMALL), ("diff_sandbox", {"sandbox": "n"}),
    ]


def test_rust_keeps_a_new_cube_apart_from_the_deleted_one_whose_name_it_took(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), taken_name_calls(), guard=False)
