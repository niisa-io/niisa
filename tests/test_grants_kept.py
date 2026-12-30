# SPDX-License-Identifier: AGPL-3.0-only
"""The Rust server keeps what a set of roles' grants give between calls (security step 6, speed).
Every change that moves those rights must show at once: a grant on a subset that follows an
attribute value, when the value changes in the model or in a sandbox; a grant saved or taken
away; an element added under a granted total. Each answer is compared with the reference, which
works the rights out on every call, so a right kept too long shows as a difference."""

from __future__ import annotations

import json
import subprocess

from test_rights import cli
from test_rights_parity import RustSessions, reference_sessions
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import py_handle, same

import test_rights_parity

PRODUCTS = [f"P{i}" for i in range(6)]


def _folder(exe, root):
    for name in ("A", "B"):  # the shared sessions open both
        _model(exe, root / name, name)
    return root


def _model(exe, d, name):
    d.mkdir(parents=True)
    lines = ["All", "  East"] + [f"    {p}" for p in PRODUCTS[:3]] + ["  West"] + [f"    {p}" for p in PRODUCTS[3:]]
    doc = {"format": 1, "name": name,
           "dimensions": [{"name": "Product", "hierarchies": {"Main": lines}, "attributes": {"Region": {"kind": "text"}},
                           "subsets": {"Apac": {"where": {"Region": "APAC"}}}},
                          {"name": "Measure", "elements": ["Units"]}],
           "cubes": [{"name": "Sales", "dimensions": ["Product", "Measure"], "default_type": "fixed(2)"}]}
    (d / "model.json").write_text(json.dumps(doc))
    subprocess.run([str(exe), "compile", str(d)], check=True, capture_output=True)


def test_kept_rights_follow_every_change(binary, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "ap", "east"))
    folder = _folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "ap", "--role", "apac")
    cli(binary, folder, "grant", "apac", "A", "write")
    cli(binary, folder, "principal", "east", "--role", "east")
    cli(binary, folder, "grant", "east", "A", "write")
    region = lambda p, v, **kw: ("boss", "write_cells", {"model": "A", "cube": "#_Product", **kw,  # noqa: E731
                                                       "cells": [{"cell": {"Product": p, "#_Product_": "Region"}, "value": v}]})
    look = lambda who, **kw: [  # noqa: E731
        (who, "search_elements", {"model": "A", "query": "P", "dimension": "Product", **kw}),
        (who, "read_cells", {"model": "A", "cube": "Sales", **kw, "cells": [{"Product": p, "Measure": "Units"} for p in PRODUCTS]}),
        (who, "read_slice", {"model": "A", "cube": "Sales", **kw, "rows": {"dimension": "Product", "parent": "All"}, "filter": {"Measure": "Units"}}),
        (who, "write_cells", {"model": "A", "cube": "Sales", **kw, "cells": [{"cell": {"Product": "P1", "Measure": "Units"}, "value": "1"}]}),
    ]
    calls = [region("P0", "APAC"), region("P4", "APAC"),
             ("boss", "create_sandbox", {"model": "A", "name": "g"}),
             ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "apac", "subset": "Apac", "right": "write"}),
             ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "east", "element": "East", "right": "write"}),
             ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"})]
    calls += look("ap") + look("east")
    calls += [region("P1", "APAC")] + look("ap")                     # a value changes in the model
    calls += [region("P0", "EMEA")] + look("ap")
    calls += [("ap", "create_sandbox", {"model": "A", "name": "s"})] + look("ap", sandbox="s")
    calls += [("boss", "create_sandbox", {"model": "A", "name": "v"}), region("P5", "APAC", sandbox="v")]
    calls += look("ap", sandbox="s") + look("ap")                     # another's sandbox changes nothing here
    calls += [("ap", "write_cells", {"model": "A", "sandbox": "s", "cube": "#_Product",
                                     "cells": [{"cell": {"Product": "P1", "#_Product_": "Region"}, "value": "EMEA"}]})]
    calls += look("ap", sandbox="s") + look("ap")                     # the value in its own sandbox: P1 leaves Apac there only
    calls += [("boss", "create_sandbox", {"model": "A", "name": "h"}),  # grants change
              ("boss", "save_grant", {"model": "A", "sandbox": "h", "dimension": "Product", "role": "east", "element": "East", "delete": True}),
              ("boss", "save_grant", {"model": "A", "sandbox": "h", "dimension": "Product", "role": "east", "element": "West", "right": "read"}),
              ("boss", "commit_sandbox", {"model": "A", "sandbox": "h"})]
    calls += look("east")
    calls += [("boss", "create_sandbox", {"model": "A", "name": "e"}),  # an element under a granted total
              ("boss", "add_elements", {"model": "A", "sandbox": "e", "dimension": "Product", "elements": ["P9"], "under": "West"}),
              ("boss", "commit_sandbox", {"model": "A", "sandbox": "e"})]
    calls += look("east") + look("ap")
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    texts = []
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            texts.append((who, tool, args.get("sandbox"), expected["result"]["content"][0]["text"]))
    finally:
        rust.close()

    # not a vacuous pass: the changes did change what the roles see
    seen = [{m["element"] for m in json.loads(t)["matches"]} for who, tool, _, t in texts if who == "ap" and tool == "search_elements"]
    assert len({frozenset(s) for s in seen}) >= 3, seen
    in_s = [{m["element"] for m in json.loads(t)["matches"]} for who, tool, sb, t in texts if who == "ap" and tool == "search_elements" and sb == "s"]
    assert "P1" in in_s[0] and "P1" not in in_s[-1], in_s  # its own sandbox's value counts
    assert not any("rror" in t[:40] for who, tool, _, t in texts if tool in ("save_grant", "commit_sandbox", "add_elements")), texts
