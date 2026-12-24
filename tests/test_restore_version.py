# SPDX-License-Identifier: AGPL-3.0-only
"""Going back to version N (docs/cube-restructure.md, Dec 5): create_sandbox restore_version N
holds the whole model as it was at version N: every structure change since undone, last first
(additions deleted by the delete tools), every cell changed since at its value then. Committed,
it is a new version; history keeps everything since, so a restore can be restored past. An undo
of a restore is refused, pointing to restore_version. The Rust server answers as the reference
does."""

from __future__ import annotations

import json

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import model_dir
from test_rust_server import check_parity
from test_revert_additions import add, read, region, write

CHANNEL = {"name": "Channel", "hierarchies": {"Main": ["All", "  Web"]}}


def steps():
    """Five versions: additions with data, a rename, a widening and an attribute, deletes, a
    name taken again, a new dimension with its parts and a cube on it."""
    return [
        [("create_sandbox", {}), add("sb1", ["E1", "E2"], under="Opex"), write("sb1", "5", Account="E1"), write("sb1", "100"),
         ("add_cube", {"sandbox": "sb1", "cube": {"name": "Extra", "dimensions": ["Entity", "Time"]}}),
         ("write_cells", {"sandbox": "sb1", "cube": "Extra", "cells": [{"cell": {"Entity": "NZ01", "Time": "Jan"}, "value": "7"}]}),
         ("commit_sandbox", {"sandbox": "sb1"})],
        [("create_sandbox", {}), ("rename", {"sandbox": "sb2", "kind": "element", "dimension": "Account", "from": "Salaries", "to": "Wages"}),
         ("set_metadata", {"sandbox": "sb2", "dimension": "Measure", "element": "Local Amt", "type": "fixed(4)"}),
         write("sb2", "1.2345"), ("add_attribute", {"sandbox": "sb2", "dimension": "Entity", "name": "Region", "kind": "text"}),
         region("sb2", "NZ01", "Pacific"), ("commit_sandbox", {"sandbox": "sb2"})],
        [("create_sandbox", {}), ("delete_element", {"sandbox": "sb3", "dimension": "Account", "element": "E2"}),
         ("delete_cube", {"sandbox": "sb3", "cube": "Extra"}), ("commit_sandbox", {"sandbox": "sb3"})],
        [("create_sandbox", {}), add("sb4", ["E2"], under="Opex"), ("add_cube", {"sandbox": "sb4", "cube": {"name": "Extra", "dimensions": ["Entity"]}}),
         write("sb4", "9", Account="E2"), ("commit_sandbox", {"sandbox": "sb4"})],
        [("create_sandbox", {}), ("add_dimension", {"sandbox": "sb5", "dimension": CHANNEL}),
         ("add_elements", {"sandbox": "sb5", "dimension": "Channel", "elements": ["Shop"], "under": "All"}),
         ("add_attribute", {"sandbox": "sb5", "dimension": "Channel", "name": "Code", "kind": "text"}),
         ("add_cube", {"sandbox": "sb5", "cube": {"name": "ByChannel", "dimensions": ["Entity", "Channel"]}}),
         ("write_cells", {"sandbox": "sb5", "cube": "ByChannel", "cells": [{"cell": {"Entity": "NZ01", "Channel": "Shop"}, "value": "3"}]}),
         ("commit_sandbox", {"sandbox": "sb5"})],
    ]


def live(doc):
    """A model document without its deleted objects, which a restore keeps hidden (with their
    cells and history) under names of their own."""
    doc = json.loads(json.dumps(doc))
    doc["cubes"] = [c for c in doc.get("cubes", []) if not c.get("deleted")]
    for d in doc.get("dimensions", []):
        d.pop("deleted_elements", None)
        for a in [a for a, x in (d.get("attributes") or {}).items() if isinstance(x, dict) and x.get("deleted")]:
            del d["attributes"][a]
        if d.get("attributes") == {}:
            del d["attributes"]
    doc["dimensions"] = [d for d in doc.get("dimensions", []) if not d.get("deleted")]
    return doc


def state(api):
    cells = {}
    for c in api.model.cubes.values():
        if not c.deleted:
            for coord in api.base.inputs.get(c.name, ()):
                v = api.base.stored_input(c.name, coord)
                if v is not None:
                    cells[json.dumps([c.name, c.names(coord)], sort_keys=True)] = str(v)
    return live(api.describe_model(document=True)["document"]), cells


class Reference:
    """The reference server, called as agents call it (the tools' argument names)."""

    def __init__(self, tmp_path):
        from niisa_ref import mcp_server
        from niisa_ref.api import Api
        from niisa_ref.data import load_model_dir
        self.api = Api(*load_model_dir(model_dir(tmp_path)))
        self.server = mcp_server.Server(self.api)

    def __call__(self, tool, **args):
        from test_rust_server import py_handle
        out = py_handle(self.server, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])


@pytest.mark.parametrize("order", [(4, 3, 0, 5), (3, 2, 1, 0, 2)])
def test_a_restore_gives_the_model_as_it_was(tmp_path, order):
    ref = Reference(tmp_path)
    states = {0: state(ref.api)}
    for i, calls in enumerate(steps(), 1):
        for tool, args in calls:
            assert "error" not in ref(tool, **args), (tool, args)
        states[i] = state(ref.api)
    for n in order:
        out = ref("create_sandbox", restore_version=n)
        assert out["branched_from"] == f"restore of version {n}" and out["name"] == f"restore v{n}", out
        assert "error" not in ref("commit_sandbox", sandbox=out["sandbox"])
        assert state(ref.api) == states[n], n


def test_what_a_restore_says_and_refuses(tmp_path):
    ref = Reference(tmp_path)
    for calls in steps()[:2]:
        for tool, args in calls:
            ref(tool, **args)
    out = ref("create_sandbox", restore_version=0)
    assert out["structure_deleted"] == [{"dimension": "Account", "element": "E1"}, {"dimension": "Account", "element": "E2"},
                                        {"cube": "Extra"}, {"dimension": "Entity", "attribute": "Region"}]
    assert out["note"].startswith("Holds the model as it was at version 0: 2 definition changes since then taken back"), out["note"]
    assert ref("commit_sandbox", sandbox=out["sandbox"])["version"] == 3
    e = ref("create_sandbox", revert_version=3)
    assert e["problem"].startswith("Version 3 restored version 0; undoing it would make the changes after version 0 again"), e
    assert e["valid_options"] == ["restore_version 2"]
    for bad in ({"restore_version": 3}, {"restore_version": -1}, {"restore_version": 1, "revert_version": 1}):
        assert "error" in ref("create_sandbox", **bad), bad


def parity_calls():
    calls = [c for step in steps() for c in step]
    n = 5
    for target in (3, 0, 5, 2):
        n += 1
        sid = f"sb{n}"
        calls += [("create_sandbox", {"restore_version": target}), ("diff_sandbox", {"sandbox": sid}),
                  ("read_cells", {"cube": "Finance", "cells": [{"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual",
                                                              "Currency": "AUD", "Account": "Opex", "Measure": "Local Amt"}], "sandbox": sid}),
                  ("commit_sandbox", {"sandbox": sid}), ("describe_model", {}), read(None)]
    calls += [("create_sandbox", {"revert_version": 9}), ("create_sandbox", {"restore_version": 9}),
              ("create_sandbox", {"restore_version": 1, "from_sandbox": "sb1"})]
    return calls


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), parity_calls(), guard=False)
