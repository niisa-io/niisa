# SPDX-License-Identifier: AGPL-3.0-only
"""restructure_cube add beside links between models (Dec 6): a dimension cannot be added to a
cube another model's link reads (a link maps or pins every dimension of what it reads; following
an added one is not built), as the reference refuses it; the Rust server took it, and after an
add of a dimension with several elements the link stopped following the cube. A commit that kept
every value (a new dimension, a one-element add to a cube no link reads) does not fill the links
again: at full size each such commit re-read a 4.17M-row link for 11 s, changing nothing."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from test_models_8a6b import FolderServer, compare
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import folder, fte, wages
from test_rust_socket import Client, stop

RATES = {"name": "Rates", "dimensions": ["Version", "Month"]}


def hr(tool, **args):
    return (tool, {"model": "HR", **args})


def calls():
    return [hr("write_cells", cube="Payroll", cells=[fte("Budget", "Jul-26", "E1", "CC1", "3")]), wages(),
            hr("create_sandbox", name="s"),
            hr("add_dimension", sandbox="s", dimension={"name": "Case", "elements": ["Low", "High"]}),
            hr("add_dimension", sandbox="s", dimension={"name": "Plan", "elements": ["Only"]}),
            hr("restructure_cube", sandbox="s", cube="Payroll", steps=[{"add": "Case", "at": "Low"}]),
            hr("restructure_cube", sandbox="s", cube="Payroll", steps=[{"add": "Plan"}]),
            hr("restructure_cube", sandbox="s", cube="Payroll", steps=[{"remove": "Version", "keep": "Budget"}]),  # Dec 7: remove too
            hr("restructure_cube", sandbox="s", cube="payroll", steps=[{"order": ["Month", "Version", "Employee", "Cost Centre", "Payroll Measure"]}, {"add": "Plan"}]),
            hr("add_cube", sandbox="s", cube=RATES),
            hr("restructure_cube", sandbox="s", cube="Rates", steps=[{"add": "Case", "at": "High"}]),
            hr("commit_sandbox", sandbox="s"), wages(),
            hr("write_cells", cube="Payroll", cells=[fte("Budget", "Jul-26", "E1", "CC1", "5")]), wages()]


def test_matches_the_reference(binary, tmp_path):  # noqa: F811
    root, py = folder(tmp_path)
    rust_server = FolderServer(binary, root)
    try:
        compare(py, rust_server, calls())
    finally:
        rust_server.close()


def gearshop_wages(c):
    tool, args = wages()
    return [x["value"] for x in c.call(tool, args)["cells"]]


def test_a_commit_that_keeps_every_value_does_not_fill_links_again(binary, tmp_path):  # noqa: F811
    root, _ = folder(tmp_path)
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    server = subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "NIISA_TEST_SLOW_FILL": "1"})
    try:
        c = Client(binary, sock, wait=60)

        def commit(*steps):
            sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
            for tool, args in steps:
                c.call(tool, {"model": "HR", "sandbox": sb, **args})
            t = time.monotonic()
            c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
            return time.monotonic() - t

        took = commit(("write_cells", {"cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E1", "CC1", "3")]}))
        assert took >= 1.4, f"a real commit took {took:.2f} s: its link was not filled"
        before = gearshop_wages(c)
        assert before[0] is not None
        took = commit(("add_cube", {"cube": RATES}))
        assert took >= 1.4, f"a new cube's commit took {took:.2f} s: the links were not filled"
        took = commit(("add_dimension", {"dimension": {"name": "Plan", "elements": ["Only"]}}))
        assert took < 1.0, f"a new dimension's commit took {took:.2f} s: the links were filled again"
        took = commit(("restructure_cube", {"cube": "Rates", "steps": [{"add": "Plan"}]}))
        assert took < 1.0, f"a one-element add's commit took {took:.2f} s: the links were filled again"
        assert gearshop_wages(c) == before
        took = commit(("add_dimension", {"dimension": {"name": "Case", "elements": ["Low", "High"]}}),
                      ("restructure_cube", {"cube": "Rates", "steps": [{"add": "Case", "at": "Low"}]}))
        assert took >= 1.4, f"a two-element add's commit took {took:.2f} s: the links were not filled"
        took = commit(("write_cells", {"cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E1", "CC1", "5")]}))
        assert took >= 1.4, f"a real commit took {took:.2f} s: its link was not filled"
        assert gearshop_wages(c) != before
        c.close()
    finally:
        stop(server)


def test_an_add_to_a_linked_cube_is_refused_before_anything_is_built(binary, tmp_path):  # noqa: F811
    """Dec 7: the refusal came after the 5b.1 plan pass, which built the whole reshape first (30 s
    at full size). The plan pass now asks too, so the refused call compiles nothing."""
    root, _ = folder(tmp_path)
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    server = subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "NIISA_DERIVE_LOG": "1"})
    try:
        c = Client(binary, sock, wait=60)
        sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
        c.call("add_dimension", {"model": "HR", "sandbox": sb, "dimension": {"name": "Plan", "elements": ["Only"]}})
        r = c.rpc("tools/call", {"name": "restructure_cube", "arguments": {"model": "HR", "sandbox": sb, "cube": "Payroll", "steps": [{"add": "Plan"}]}})
        refused = json.loads(r["content"][0]["text"])
        assert r["isError"] and refused["error"] == "StructureError" and "Links in other models read cube 'Payroll'" in refused["problem"]
        c.close()
    finally:
        stop(server)
    log = server.stderr.read()
    assert log.count("phase compile_ops") == 1, "the refused add compiled the reshape (only add_dimension should compile)"
