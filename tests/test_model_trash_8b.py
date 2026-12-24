# SPDX-License-Identifier: AGPL-3.0-only
"""delete_model and restore_model (stage plan 8b): a model goes to the trash with its data and
history, refused while links read it, it has open sandboxes or it is the last; restore brings it
back. The Rust server answers as the reference does, and a saving server moves the folder."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import FTE, fte, wages


def calls():
    return [
        ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
        ("delete_model", {"model": "HR"}),  # Gearshop's link reads it
        ("delete_model", {}),
        ("delete_model", {"model": "Nope"}),
        ("create_sandbox", {"model": "Gearshop", "name": "open"}),
        ("delete_model", {"model": "Gearshop"}),  # an open sandbox
        ("discard_sandbox", {"model": "Gearshop", "sandbox": "sb1"}),
        ("delete_model", {"model": "Gearshop"}),
        ("delete_model", {"model": "HR"}),  # the last one
        ("restore_model", {"model": "Nope"}),
        ("restore_model", {"model": "gearshop"}),
        wages(),
        ("restore_model", {"model": "Gearshop"}),
    ]


def test_trash_matches_reference(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, calls())
    finally:
        rust.close()


def test_a_saving_server_moves_the_folder(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path)

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = FolderServer(binary, root, durable=True)
    try:
        assert call(s, "delete_model", model="Gearshop")["trash"] == ["Gearshop"]
    finally:
        s.close()
    assert (root / ".trash" / "Gearshop" / "engine").is_dir() and not (root / "gearshop").exists()
    s = FolderServer(binary, root, durable=True)
    try:
        assert call(s, "restore_model", model="Gearshop")["models"] == ["HR", "Gearshop"]
    finally:
        s.close()
