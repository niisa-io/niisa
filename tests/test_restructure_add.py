# SPDX-License-Identifier: AGPL-3.0-only
"""restructure_cube add (docs/cube-restructure.md, Order of work step 4): a dimension added to a
cube, its cells on one leaf of it (at, or where a read without the dimension looks), other cubes'
rules that read the cube pinned to read what they read, and the cube's history, spread patterns
and other sandboxes' writes following. Undo, revert and restore take it back. The Rust server
answers as the reference does."""

from __future__ import annotations

import json
import re

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import model_dir
from test_rust_server import check_parity

FX_CELL = {"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}
FIN = {"Entity": "NZ01", "Account": "Sales", "Department": "Sales Dept", "Time": "Jan", "Scenario": "Actual", "Currency": "NZD",
       "Measure": "Reporting Amt"}


def add(sandbox, cube="FX", op_id=None, **step):
    return ("restructure_cube", {"sandbox": sandbox, "cube": cube, "steps": [step], **({"op_id": op_id} if op_id else {})})


def read_fx(sandbox=None, **more):
    return ("read_cells", {"cube": "FX", "cells": [{**FX_CELL, **more}], **({"sandbox": sandbox} if sandbox else {})})


def read_fin(sandbox=None, **more):
    return ("read_cells", {"cube": "Finance", "cells": [{**FIN, **more}], **({"sandbox": sandbox} if sandbox else {})})


def fx(sandbox=None):
    return ("describe_model", {"cube": "FX", **({"sandbox": sandbox} if sandbox else {})})


VERSION = {"name": "Version", "description": "Plan versions", "elements": ["Plan A", "Plan B"]}


def refused():
    """Every refusal, in a sandbox that stays empty."""
    return [("create_sandbox", {"name": "bad"}),
            add("bad", add="Nope"), add("bad", add="Currency"), add("bad", add="#_Entity_"), add("bad", add=""), add("bad", add=3),
            add("bad", add="Scenario", at="Nope"), add("bad", add="Department", at="All Departments"),
            add("bad", add="Scenario", position=0), add("bad", add="Scenario", position=5), add("bad", add="Scenario", position="2"),
            add("bad", add="Scenario", position=True), add("bad", add="Scenario", where="last"),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{"add": "Scenario"}, {"add": "Scenario"}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{"add": "Scenario"}, {"remove": "Time", "keep": "sum"}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "FX", "steps": [{"order": ["Time", "Currency", "FX Measure"], "add": "Scenario"}]}),
            ("restructure_cube", {"sandbox": "bad", "cube": "#_Entity", "steps": [{"add": "Scenario"}]}),
            ("diff_sandbox", {"sandbox": "bad"}), ("discard_sandbox", {"sandbox": "bad"})]


def calls():
    return refused() + [
        ("create_sandbox", {}),  # sb2: stale, writes FX before the add commits
        ("write_cells", {"sandbox": "sb2", "cube": "FX", "cells": [{"cell": FX_CELL, "value": "0.7"}]}),
        ("create_sandbox", {}),  # sb3
        add("sb3", add="Scenario", position=2, op_id="a1"), add("sb3", add="Scenario", position=2, op_id="a1"),  # replayed
        fx("sb3"), fx(), read_fx("sb3", Scenario="Actual"), read_fx("sb3"), read_fin("sb3"),
        ("diff_sandbox", {"sandbox": "sb3"}),
        ("undo_structure", {"sandbox": "sb3", "steps": 1}), fx("sb3"), read_fx("sb3"),
        ("restructure_cube", {"sandbox": "sb3", "cube": "FX", "steps": [{"add": "Scenario"}, {"order": ["Scenario", "Currency", "Time", "FX Measure"]}]}),
        fx("sb3"),
        ("write_cells", {"sandbox": "sb3", "cube": "FX", "cells": [{"cell": {**FX_CELL, "Scenario": "Actual", "Time": "Feb"}, "value": "0.55"}]}),
        ("commit_sandbox", {"sandbox": "sb3"}),  # v1
        fx(), read_fx(Scenario="Actual"), read_fin(), ("export", {"what": "cube", "name": "FX"}),
        ("describe_model", {"document": True}),
        ("diff_sandbox", {"sandbox": "sb2"}), ("refresh_sandbox", {"sandbox": "sb2"}), read_fx("sb2", Scenario="Actual"), read_fin("sb2"),
        ("commit_sandbox", {"sandbox": "sb2"}),  # v2
        read_fx(Scenario="Actual"), read_fin(),
        ("explain_cell", {"cube": "FX", "cell": {**FX_CELL, "Scenario": "Actual"}}),
        # a flat dimension without a default: its first element takes the cells and becomes its default
        ("create_sandbox", {}), ("add_dimension", {"sandbox": "sb4", "dimension": VERSION}), ("commit_sandbox", {"sandbox": "sb4"}),  # v3
        ("create_sandbox", {}), add("sb5", add="Version"), fx("sb5"), ("describe_model", {"sandbox": "sb5", "dimension": "Version"}),
        read_fin("sb5"), ("commit_sandbox", {"sandbox": "sb5"}),  # v4
        # at given outside what a read without it looks at: rules read at at
        ("create_sandbox", {}), add("sb6", cube="Finance", add="Version", at="Plan B"), read_fin("sb6", Version="Plan B"),
        read_fin("sb6"), ("diff_sandbox", {"sandbox": "sb6"}), ("discard_sandbox", {"sandbox": "sb6"}),
        # back: revert the add, then restore past it
        ("create_sandbox", {"revert_version": 4}), fx("sb7"), ("commit_sandbox", {"sandbox": "sb7"}),  # v5
        ("create_sandbox", {"revert_version": 1}), fx("sb8"), read_fx("sb8"), read_fin("sb8"), ("diff_sandbox", {"sandbox": "sb8"}),
        ("commit_sandbox", {"sandbox": "sb8"}),  # v6
        fx(), read_fx(), read_fin(), ("describe_model", {"document": True}),
        ("create_sandbox", {"restore_version": 2}), fx("sb9"), read_fx("sb9", Scenario="Actual"), read_fin("sb9"),
        ("commit_sandbox", {"sandbox": "sb9"}),  # v7
        fx(), read_fin(), ("describe_model", {"document": True}),
    ]


def test_reference_answers(tmp_path):
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    api = Api(*load_model_dir(model_dir(tmp_path)))
    value = lambda r: r["cells"][0]["value"]  # noqa: E731
    sb = api.create_sandbox()["sandbox"]
    out = api.restructure_cube("FX", [{"add": "Scenario", "position": 2}], sandbox=sb)
    assert out["dimensions_added"][0]["at"] == "Actual", out
    assert out["rules_rewritten"][0]["now"].endswith("FX![Rate, Scenario:Actual]"), out
    assert api.describe_model(sandbox=sb, cube="FX")["cubes"][0]["dimensions"] == ["Currency", "Scenario", "Time", "FX Measure"]
    before = value(api.read_cells(cube="Finance", cells=[FIN]))
    assert value(api.read_cells(cube="Finance", cells=[FIN], sandbox=sb)) == before  # the pinned rule reads what it read
    api.commit_sandbox(sb)
    assert value(api.read_cells(cube="FX", cells=[{**FX_CELL, "Scenario": "Actual"}])) == "0.500000"
    assert value(api.read_cells(cube="Finance", cells=[FIN])) == before
    sb = api.create_sandbox(revert_version=1)["sandbox"]
    assert api.describe_model(sandbox=sb, cube="FX")["cubes"][0]["dimensions"] == ["Currency", "Time", "FX Measure"]
    assert value(api.read_cells(cube="FX", cells=[FX_CELL], sandbox=sb)) == "0.500000"
    api.commit_sandbox(sb)
    fin = next(c for c in api.describe_model(document=True)["document"]["cubes"] if c["name"] == "Finance")
    assert not any("Scenario:Actual" in (r["rule"] if isinstance(r, dict) else r) for r in fin["rules"]), fin  # the pin goes with it


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), calls(), guard=False)


def test_rule_warnings_after_an_add_compare_the_cell_where_it_was(binary, tmp_path):  # noqa: F811
    """A cube with a rule cell left empty (its FX rate cleared) gets a dimension: validate and
    commit compare each rule cell with the base at its place there (the base's cube has one
    dimension fewer); the Rust server indexed the base with the new shape and failed."""
    calls = [("create_sandbox", {}), ("write_cells", {"sandbox": "sb1", "cube": "FX", "cells": [{"cell": FX_CELL, "value": None}]}),
             ("add_dimension", {"sandbox": "sb1", "dimension": VERSION}), ("commit_sandbox", {"sandbox": "sb1"}), read_fin(),
             ("create_sandbox", {}), add("sb2", cube="Finance", add="Version"), ("validate_sandbox", {"sandbox": "sb2"}),
             ("commit_sandbox", {"sandbox": "sb2"}), read_fin(), read_fin(Version="Plan A")]
    check_parity(binary, model_dir(tmp_path), calls, guard=False)


def test_rule_warnings_after_a_one_element_add(binary, tmp_path):  # noqa: F811
    """A one-element add keeps every value, so validate and commit skip the scan for rule cells
    the sandbox newly leaves empty (Dec 6: most of a structure commit at full size), but only
    with no writes: an FX rate cleared after the add, or before it, still warns; one already
    empty in the base does not."""
    single = {"name": "Plan", "description": "One plan", "elements": ["Only"]}
    clear = lambda sb, **more: ("write_cells", {"sandbox": sb, "cube": "FX", "cells": [{"cell": {**FX_CELL, **more}, "value": None}]})
    calls = [("create_sandbox", {}), ("add_dimension", {"sandbox": "sb1", "dimension": single}), add("sb1", cube="Finance", add="Plan"),
             ("validate_sandbox", {"sandbox": "sb1"}), clear("sb1"), ("validate_sandbox", {"sandbox": "sb1"}),
             ("commit_sandbox", {"sandbox": "sb1"}), read_fin(Plan="Only"),
             ("create_sandbox", {}), ("add_dimension", {"sandbox": "sb2", "dimension": {**single, "name": "Plan2"}}),
             add("sb2", cube="FX", add="Plan2"), ("validate_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}),
             ("create_sandbox", {}), ("write_cells", {"sandbox": "sb3", "cube": "FX", "cells": [{"cell": {**FX_CELL, "Plan2": "Only"}, "value": "0.6"}]}),
             ("commit_sandbox", {"sandbox": "sb3"}),
             ("create_sandbox", {}), clear("sb4", Plan2="Only"), ("add_dimension", {"sandbox": "sb4", "dimension": {**single, "name": "Plan3"}}),
             add("sb4", cube="Finance", add="Plan3"), ("validate_sandbox", {"sandbox": "sb4"}), ("commit_sandbox", {"sandbox": "sb4"}),
             read_fin(Plan="Only", Plan3="Only")]
    check_parity(binary, model_dir(tmp_path), calls, guard=False)


def test_an_added_dimension_survives_a_restart(binary, tmp_path):  # noqa: F811
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(model_dir(tmp_path))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return out["result"]["isError"], json.loads(out["result"]["content"][0]["text"])

    s = durable(binary, engine, tmp_path, "1")
    try:
        sid = call(s, "create_sandbox")[1]["sandbox"]
        assert not call(s, "restructure_cube", sandbox=sid, cube="FX", steps=[{"add": "Scenario"}])[0]
        assert not call(s, "commit_sandbox", sandbox=sid)[0]
        fin = call(s, "read_cells", cube="Finance", cells=[FIN])[1]["cells"][0]["value"]
    finally:
        s.close()
    s = durable(binary, engine, tmp_path, "2")
    try:
        assert call(s, "describe_model", cube="FX")[1]["cubes"][0]["dimensions"] == ["Currency", "Time", "FX Measure", "Scenario"]
        assert call(s, "read_cells", cube="FX", cells=[{**FX_CELL, "Scenario": "Actual"}])[1]["cells"][0]["value"] == "0.500000"
        assert call(s, "read_cells", cube="Finance", cells=[FIN])[1]["cells"][0]["value"] == fin
        sid = call(s, "create_sandbox", revert_version=1)[1]["sandbox"]
        assert not call(s, "commit_sandbox", sandbox=sid)[0]
    finally:
        s.close()
    # an add and its undo are read the same by builds before remove: no format 2 (Dec 8)
    assert json.loads((engine / "state.json").read_text())["format"] == 1
    s = durable(binary, engine, tmp_path, "3")
    try:
        assert call(s, "describe_model", cube="FX")[1]["cubes"][0]["dimensions"] == ["Currency", "Time", "FX Measure"]
        assert call(s, "read_cells", cube="FX", cells=[FX_CELL])[1]["cells"][0]["value"] == "0.500000"
    finally:
        s.close()


BEFORE_ADD = [
    ("create_sandbox", {"name": "r1"}),
    ("write_cells", {"sandbox": "r1", "cube": "FX", "cells": [{"cell": FX_CELL, "value": "0.7"}]}),
    ("commit_sandbox", {"sandbox": "r1"}),  # v1: history in the old shape
    ("load_data", {"cube": "FX", "file": "fx.csv"}),  # v2: a history file in the old shape
    ("create_sandbox", {"name": "r2"}), add("r2", add="Scenario", position=2), ("commit_sandbox", {"sandbox": "r2"}),  # v3
    ("create_sandbox", {"name": "r3"}),
    ("write_cells", {"sandbox": "r3", "cube": "FX", "cells": [{"cell": {**FX_CELL, "Scenario": "Actual", "Currency": "AUD"}, "value": "0.4"}]}),
    ("commit_sandbox", {"sandbox": "r3"}),  # v4: in the new shape
]

AFTER_ADD = [
    fx(), read_fx(Scenario="Actual"), read_fx(Scenario="Actual", Time="Feb"), read_fx(Scenario="Actual", Currency="AUD"), read_fx(Scenario="Actual", Currency="AUD", Time="Feb"),
    read_fin(), ("activity", {"cube": "FX", "version": 1}), ("activity", {"cube": "FX", "version": 2}),
    ("activity", {"cube": "FX", "version": 4}), ("export", {"what": "cube", "name": "FX"}),
    # back past the add: history written in either shape
    ("create_sandbox", {"name": "r4", "revert_version": 2}), fx("r4"), read_fx("r4"), read_fx("r4", Time="Feb"), read_fin("r4"),
    ("diff_sandbox", {"sandbox": "r4"}), ("discard_sandbox", {"sandbox": "r4"}),
    ("create_sandbox", {"name": "r5", "revert_version": 1}), read_fx("r5"), read_fx("r5", Time="Feb"), ("discard_sandbox", {"sandbox": "r5"}),
    # only the write in the new shape taken back
    ("create_sandbox", {"name": "r6", "revert_version": 4}), read_fx("r6", Scenario="Actual", Currency="AUD"), read_fx("r6", Scenario="Actual"),
    ("commit_sandbox", {"sandbox": "r6"}),  # v5
    read_fx(Scenario="Actual", Currency="AUD"), read_fx(Scenario="Actual", Currency="AUD", Time="Feb"), ("activity", {"cube": "FX", "version": 5}),
]


@pytest.mark.parametrize("stop", ["close", "kill", "checkpoint", "segments"])
def test_history_and_files_from_before_an_add_survive_a_restart(binary, tmp_path, stop):  # noqa: F811
    """Cells, history and history files written in the cube's old shape, read in the new one
    after a restart (log replay, a checkpoint's base, segments from before the add), answer as a
    server that never stopped."""
    import os
    import signal
    import subprocess
    import shutil
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    imp = tmp_path / "import"
    imp.mkdir()
    (imp / "fx.csv").write_text("Currency,Time,FX Measure,value\nNZD,Feb,Rate,0.66\nAUD,Feb,Rate,0.61\n")
    env = {**os.environ, "NIISA_IMPORT_DIR": str(imp)}
    env.pop("NIISA_CRASH_AT", None)
    if stop == "segments":
        env["NIISA_CHECKPOINT_BYTES"] = "1"  # a checkpoint (segments) after every commit
    engine = export_dir(model_dir(tmp_path))
    still = tmp_path / "still"
    shutil.copytree(engine, still)

    def serve(d, name):
        return RustServer(binary, d, durable=True, env=env, stderr_path=tmp_path / f"{name}.err")

    def run(s, calls):
        out = []
        for i, (tool, args) in enumerate(calls, start=1):
            r = s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
            body = json.loads(r["content"][0]["text"])
            for k in ("context", "open_sandboxes", "ts", "elapsed_seconds", "seconds", "sandbox", "discarded"):
                if isinstance(body, dict):
                    body.pop(k, None)
            out.append((r["isError"], body))
        return out

    s = serve(still, "still")
    try:
        first = run(s, BEFORE_ADD)
        want = run(s, AFTER_ADD)
    finally:
        s.close()
    assert not any(e for e, _ in first), [x for x in first if x[0]]
    s = serve(engine, "1")
    assert run(s, BEFORE_ADD) == first
    if stop == "kill":
        s.proc.send_signal(signal.SIGKILL)
        s.proc.wait()
    else:
        s.close()
    if stop == "checkpoint":
        subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
    s = serve(engine, "2")
    try:
        got = run(s, AFTER_ADD)
    finally:
        s.close()
    strip = lambda xs: json.loads(re.sub(r"\bsb[0-9]+\b", "sbN", json.dumps(xs).replace(str(still), "X").replace(str(engine), "X")))  # noqa: E731
    assert not any(e for e, _ in want), [x for x in want if x[0]]
    for n, (g, w) in enumerate(zip(strip(got), strip(want))):
        assert g == w, (n, AFTER_ADD[n], g, w)


def test_an_added_dimension_through_niisa_model_and_compile(binary, tmp_path):  # noqa: F811
    """`niisa model` writes the document with the dimension in the cube; compiled back into the
    engine directory keeping the commits, the cells (stored before the add) read on its element,
    and the add is not applied twice."""
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(model_dir(tmp_path))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return out["result"]["isError"], json.loads(out["result"]["content"][0]["text"])

    s = durable(binary, engine, tmp_path, "1")
    try:
        sid = call(s, "create_sandbox")[1]["sandbox"]
        assert not call(s, "restructure_cube", sandbox=sid, cube="FX", steps=[{"add": "Scenario"}])[0]
        assert not call(s, "commit_sandbox", sandbox=sid)[0]
        fin = call(s, "read_cells", cube="Finance", cells=[FIN])[1]["cells"][0]["value"]
    finally:
        s.close()
    out = tmp_path / "written"
    subprocess.run([str(binary), "model", str(engine), "--out", str(out)], check=True, capture_output=True, text=True)
    doc = json.loads((out / "model.json").read_text())
    fx_doc = next(c for c in doc["cubes"] if c["name"] == "FX")
    assert fx_doc["dimensions"][-1] == "Scenario" and fx_doc["added_at"] == {"Scenario": "Actual"}, fx_doc
    r = subprocess.run([str(binary), "compile", str(out), "--out", str(engine)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    s = durable(binary, engine, tmp_path, "2")
    try:
        assert call(s, "describe_model", cube="FX")[1]["cubes"][0]["dimensions"] == ["Currency", "Time", "FX Measure", "Scenario"]
        assert call(s, "read_cells", cube="FX", cells=[{**FX_CELL, "Scenario": "Actual"}])[1]["cells"][0]["value"] == "0.500000"
        assert call(s, "read_cells", cube="Finance", cells=[FIN])[1]["cells"][0]["value"] == fin
    finally:
        s.close()
