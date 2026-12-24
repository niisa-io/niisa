# SPDX-License-Identifier: AGPL-3.0-only
"""Agent-trial findings F8 and F14, on the Rust server against the reference.

F8: a sandbox can be referred to by the name given to create_sandbox (sandbox, from_sandbox,
against), matched like element names; ids win over names; a name two open sandboxes share is
refused with their ids. Answers always show ids.

F14: read_slice's compare_with echo leaves out the rows' dimension, which each row compares with
itself."""

from __future__ import annotations

import json

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

CELL = {"Entity": "AU01", "Account": "Services", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD",
        "Measure": "Local Amt"}


def write(sandbox, value):
    return ("write_cells", {"sandbox": sandbox, "cube": "Finance", "cells": [{"cell": CELL, "value": value}]})


def calls():
    c = [("create_sandbox", {"name": "Plan A"}),          # sb1
         write("plan  a", 7),                              # by name, matched like element names
         ("diff_sandbox", {"sandbox": "Plan A"}),
         ("read_cells", {"cube": "Finance", "cells": [CELL], "sandbox": "PLAN A"}),
         ("create_sandbox", {"name": "Copy", "from_sandbox": "Plan A"}),  # sb2
         ("diff_sandbox", {"sandbox": "Copy", "against": "Plan A", "cube": "Finance", "cells": [CELL]}),
         ("create_sandbox", {"name": "sb1"}),              # sb3, named like sb1's id: the id wins
         ("diff_sandbox", {"sandbox": "sb1"}),
         ("create_sandbox", {"name": "Plan A"}),           # sb4: now two open sandboxes are named Plan A
         write("Plan A", 8),
         ("commit_sandbox", {"sandbox": "plan a"}),
         ("discard_sandbox", {"sandbox": "sb4"}),
         ("commit_sandbox", {"sandbox": "Plan A"}),        # one again: commits sb1
         ("refresh_sandbox", {"sandbox": "Copy"}),
         ("validate_sandbox", {"sandbox": "copy"}),
         ("discard_sandbox", {"sandbox": "Copy"}),
         ("diff_sandbox", {"sandbox": "Copy"}),            # closed: the usual error
         ("diff_sandbox", {"sandbox": "Nobody"}),
         ("save_subset", {"sandbox": "sb1", "dimension": "Entity", "name": "Mine", "definition": {"picklist": {"elements": ["AU01"]}}}),
         ("describe_model", {"sandbox": "sb1"}),
         ("discard_sandbox", {"sandbox": "sb1"})]
    # F14: the echo names only what the comparison changes.
    rows = {"dimension": "Entity", "parent": "Group"}
    c += [("read_slice", {"cube": "Finance", "rows": rows, "filter": {k: v for k, v in CELL.items() if k != "Entity"}, "compare_with": {"Department": "Sales Dept"}}),
          ("read_slice", {"cube": "Finance", "rows": {"dimension": "Time", "parent": "FY"}, "filter": {k: v for k, v in CELL.items() if k != "Time"},
                          "compare_with": {"Department": "Sales Dept", "Entity": "NZ01"}})]
    return c


def test_sandbox_names_and_compare_echo_match_the_reference(binary, tmp_path):
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), calls(), guard=False)


def test_names_resolve_to_ids_in_the_reference(tmp_path):
    api = Api(*load_model_dir(hand_built_model_dir(tmp_path / "m")))
    server = mcp_server.Server(api)

    def call(tool, **args):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        result = server.handle(msg)["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    sid = call("create_sandbox", name="Plan A")[1]["sandbox"]
    err, body = call("write_cells", sandbox="plan a", cube="Finance", cells=[{"cell": CELL, "value": 7}])
    assert not err and body["context"]["state"] == f"sandbox {sid}"  # answers show the id
    other = call("create_sandbox", name="Plan A")[1]["sandbox"]
    err, body = call("commit_sandbox", sandbox="Plan A")
    assert err and body["error"] == "ApiError" and body["valid_options"] == [sid, other] and "2 open sandboxes" in body["problem"]
    call("discard_sandbox", sandbox=other)
    err, body = call("commit_sandbox", sandbox="Plan A")
    assert not err and body["committed"] == sid and body["cells_changed"] == 1
    rows = {"dimension": "Entity", "parent": "Group"}
    _, body = call("read_slice", cube="Finance", rows=rows, filter={k: v for k, v in CELL.items() if k != "Entity"}, compare_with={"Department": "Sales Dept"})
    assert body["compare_with"] == {"Department": "Sales Dept"}, body["compare_with"]
    assert [r["row"] for r in body["rows"]] and all("compare" in r for r in body["rows"]), body
