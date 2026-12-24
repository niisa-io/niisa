# SPDX-License-Identifier: AGPL-3.0-only
"""restructure_cube order (docs/cube-restructure.md, Order of work step 4, first part): the order
people and agents see a cube's dimensions in. It is metadata, a set_metadata of the cube's
"order" in the model document: describe_model and export columns follow it; cells, rules and
calls do not change; renames, reverts and restores carry it. The Rust server answers as the
reference does."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import model_dir
from test_rust_server import check_parity

FX = ["Currency", "Time", "FX Measure"]
NEW = ["FX Measure", "Time", "Currency"]


def order(sandbox, names, cube="FX", **kw):
    return ("restructure_cube", {"sandbox": sandbox, "cube": cube, "steps": [{"order": names}], **kw})


def fx(sandbox=None):
    return ("describe_model", {"cube": "FX", **({"sandbox": sandbox} if sandbox else {})})


def read_fx(sandbox=None):
    return ("read_cells", {"cube": "FX", "cells": [{"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}],
                           **({"sandbox": sandbox} if sandbox else {})})


def refused():
    """Every refusal, in a sandbox that stays empty."""
    return [("create_sandbox", {"name": "bad"}),
            ("restructure_cube", {"cube": "FX", "steps": [{"order": NEW}]}),  # no sandbox
            ("restructure_cube", {"sandbox": "bad", "steps": [{"order": NEW}]}),  # no cube
            ("restructure_cube", {"sandbox": "bad", "cube": "Nope", "steps": [{"order": NEW}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX"}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": []}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": "order"}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [["Time"]]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{"order": NEW, "add": "Scenario"}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{"add": "Scenario", "at": "Actual"}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{"remove": "Time", "keep": "sum"}]}),
            order("bad", "Time"),
            order("bad", ["Time", 3]),
            order("bad", ["Time", "Currency"]),
            order("bad", ["Time", "Currency", "FX Measure", "Time"]),
            order("bad", ["Time", "Currency", "Entity"]),
            order("bad", ["Time", "currency", "fx measure", "Account"]),
            ("diff_sandbox", {"sandbox": "bad"}),
            ("discard_sandbox", {"sandbox": "bad"})]


def calls():
    return refused() + [
        ("create_sandbox", {}),
        order("sb2", ["fx measure", "TIME", "Currency"], op_id="o1"),  # names as the cube has them
        order("sb2", NEW, op_id="o1"),  # replayed
        order("sb2", NEW),  # already so: nothing changed
        fx("sb2"), fx(), read_fx("sb2"),
        ("write_cells", {"sandbox": "sb2", "cube": "FX", "cells": [{"cell": {"Time": "Jan", "Currency": "NZD", "FX Measure": "Rate"},
                                                                      "value": "0.61"}]}),
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),  # v1
        fx(), read_fx(), ("export", {"what": "cube", "name": "FX"}), ("export", {"what": "cube", "name": "Finance"}),
        ("create_sandbox", {}),
        ("rename", {"sandbox": "sb3", "kind": "dimension", "from": "Time", "to": "Period"}),
        fx("sb3"),
        ("restructure_cube", {"sandbox": "sb3", "cube": "FX", "steps": [{"order": ["Currency", "Period", "FX Measure"]},
                                                                        {"order": ["Period", "FX Measure", "Currency"]}]}),
        fx("sb3"),
        ("commit_sandbox", {"sandbox": "sb3"}),  # v2
        fx(), ("export", {"what": "cube", "name": "FX"}),
        ("create_sandbox", {}), order("sb4", ["Currency", "Period", "FX Measure"]),  # back to as stored: the key goes
        ("commit_sandbox", {"sandbox": "sb4"}),  # v3
        fx(), ("describe_model", {"document": True}),
        ("create_sandbox", {"revert_version": 3}), fx("sb5"), ("commit_sandbox", {"sandbox": "sb5"}),  # v4
        fx(),
        ("create_sandbox", {"restore_version": 0}), fx("sb6"), ("diff_sandbox", {"sandbox": "sb6"}),
        ("commit_sandbox", {"sandbox": "sb6"}),  # v5
        fx(), read_fx(), ("describe_model", {"document": True}),
    ]


def test_reference_answers(tmp_path):
    from niisa_ref.api import Api, ApiError
    from niisa_ref.data import load_model_dir
    from niisa_ref.model import ModelError
    api = Api(*load_model_dir(model_dir(tmp_path)))
    sb = api.create_sandbox()["sandbox"]
    out = api.restructure_cube("FX", [{"order": ["fx measure", "TIME", "Currency"]}], sandbox=sb)
    assert out["order"] == NEW and out["changes"][0]["set"] == {"order": NEW}
    assert api.describe_model(sandbox=sb, cube="FX")["cubes"][0]["dimensions"] == NEW
    assert api.describe_model(cube="FX")["cubes"][0]["dimensions"] == FX  # the base, until the commit
    assert api.restructure_cube("FX", [{"order": NEW}], sandbox=sb)["changes"] == []
    api.commit_sandbox(sb)
    assert api.describe_model(cube="FX")["cubes"][0]["dimensions"] == NEW
    text = api.export("cube", "FX")
    assert text.get("content", "").splitlines()[0] == "FX Measure,Time,Currency,value" or text["rows"] == 0
    sb = api.create_sandbox()["sandbox"]
    api.restructure_cube("FX", [{"order": FX}], sandbox=sb)
    assert api.commit_sandbox(sb)["version"] == 2
    assert "order" not in next(c for c in api.describe_model(document=True)["document"]["cubes"] if c["name"] == "FX")
    sb = api.create_sandbox(revert_version=2)["sandbox"]
    assert api.describe_model(sandbox=sb, cube="FX")["cubes"][0]["dimensions"] == NEW
    api.commit_sandbox(sb)
    sb = api.create_sandbox(restore_version=0)["sandbox"]
    assert api.describe_model(sandbox=sb, cube="FX")["cubes"][0]["dimensions"] == FX
    for bad in (["Time"], ["Time", "Time", "Currency"], ["Time", "Currency", "Entity"], "Time"):
        try:
            api.restructure_cube("FX", [{"order": bad}], sandbox=api.create_sandbox()["sandbox"])
        except (ApiError, ModelError):
            continue
        raise AssertionError(bad)


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), calls(), guard=False)


def test_an_order_survives_a_restart(binary, tmp_path):  # noqa: F811
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(model_dir(tmp_path))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return out["result"]["isError"], json.loads(out["result"]["content"][0]["text"])

    s = durable(binary, engine, tmp_path, "1")
    try:
        sid = call(s, "create_sandbox")[1]["sandbox"]
        assert not call(s, "restructure_cube", sandbox=sid, cube="FX", steps=[{"order": NEW}])[0]
        assert not call(s, "commit_sandbox", sandbox=sid)[0]
    finally:
        s.close()
    s = durable(binary, engine, tmp_path, "2")
    try:
        assert call(s, "describe_model", cube="FX")[1]["cubes"][0]["dimensions"] == NEW
        sid = call(s, "create_sandbox")[1]["sandbox"]
        call(s, "rename", sandbox=sid, kind="dimension", **{"from": "Time", "to": "Period"})
        assert not call(s, "commit_sandbox", sandbox=sid)[0]
    finally:
        s.close()
    s = durable(binary, engine, tmp_path, "3")
    try:
        assert call(s, "describe_model", cube="FX")[1]["cubes"][0]["dimensions"] == ["FX Measure", "Period", "Currency"]
    finally:
        s.close()
