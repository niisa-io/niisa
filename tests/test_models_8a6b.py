# SPDX-License-Identifier: AGPL-3.0-only
"""Several models in one server (stage plan 8a.6b): every tool takes model, describe_model without
it lists the models, create_model and rename_model. The Rust server on a models folder against
the reference, call for call; then restarts keep created and renamed models."""

from __future__ import annotations

import json
import subprocess

from test_agent_speed_8a5c import as_batch
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import F, model_dir
from test_rust_server import RustServer, py_handle, same
from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from niisa_ref.model import Model

EMPTY = {"format": 1, "name": "Empty", "dimensions": [], "cubes": []}


def folder(tmp_path):
    """A models folder: a_hand (the hand-built model) and b_empty (an empty one, as niisa init makes)."""
    root = tmp_path / "models"
    hand = model_dir(tmp_path)
    export_dir(hand, root / "a_hand" / "engine")
    (root / "b_empty").mkdir(parents=True)
    (root / "b_empty" / "model.json").write_text(json.dumps(EMPTY))
    export_dir(root / "b_empty", root / "b_empty" / "engine")
    model, data = load_model_dir(hand)
    return root, mcp_server.Server(models={model.name: Api(model, data), "Empty": Api(Model.from_dict(EMPTY), {})}, folder=True, access_folder=str(root))


class FolderServer(RustServer):
    def __init__(self, binary, root, durable=False):
        args = [str(binary), "serve", str(root), "--models"] + ([] if durable else ["--memory-only"])
        self.stderr_file = None
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def compare(py, rust, calls):
    for i, (tool, args) in enumerate(calls, start=2):
        message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        expected, got = py_handle(py, message), rust.handle(message)
        try:
            same(expected, got)
        except AssertionError as exc:
            raise AssertionError(f"call {i}: {tool} {json.dumps(args)}\n{exc}") from None


def cells(model=None, sandbox=None):
    return ("read_cells", {"cube": "Finance", "cells": [{**F, "Account": "Sales", "Measure": "Local Amt"}],
                           **({"model": model} if model else {}), **({"sandbox": sandbox} if sandbox else {})})


def scripted():
    month = {"name": "Month", "hierarchies": {"Year": ["Year", "  Jan", "  Feb"]}}
    c = [("describe_model", {}), ("describe_model", {"model": "hand_built"}), ("describe_model", {"model": "EMPTY"}),
         cells(), cells("hand_built"), cells("nope"), cells(5), ("describe_model", {"sandbox": "sb1"}),
         ("create_sandbox", {"model": "hand_built", "name": "w"}),
         ("write_cells", {"model": "hand_built", "sandbox": "w", "cube": "Finance", "cells": [{"cell": {**F, "Account": "Sales", "Measure": "Local Amt"}, "value": "5"}]}),
         cells("hand_built", "w"), ("commit_sandbox", {"model": "hand_built", "sandbox": "w"}), cells("hand_built"),
         # A new model, built in a batch.
         ("create_model", {"name": "Sales Plan", "description": "FY27 plan"}), ("describe_model", {}),
         ("create_model", {"name": "sales plan"}), ("create_model", {"name": "../x"}), ("create_model", {"name": "x."}),
         ("create_model", {"name": ""}), ("create_model", {"name": 7}), ("create_model", {"name": "Ok", "description": 3}),
         ("create_model", {}), ("create_model", {"name": "Ok", "model": "x"}),
         ("batch", {"model": "Sales Plan", **as_batch([("create_sandbox", {"name": "b"}), ("add_dimension", {"sandbox": "b", "dimension": month}),
                   ("add_cube", {"sandbox": "b", "cube": {"name": "Plan", "dimensions": ["Month"]}}),
                   ("write_cells", {"sandbox": "b", "cube": "Plan", "model": "sales plan", "cells": [{"cell": {"Month": "Jan"}, "value": "10"}]}),
                   ("commit_sandbox", {"sandbox": "b"})])[1]}),
         ("batch", {"model": "Sales Plan", "calls": [{"tool": "describe_model", "arguments": {}}]}),
         ("read_cells", {"model": "Sales Plan", "cube": "Plan", "cells": [{"Month": "Year"}]}),
         ("batch", {"model": "Sales Plan", "calls": [{"tool": "describe_model", "arguments": {"model": "hand_built"}}, {"tool": "describe_model", "arguments": {}}]}),
         ("batch", {"model": "Sales Plan", "calls": [{"tool": "describe_model", "arguments": {"model": 3}}]}),
         ("batch", {"calls": [{"tool": "describe_model", "arguments": {}}]}),
         # Renames.
         ("create_sandbox", {"model": "Sales Plan", "name": "open"}),
         ("rename_model", {"model": "Sales Plan", "name": "Plan 27"}), ("discard_sandbox", {"model": "Sales Plan", "sandbox": "open"}),
         ("rename_model", {"model": "sales plan", "name": "Plan 27"}), ("rename_model", {"model": "Plan 27", "name": "PLAN 27"}),
         ("rename_model", {"model": "plan 27", "name": "hand_built"}), ("rename_model", {"model": "nope", "name": "x"}),
         ("rename_model", {"model": "", "name": "x"}), ("rename_model", {"name": "x"}), ("rename_model", {"model": "Plan 27"}),
         ("describe_model", {}), ("describe_model", {"model": "plan 27", "cube": "Plan"}),
         ("read_cells", {"model": "PLAN 27", "cube": "Plan", "cells": [{"Month": "Jan"}]}), ("read_cells", {"model": "Sales Plan", "cube": "Plan", "cells": [{"Month": "Jan"}]})]
    # Copies between models.
    fx = {"cube": "FX", "cells": [{"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}, {"Currency": "AUD", "Time": "Feb", "FX Measure": "Rate"}]}
    cp = lambda **a: ("copy_to_model", a)  # noqa: E731
    c += [cp(model="hand_built", to_model="Empty", cube="FX"), ("diff_sandbox", {"model": "Empty", "sandbox": "copy from hand_built"}),
          ("commit_sandbox", {"model": "Empty", "sandbox": "copy from hand_built"}), ("read_cells", {"model": "Empty", **fx}),
          ("describe_model", {"model": "empty", "dimension": "Time"}),
          cp(model="hand_built", to_model="Empty", cube="Finance"), ("commit_sandbox", {"model": "Empty", "sandbox": "copy from hand_built"}),
          ("read_slice", {"model": "Empty", "cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"}, "columns": {"dimension": "Entity", "parent": "Group"},
                          "filter": {"Measure": "Reporting Amt", "Time": "Jan", "Scenario": "Actual", "Currency": "All Currencies", "Department": "All Departments"}}),
          cp(model="hand_built", to_model="PLAN 27", dimension="Entity", data=False), ("discard_sandbox", {"model": "PLAN 27", "sandbox": "copy from hand_built"}),
          cp(model="hand_built", to_model="PLAN 27", dimension="entity"),
          cp(model="hand_built", to_model="Empty", dimension="Time"), cp(model="hand_built", to_model="Empty", cube="FX"),
          cp(model="hand_built", to_model="hand_built", dimension="Time"), cp(model="hand_built", to_model="Empty"),
          cp(model="hand_built", to_model="Empty", cube="Nope"), cp(model="hand_built", to_model="Empty", dimension=4),
          cp(model="hand_built", to_model="Empty", cube="FX", dimension="Time"), cp(model="hand_built", to_model="PLAN 27", cube="FX", data="yes"),
          cp(model="", to_model="Empty", cube="FX"), cp(model="hand_built", to_model="nope", cube="FX"), cp(to_model="Empty", cube="FX"),
          cp(model="Empty", to_model="PLAN 27", cube="Finance"),  # its rules read FX, which PLAN 27 lacks: stops, nothing left behind
          ("describe_model", {"model": "PLAN 27"}), ("describe_model", {})]
    return c


def test_models_match_reference(binary, tmp_path):
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        assert rust.handle(listing) == py_handle(py, listing)
        compare(py, rust, scripted())
    finally:
        rust.close()


def test_one_model_server_cannot_create_but_can_rename(binary, tmp_path):
    d = model_dir(tmp_path)
    model, data = load_model_dir(d)
    py = mcp_server.Server(Api(model, data))
    rust = RustServer(binary, export_dir(d))
    try:
        compare(py, rust, [("create_model", {"name": "Other"}), cells(), cells("HAND_BUILT"), cells("Other"),
                           ("rename_model", {"model": "hand_built", "name": "Hand"}), ("describe_model", {"model": "hand"}), ("describe_model", {})])
    finally:
        rust.close()


def call(server, tool, args):
    r = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
    return json.loads(r["content"][0]["text"]), r["isError"]


def test_created_and_renamed_models_survive_a_restart(binary, tmp_path):
    root, _ = folder(tmp_path)
    s = FolderServer(binary, root, durable=True)
    try:
        assert not call(s, "create_model", {"name": "Sales Plan"})[1]
        out, err = call(s, "batch", {"model": "Sales Plan", "calls": [
            {"tool": "create_sandbox", "arguments": {"name": "b"}},
            {"tool": "add_dimension", "arguments": {"sandbox": "b", "dimension": {"name": "Month", "hierarchies": {"Year": ["Year", "  Jan", "  Feb"]}}}},
            {"tool": "add_cube", "arguments": {"sandbox": "b", "cube": {"name": "Plan", "dimensions": ["Month"]}}},
            {"tool": "write_cells", "arguments": {"sandbox": "b", "cube": "Plan", "cells": [{"cell": {"Month": "Jan"}, "value": "10"}]}},
            {"tool": "commit_sandbox", "arguments": {"sandbox": "b"}}]})
        assert not err, out
        out, err = call(s, "rename_model", {"model": "Sales Plan", "name": "Plan 27"})
        assert not err and out["models"] == ["hand_built", "Empty", "Plan 27"], out
        assert call(s, "read_cells", {"model": "Plan 27", "cube": "Plan", "cells": [{"Month": "Jan"}]})[0]["cells"][0]["value"] == "10.00"
        assert call(s, "write_cells", {"model": "Plan 27", "cube": "Plan", "cells": [{"cell": {"Month": "Feb"}, "value": "4"}]})[1] is False
    finally:
        s.close()
    assert (root / "Plan 27" / "engine").is_dir() and not (root / "Sales Plan").exists()
    s = FolderServer(binary, root, durable=True)
    try:
        listing, _ = call(s, "describe_model", {})
        assert [m["name"] for m in listing["models"]] == ["Plan 27", "hand_built", "Empty"]  # folder order after a restart
        got, err = call(s, "read_cells", {"model": "plan 27", "cube": "Plan", "cells": [{"Month": "Jan"}, {"Month": "Feb"}, {"Month": "Year"}]})
        assert not err and [c["value"] for c in got["cells"]] == ["10.00", "4.00", "14.00"], got
        assert call(s, "describe_model", {"model": "Plan 27"})[0]["model"] == "Plan 27"
    finally:
        s.close()
