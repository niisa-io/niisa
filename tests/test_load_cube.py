# SPDX-License-Identifier: AGPL-3.0-only
"""load_cube (Nov 28): a new cube and its data from files in the import folder, the columns naming
existing dimensions (as a cube export from another tool writes them). The Rust server answers as
the reference: refusals before anything changes, a dry run checked against the new cube, refused
rows stopping it with nothing added, skip_refused, description and default_type, two versions,
reads after, op_id, a revert."""

from __future__ import annotations

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

SMALL = ["Entity", "Account", "Time"]


def lc(file, cube="Small", **kw):
    return ("load_cube", {"cube": cube, "file": file, **kw})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    d = hand_built_model_dir(tmp_path / "m", text=True, attributes=True)
    imp = tmp_path / "import"
    imp.mkdir()
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imp))
    (imp / "small.csv").write_text("Entity,Account,Time,value\nAU01,Sales,Jan,100\nAU01,Services,Jan,25.5\nNZ01,Sales,Feb,7\nAU01,Sales,Jan,120\n")
    # As an export from another tool: semicolons, '#Value', a byte order mark, another column order.
    (imp / "export.csv").write_text("﻿Time;Entity;Account;#Value\r\nJan;AU01;Sales;1,5\r\nFeb;NZ01;Materials;-3\r\n")
    (imp / "bad.csv").write_text("Entity,Account,Time,value\nAU01,Sales,Jan,1\nAU01,Nope,Jan,2\nAU01,Revenue,Jan,3\nAU01,Sales,Feb,1.005\nNZ01,Sales,Jan,abc\n")
    (imp / "unknown.csv").write_text("Entity,Acount,Region,value\nAU01,Sales,X,1\n")
    (imp / "twice.csv").write_text("Entity,entity,value\nAU01,AU01,1\n")
    (imp / "onlyvalue.csv").write_text("value\n1\n")
    (imp / "novalue.csv").write_text("Entity,Account,Time,amount\nAU01,Sales,Jan,1\n")
    (imp / "other.csv").write_text("Entity,Account,value\nAU01,Sales,1\n")
    (imp / "empty.csv").write_text("")
    return d, imp


def calls():
    read = ("read_cells", {"cube": "Small", "cells": [{"Entity": "AU01", "Account": "Sales", "Time": "Jan"}, {"Entity": "NZ01", "Account": "Sales", "Time": "Feb"},
                                                      {"Entity": "AU01", "Account": "Revenue", "Time": "Jan"}]})
    return [
        # Refusals before anything changes.
        ("load_cube", {"file": "small.csv"}), lc("small.csv", cube="  "), lc("small.csv", cube="finance"),
        lc("missing.csv"), lc("empty.csv"), lc("novalue.csv"), lc("unknown.csv"), lc("twice.csv"), lc("onlyvalue.csv"),
        lc("small.csv", decimal=";"), lc("small.csv", default_type="fixed(99)"),
        # Refused rows: listed by a dry run; stop it with nothing added.
        lc("bad.csv", dry_run=True), lc("bad.csv", dry_run=True, round=True), lc("bad.csv"),
        ("describe_model", {}),
        lc(["small.csv", "other.csv"], dry_run=True),
        # A dry run, then the load: the cube and its data, two versions.
        lc("small.csv", dry_run=True, description="Sales by entity"),
        lc("small.csv", description="Sales by entity", default_type="fixed(3)", op_id="c1"),
        lc("small.csv", description="Sales by entity", default_type="fixed(3)", op_id="c1"),
        ("describe_model", {"cube": "Small"}), read,
        lc("small.csv"),
        # Another cube from an export, with decimal commas; then skip_refused.
        lc("export.csv", cube="Exported", decimal=","),
        ("read_cells", {"cube": "Exported", "cells": [{"Entity": "AU01", "Account": "Sales", "Time": "Jan"}, {"Entity": "NZ01", "Account": "Materials", "Time": "Feb"}]}),
        lc("bad.csv", cube="Skipped", skip_refused=True, round=True),
        ("read_cells", {"cube": "Skipped", "cells": [{"Entity": "AU01", "Account": "Sales", "Time": "Feb"}]}),
        # Undo the data, then the cube.
        ("create_sandbox", {"name": "undo", "revert_version": 2}),
        ("describe_model", {"document": True}),
    ]


def test_load_cube_matches_reference(binary, setup):  # noqa: F811
    d, _ = setup
    check_parity(binary, d, calls(), guard=False)
