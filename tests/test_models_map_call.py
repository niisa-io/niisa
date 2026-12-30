# SPDX-License-Identifier: AGPL-3.0-only
"""The map in one call (roadmap 0.2 item 8): describe_model without model lists each model with
its rules and the links it reads (link, from_model, from_cube). A link the caller may not read,
or from a model or a cube it may not read, is counted in links_not_shown and never named. Both
servers alike, for callers with different rights."""

from __future__ import annotations

import json
import subprocess

from test_rights import cli
from test_rights_parity import RustSessions, reference_sessions
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import py_handle, same

import test_rights_parity

DIMS = [{"name": "Product", "elements": ["P1", "P2"]}, {"name": "Measure", "elements": ["Units"]}]


def _model(exe, d, doc):
    d.mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(doc))
    subprocess.run([str(exe), "compile", str(d)], check=True, capture_output=True)


def test_models_with_their_links_as_each_caller_may_see(binary, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "both", "bonly", "nocube"))
    root = tmp_path / "models"
    _model(binary, root / "A", {"format": 1, "name": "A", "description": "The source.", "dimensions": DIMS,
                                "cubes": [{"name": "Sales", "dimensions": ["Product", "Measure"], "rules": ["rule two for leaves: [Measure:Units] = 2"]},
                                          {"name": "Other", "dimensions": ["Product"]}]})
    _model(binary, root / "B", {"format": 1, "name": "B", "dimensions": DIMS,
                                "cubes": [{"name": "Mirror", "dimensions": ["Product", "Measure"], "rules": ["rule m for leaves: [] = From A![]"]}],
                                "links": [{"name": "From A", "model": "A", "cube": "Sales", "map": {"Product": "Product", "Measure": "Measure"}}]})
    cli(binary, root, "principal", "boss", "--role", "server-admin")
    for who, role in (("both", "readers"), ("bonly", "breaders"), ("nocube", "nosales")):
        cli(binary, root, "principal", who, "--role", role)
    cli(binary, root, "grant", "readers", "A", "read")
    cli(binary, root, "grant", "readers", "B", "read")
    cli(binary, root, "grant", "breaders", "B", "read")
    cli(binary, root, "grant", "nosales", "A", "read")
    cli(binary, root, "grant", "nosales", "A/Sales", "none")
    cli(binary, root, "grant", "nosales", "B", "read")
    py, rust = reference_sessions(root), RustSessions(binary, root)
    seen = {}
    try:
        for i, who in enumerate(("boss", "both", "bonly", "nocube"), start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "describe_model", "arguments": {}}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            same(expected, got)
            seen[who] = {m["name"]: m for m in json.loads(expected["result"]["content"][0]["text"])["models"]}
    finally:
        rust.close()
    link = [{"link": "From A", "from_model": "A", "from_cube": "Sales"}]
    assert seen["boss"]["B"]["links"] == link and seen["both"]["B"]["links"] == link, seen
    assert seen["boss"]["A"]["rules"] == 1 and seen["boss"]["B"]["rules"] == 1 and seen["boss"]["A"]["links"] == []
    assert set(seen["bonly"]) == {"B"} and seen["bonly"]["B"]["links"] == [] and seen["bonly"]["B"]["links_not_shown"] == 1
    assert seen["nocube"]["B"]["links"] == [] and seen["nocube"]["B"]["links_not_shown"] == 1  # A is listed, its Sales cube is not readable
    assert "Sales" not in json.dumps(seen["bonly"]) and "Sales" not in json.dumps(seen["nocube"])
