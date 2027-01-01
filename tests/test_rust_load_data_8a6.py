# SPDX-License-Identifier: AGPL-3.0-only
"""load_data (stage plan 8a.6) on the Rust server against the reference: the same responses for
files in the import folder (CSV with commas, semicolons or tabs, a byte order mark, quotes and
`#value`; Parquet), every refusal reason, round, skip_refused, dry_run, mode set and add, clear,
op_id, and the reads, history and reverts after a load; scripted, then random. Then a durable
server keeps a load across a restart, and `niisa load` loads into a cube added through MCP."""

from __future__ import annotations

import json
import random
import subprocess
import re

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import run
from test_rust_server import RustServer, check_parity, export_dir, hand_built_model_dir, same

DIMS = ["Entity", "Account", "Department", "Time", "Scenario", "Currency", "Measure"]
HEADER = ",".join(DIMS) + ",value"
AT = {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}


def cell(account, **at):
    return {**AT, "Account": account, **at}


def row(account, value, sep=",", **at):
    c = cell(account, **at)
    return sep.join([c[d] for d in DIMS] + [value])


def read(*accounts, **at):
    return ("read_cells", {"cube": "Finance", "cells": [cell(a, **at) for a in accounts]})


def load(file, **kw):
    return ("load_data", {"cube": "Finance", "file": file, **kw})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    d = hand_built_model_dir(tmp_path / "m", text=True, attributes=True)
    imp = tmp_path / "import"
    imp.mkdir()
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imp))
    return d, imp


def write_files(imp):
    (imp / "basic.csv").write_text("\n".join([HEADER, row("Sales", "100"), row("Services", "25.5"), row("Sales", "120.25", Time="Feb"),
                                              row("Sales", "7"), ""]) + "\n")
    # Semicolons, a byte order mark, '#Value', CRLF, a blank line, quotes holding the separator.
    (imp / "semi.csv").write_text("﻿" + ";".join(DIMS) + ";#Value\r\n" + row("Materials", "-3.5", ";") + "\r\n\r\n"
                                  + row("Salaries", '"1234.5"', ";") + "\r\n"
                                  + ";".join(["AU01", "Services", "Ops", "Feb", "Actual", "AUD", "Local Amt", '"7;5"']) + "\r\n" + row("Salaries", "1.5E+2", ";", Time="Feb") + "\r\n")
    # As many commas as semicolons in the header: comma wins, so this file has no Entity column.
    (imp / "tie.csv").write_text(";".join(DIMS) + ";value;note,,,,,,,,\n" + row("Sales", "1", ";") + ";x\n")
    (imp / "tabs.csv").write_text("\t".join(DIMS) + "\tvalue\n" + row("Sales", "1", "\t", Entity="NZ01", Currency="NZD") + "\n")
    # Every refusal reason, and rows that pass among them.
    bad = [HEADER,
           row("Sales", "10.005"),                      # decimals (rounds up to 10.01)
           row("Services", "-0.004"),                   # decimals (rounds to zero: clears)
           row("Nope", "1"),                            # unknown element
           row("Revenue", "1"),                         # a total
           row("Salaries", "1", Measure="Reporting Amt"),  # a rule cell
           row("Margin %", "1"),                        # a float cell
           row("Sales", "abc", Time="Feb"),             # not a number
           row("Sales", "1e30", Department="Corporate"),  # too large
           row("Headcount", "12.25"),                   # fixed(1): decimals
           "AU01,Sales,Ops,Jan,Actual,AUD",             # too few columns
           row("Comment", "x" * 70_000),                # text too long
           row("Utilisation", "0.33335"),               # fixed(4): rounds to 0.3334
           row("Visits", "  42  "),
           row("Comment", '"Said ""hold"", then\nlater, go"'),
           row("Comment", "", Time="Feb"),
           row("Sales", "-0", Department="Sales Dept"),
           ""]
    (imp / "bad.csv").write_text("\n".join(bad) + "\n")
    # Decimal commas (semicolon-separated): read with decimal ',', refused (with a hint) without.
    (imp / "comma.csv").write_text("\n".join([";".join(DIMS) + ";value",
                                              row("Sales", "1.234,5", ";"), row("Services", "-0,25", ";"), row("Materials", "12,5", ";"),
                                              row("Salaries", "1.234.567,891", ";"),  # decimals
                                              row("Headcount", "1.23,4", ";"), row("Visits", '"1,2,3"', ";"),  # not numbers either way
                                              row("Utilisation", "+,5", ";"), row("Sales", "1.234", ";", Time="Feb"),
                                              row("Services", "2,5e2", ";", Time="Feb"), row("Materials", "12.5", ";", Time="Feb"),
                                              row("Visits", "1234.567,8", ";", Time="Feb")]) + "\n")
    # A second cube, for loads of several cubes in one call.
    (imp / "fx.csv").write_text("Currency,Time,FX Measure,value\nNZD,Jan,Rate,0.92\nNZD,Feb,Rate,0.915\nAUD,Feb,Closing Rate,1\n")
    (imp / "fx_bad.csv").write_text("Currency,Time,FX Measure,value\nNZD,Jan,Rate,0.1234567\nNZD,Mar,Rate,1\nNZD,Feb,Rate,0.9\n")
    (imp / "texty.csv").write_text("\n".join([HEADER, row("Comment", "first"), row("Comment", "second"), row("Comment", " spaced ", Time="Feb")]) + "\n")
    (imp / "big.csv").write_text("\n".join([HEADER, row("Sales", "9" * 17)]) + "\n")
    (imp / "nocol.csv").write_text("Entity,Account,value\nAU01,Sales,1\n")
    (imp / "novalue.csv").write_text(",".join(DIMS) + ",amount\n" + row("Sales", "1") + "\n")
    (imp / "empty.csv").write_text("")
    (imp / "latin.csv").write_bytes((HEADER + "\n" + row("Sales", "1") + ",\xe9\n").encode("latin-1"))
    (imp / "notes.txt").write_text("not data")
    sub = imp / "monthly"
    sub.mkdir()
    (sub / "02.csv").write_text("\n".join([HEADER, row("Sales", "2", Time="Feb"), row("Services", "5")]) + "\n")
    (sub / "01.csv").write_text("\n".join([HEADER, row("Sales", "1"), row("Services", "4")]) + "\n")
    (sub / "readme.md").write_text("skip me")
    (imp / "nothing").mkdir()
    import pyarrow as pa
    import pyarrow.parquet as pq
    cols = {d: [] for d in DIMS}
    vals = []
    for account, value, time in [("Sales", "11.11", "Jan"), ("Materials", "2", "Feb"), ("Nope", "1", "Jan")]:
        c = cell(account, Time=time)
        for d in DIMS:
            cols[d].append(c[d])
        vals.append(value)
    pq.write_table(pa.table({**cols, "Value": vals}), imp / "data.parquet")
    pq.write_table(pa.table({**{d: [cell("Sales")[d]] for d in DIMS}, "value": pa.array([3], pa.int64())}), imp / "ints.parquet")


def scripted_calls():
    leaves = ["Sales", "Services", "Materials", "Salaries", "Headcount", "Utilisation", "Visits", "Comment"]
    return [
        # Refusals before any file is read.
        ("load_data", {"file": "basic.csv"}),
        ("load_data", {"cube": "Nope", "file": "basic.csv"}),
        load("basic.csv", mode="scale"),
        ("load_data", {"cube": "#_Entity", "file": "basic.csv"}),
        load(None), load([]), load(["basic.csv", ""]), load(5),
        load("../m/model.json"), load("/etc/hosts"), load("C:basic.csv"), load("a\\b.csv"),
        load("basci.csv"), load("notes.txt"), load("nothing"), load("nothing/"),
        load("nocol.csv"), load("tie.csv"), load("novalue.csv"), load("empty.csv"), load("latin.csv"),
        # Refused rows: nothing loads; then dry runs list them, with and without round.
        load("bad.csv"),
        load("bad.csv", dry_run=True),
        load("bad.csv", dry_run=True, round=True),
        load("bad.csv", round=True),
        read(*leaves),
        # Loads.
        load("basic.csv"),
        read(*leaves), read("Sales", Time="Feb"),
        load("basic.csv", op_id="b1"), load("basic.csv", op_id="b1"),
        load("semi.csv"), load("semi.csv", skip_refused=True), load("tabs.csv"), read("Materials", "Salaries"), read("Salaries", Time="Feb"),
        read("Sales", Entity="NZ01", Currency="NZD"),
        load("bad.csv", round=True, skip_refused=True),
        read(*leaves), read("Comment", Time="Feb"),
        load("texty.csv"), read("Comment"), read("Comment", Time="Feb"),
        load("texty.csv", mode="add"),
        load("big.csv"), load("big.csv", mode="add"),
        # add: rows add up, onto what is there.
        load("basic.csv", mode="add"), read("Sales", "Services"), read("Sales", Time="Feb"),
        load("monthly"), load("monthly/", mode="add"), load(["monthly/01.csv", "basic.csv"]), read("Sales", "Services"),
        load("data.parquet"), load("data.parquet", skip_refused=True), load("ints.parquet"), read("Sales", "Materials", Time="Feb"),
        # clear: a slice, then everything.
        load("basic.csv", clear={"Time": "Feb"}, dry_run=True),
        load("basic.csv", clear={"Time": "Feb", "Account": "Revenue"}),
        read("Sales", "Services", Time="Feb"), read("Materials", Time="Feb"),
        load("tabs.csv", clear={"Entity": "NZ01"}, mode="add"),
        load("basic.csv", clear={"Nope": "x"}), load("basic.csv", clear={"Time": "Mar"}), load("basic.csv", clear=["Time"]),
        load("basic.csv", clear={}),
        read(*leaves), read("Comment", Time="Feb"), read("Sales", Entity="NZ01", Currency="NZD"),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"},
                        "columns": {"dimension": "Time", "parent": "FY"}, "filter": {k: v for k, v in AT.items() if k != "Time"}}),
        # History, revert and a stale sandbox.
        ("explain_cell", {"cube": "Finance", "cell": cell("Sales")}),
        ("create_sandbox", {"name": "stale"}),
        load("monthly"),
        ("commit_sandbox", {"sandbox": "stale"}),
        ("create_sandbox", {"name": "undo", "revert_version": 3}),
        ("commit_sandbox", {"sandbox": "undo"}),
        read(*leaves),
        ("explain_cell", {"cube": "Finance", "cell": cell("Services")}),
        ("explain_cell", {"cube": "Finance", "cell": cell("Comment")}),
        # Several cubes in one call: one commit, a report per cube.
        ("load_data", {"loads": [{"cube": "Finance", "file": "basic.csv"}, {"cube": "FX", "file": "fx.csv"}], "dry_run": True}),
        ("load_data", {"loads": [{"cube": "FX", "file": ["fx.csv"]}, {"cube": "Finance", "file": "monthly", "mode": "add", "clear": {"Time": "Feb"}}],
                       "op_id": "two"}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}], "op_id": "two"}),
        ("read_cells", {"cube": "FX", "cells": [{"Currency": "NZD", "Time": t, "FX Measure": "Rate"} for t in ["Jan", "Feb", "FY"]]}),
        read("Sales", "Services"), read("Sales", Time="Feb"),
        ("explain_cell", {"cube": "FX", "cell": {"Currency": "NZD", "Time": "Feb", "FX Measure": "Rate"}}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx_bad.csv"}, {"cube": "Finance", "file": "bad.csv"}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx_bad.csv", "clear": {}}, {"cube": "Finance", "file": "bad.csv"}],
                       "skip_refused": True, "round": True}),
        ("read_cells", {"cube": "FX", "cells": [{"Currency": c, "Time": t, "FX Measure": m} for c in ["NZD", "AUD"] for t in ["Jan", "Feb"]
                                                for m in ["Rate", "Closing Rate"]]}),
        ("create_sandbox", {"name": "undo_two", "revert_version": 19}), ("diff_sandbox", {"sandbox": "undo_two"}),
        ("commit_sandbox", {"sandbox": "undo_two"}),
        ("read_cells", {"cube": "FX", "cells": [{"Currency": "NZD", "Time": t, "FX Measure": "Rate"} for t in ["Jan", "Feb"]]}),
        # Refused calls.
        ("load_data", {"loads": []}), ("load_data", {"loads": "fx.csv"}), ("load_data", {"loads": [5]}),
        ("load_data", {"loads": [{"cube": "FX"}]}), ("load_data", {"loads": [{"file": "fx.csv"}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv", "round": True}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}, {"cube": "fx", "file": "fx.csv"}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}], "cube": "FX"}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}], "mode": "add"}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv", "mode": "sum"}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}, {"cube": "Nope", "file": "fx.csv"}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}, {"cube": "#_Entity", "file": "fx.csv"}]}),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}, {"cube": "Finance", "file": "fx.csv"}]}),
        ("load_data", {"loads": None}), ("load_data", {"loads": [{"cube": "FX", "file": "nope.csv"}]}),
        # Decimal commas: a hint, the option, then the model's setting as the default.
        load("comma.csv"), load("comma.csv", dry_run=True),
        load("comma.csv", decimal=",", dry_run=True), load("comma.csv", decimal=","),
        load("comma.csv", decimal=",", round=True, skip_refused=True),
        read(*leaves), read("Sales", "Services", "Materials", Time="Feb"),
        load("comma.csv", decimal=";"), load("comma.csv", decimal=5), load("comma.csv", decimal=None, dry_run=True),
        ("create_sandbox", {"name": "fmt"}),
        ("set_metadata", {"sandbox": "fmt", "settings": {"decimal": ";"}}),
        ("set_metadata", {"sandbox": "fmt", "settings": {"decimal": ","}}),
        ("commit_sandbox", {"sandbox": "fmt"}),
        ("describe_model", {}),
        load("comma.csv", round=True, skip_refused=True, mode="add"), read("Sales", "Services"),
        load("basic.csv"), load("basic.csv", decimal="."), read("Sales", "Services"),
        ("describe_model", {}),
    ]


def test_scripted_parity(binary, setup):
    d, imp = setup
    write_files(imp)
    check_parity(binary, d, scripted_calls(), guard=False)


def random_calls(rng, imp, n, most_rows=12):
    leaves = [("Sales", "fixed(2)"), ("Services", "fixed(2)"), ("Materials", "fixed(2)"), ("Salaries", "fixed(2)"),
              ("Headcount", "fixed(1)"), ("Utilisation", "fixed(4)"), ("Visits", "fixed(2)"), ("Comment", "text"),
              ("Revenue", "total"), ("Nope", "unknown")]
    places = [dict(Entity=e, Department=dp, Time=t, Currency=c) for e in ["AU01", "NZ01"] for dp in ["Sales Dept", "Ops", "Corporate"]
              for t in ["Jan", "Feb"] for c in ["AUD", "NZD"]]
    calls = []
    for i in range(n):
        rows = [HEADER]
        for _ in range(rng.randint(0, most_rows)):
            account, kind = rng.choice(leaves)
            if kind == "text":
                value = rng.choice(["", "note", '"a, b"', "x y"])
            else:
                value = rng.choice(["0", "", "1", "-2.5", "12.345", "0.0049", "1.25E+2", "3.14159", "99", "-0.5", "abc"])
            rows.append(row(account, value, **rng.choice(places)))
        (imp / f"r{i}.csv").write_text("\n".join(rows) + "\n")
        kw = {}
        if rng.random() < 0.4:
            kw["mode"] = "add"
        if rng.random() < 0.5:
            kw["round"] = True
        if rng.random() < 0.6:
            kw["skip_refused"] = True
        if rng.random() < 0.15:
            kw["dry_run"] = True
        if rng.random() < 0.2:
            kw["clear"] = rng.choice([{}, {"Time": "Feb"}, {"Entity": "NZ01"}, {"Account": "Revenue", "Time": "Jan"}])
        files = f"r{i}.csv" if rng.random() < 0.8 else [f"r{i}.csv", f"r{rng.randrange(i + 1)}.csv"]
        calls.append(load(files, **kw))
        if rng.random() < 0.3:
            calls.append(read(*[a for a, k in leaves[:8]], **rng.choice(places)))
        if rng.random() < 0.1:
            calls.append(("explain_cell", {"cube": "Finance", "cell": cell(rng.choice(leaves[:8])[0], **rng.choice(places))}))
    calls.append(("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"},
                                 "columns": {"dimension": "Entity", "parent": "Group"}, "filter": {"Measure": "Local Amt", "Time": "FY"}}))
    return calls


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_parity(binary, setup, seed):
    d, imp = setup
    check_parity(binary, d, random_calls(random.Random(seed), imp, 70), guard=False)


def test_durable_load_survives_a_restart(binary, setup, tmp_path):
    d, imp = setup
    write_files(imp)
    engine = export_dir(d)
    message = lambda i, tool, args: {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}  # noqa: E731

    def body(server, i, tool, args):
        r = server.handle(message(i, tool, args))["result"]
        return json.loads(r["content"][0]["text"]), r["isError"]

    first = RustServer(binary, engine, durable=True)
    loaded, err = body(first, 1, *load("basic.csv", op_id="once"))
    assert not err and loaded["cells_changed"] == 3, loaded
    first.close()
    second = RustServer(binary, engine, durable=True)
    got, _ = body(second, 2, *read("Sales", "Services"))
    assert [c["value"] for c in got["cells"]] == ["7.00", "25.50"]
    again, _ = body(second, 3, *load("basic.csv", op_id="once"))
    assert again.get("replayed") is True and again["committed_version"] == loaded["committed_version"]
    history, _ = body(second, 4, "explain_cell", {"cube": "Finance", "cell": cell("Sales")})
    assert history["history"][-1]["new"] == "7.00"
    second.close()


RESTART = ("restart", None)


def ids(v):
    """Sandbox ids as 'sb': a restarted server numbers new sandboxes from a reserved block."""
    if isinstance(v, dict):
        return {k: ids(x) for k, x in v.items()}
    if isinstance(v, list):
        return [ids(x) for x in v]
    return re.sub(r"\bsb\d+\b", "sb", v) if isinstance(v, str) else v


@pytest.mark.parametrize("checkpoint_every_commit", [False, True])
def test_durable_loads_at_parity_across_restarts(binary, setup, checkpoint_every_commit):
    """A load's history lives in a file of its own (8a.6 part 2): explain_cell, reverts, refresh
    and diff read it before and after restarts and checkpoints, as the reference answers."""
    import os
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    from test_rust_server import py_handle
    d, imp = setup
    write_files(imp)
    model, data = load_model_dir(d)
    py = mcp_server.Server(Api(model, data))
    engine = export_dir(d)
    env = {**os.environ, **({"NIISA_CHECKPOINT_BYTES": "1"} if checkpoint_every_commit else {})}
    leaves = ["Sales", "Services", "Materials", "Salaries", "Headcount", "Comment"]
    explain = lambda a, **at: ("explain_cell", {"cube": "Finance", "cell": cell(a, **at)})  # noqa: E731
    calls = [
        load("basic.csv"), load("monthly", mode="add", op_id="m"), RESTART,
        explain("Sales"), explain("Services"), explain("Sales", Time="Feb"), load("monthly", mode="add", op_id="m"),
        ("create_sandbox", {"name": "stale"}),
        ("write_cells", {"sandbox": "stale", "cube": "Finance", "cells": [{"cell": cell("Sales"), "value": 5}]}),
        load("basic.csv", mode="add"),
        ("diff_sandbox", {"sandbox": "stale"}), ("refresh_sandbox", {"sandbox": "stale"}), ("discard_sandbox", {"sandbox": "stale"}),
        RESTART,
        ("create_sandbox", {"name": "undo", "revert_version": 2}), ("diff_sandbox", {"sandbox": "undo"}),
        ("commit_sandbox", {"sandbox": "undo"}),
        ("write_cells", {"cube": "Finance", "cells": [{"cell": cell("Services"), "value": 9}]}),
        RESTART,
        ("create_sandbox", {"name": "undo1", "revert_version": 1}), ("commit_sandbox", {"sandbox": "undo1"}),
        read(*leaves), explain("Sales"), explain("Services"),
        load("bad.csv", round=True, skip_refused=True), load("texty.csv"), RESTART,
        read(*leaves), explain("Comment"), explain("Utilisation"),
        ("create_sandbox", {"name": "undo7", "revert_version": 7}), ("commit_sandbox", {"sandbox": "undo7"}), RESTART,
        read(*leaves), explain("Comment"), explain("Sales"),
        ("load_data", {"loads": [{"cube": "FX", "file": "fx.csv"}, {"cube": "Finance", "file": "basic.csv", "mode": "add"}]}), RESTART,
        read(*leaves), ("explain_cell", {"cube": "FX", "cell": {"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}}),
        ("create_sandbox", {"name": "undo10", "revert_version": 10}), ("diff_sandbox", {"sandbox": "undo10"}), ("commit_sandbox", {"sandbox": "undo10"}), RESTART,
        read(*leaves), ("read_cells", {"cube": "FX", "cells": [{"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}]}),
    ]
    rust = RustServer(binary, engine, durable=True, env=env)
    try:
        for i, (tool, args) in enumerate(calls, start=1):
            if tool == "restart":
                rust.close()
                rust = RustServer(binary, engine, durable=True, env=env)
                continue
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py, message), rust.handle(message)
            for r in (expected, got):
                r["result"]["content"][0]["text"] = json.dumps(ids(json.loads(r["result"]["content"][0]["text"])))
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {json.dumps(args)}\n{exc}") from None
    finally:
        rust.close()
    assert len(list((engine / "loads").glob("v*.load"))) == 7


def test_niisa_load_into_a_cube_added_through_mcp(binary, setup, tmp_path):
    """`niisa load` read dimensions from api.json, which holds only compiled ones, and failed on
    a cube added through MCP (found loading a P&L into a model built in Claude Desktop)."""
    d, imp = setup
    engine = export_dir(d)
    server = RustServer(binary, engine, durable=True)
    calls = [("create_sandbox", {"name": "build"}),
             ("add_dimension", {"sandbox": "build", "dimension": {"name": "Client", "elements": ["A", "B"]}}),
             ("add_cube", {"sandbox": "build", "cube": {"name": "Sales", "dimensions": ["Client", "Time"]}}),
             ("commit_sandbox", {"sandbox": "build"})]
    for i, (tool, args) in enumerate(calls):
        r = server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        assert not r["result"]["isError"], r
    server.close()
    f = tmp_path / "sales.csv"
    f.write_text("﻿Client;Time;#Value\nA;Jan;1.005\nB;Feb;2\nC;Jan;3\n")
    report = json.loads(run(binary, "load", engine, "Sales", f).stdout)
    assert report["refused"] == 2 and "suggestion" in report, report
    report = json.loads(run(binary, "load", engine, "Sales", f, "--round").stdout)
    assert (report["loaded"], report["rounded"], report["cells_after"]) == (2, 1, 2), report


def test_a_load_over_the_memory_limit_is_refused(binary, setup, tmp_path):
    """Admission (8a.6): a load that would take the server past NIISA_MEMORY_LIMIT is refused
    before any file is read, and nothing changes; `niisa load` checks the same."""
    import os
    d, imp = setup
    write_files(imp)
    engine = export_dir(d)
    for limit, refused in [("1M", True), ("100%", False)]:
        server = RustServer(binary, engine, durable=True, env={**os.environ, "NIISA_MEMORY_LIMIT": limit})
        try:
            r = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "load_data", "arguments": {"cube": "Finance", "file": "basic.csv"}}})
            body = json.loads(r["result"]["content"][0]["text"])
            assert r["result"]["isError"] is refused, body
            if refused:
                assert body["error"] == "DataError" and "needs about" in body["problem"] and "NIISA_MEMORY_LIMIT=1M" in body["problem"], body
                assert "split the file" in body["suggestion"], body
            else:  # version 1: the refused load committed nothing
                assert body["committed_version"] == 1, body
        finally:
            server.close()
    f = tmp_path / "rows.csv"
    f.write_text("\n".join([HEADER, row("Sales", "1")]) + "\n")
    r = subprocess.run([str(binary), "load", str(engine), "Finance", str(f)], capture_output=True, text=True,
                       env={**os.environ, "NIISA_MEMORY_LIMIT": "1M"})
    assert r.returncode != 0 and "needs about" in r.stderr, r.stderr


@pytest.mark.parametrize("seed", [4, 5])
def test_random_parity_large_files(binary, setup, seed):
    """Files of up to 2,000 rows over a few hundred cells: many rows per cell, so add mode sums
    long runs and set mode keeps the last of many (load planning on every core, Nov 28)."""
    d, imp = setup
    check_parity(binary, d, random_calls(random.Random(seed), imp, 12, most_rows=2000), guard=False)


@pytest.mark.parametrize("seed", [4, 6])
def test_parallel_plan_matches_row_by_row(binary, setup, seed, monkeypatch):
    """A set-mode load planned on every core (Dec 26; from 100,000 rows) plans the same cells as
    one row at a time: forced on every load here, each checked against the row-by-row plan
    (NIISA_CHECK_PAR_PLAN), and the responses at parity with the reference."""
    monkeypatch.setenv("NIISA_PAR_PLAN_MIN", "1")
    monkeypatch.setenv("NIISA_CHECK_PAR_PLAN", "1")
    d, imp = setup
    check_parity(binary, d, random_calls(random.Random(seed), imp, 12, most_rows=2000), guard=False)


def test_a_deleted_elements_name_is_unknown(binary, setup):  # noqa: F811
    """A file's row for an element since deleted is refused, as any name the cube does not have."""
    d, imp = setup
    (imp / "gone.csv").write_text("\n".join([HEADER, row("Xtra", "5"), row("xtra", "5"), row("Sales", "5")]) + "\n")
    box = lambda name: ("create_sandbox", {"name": name})  # noqa: E731
    commit = lambda sb: ("commit_sandbox", {"sandbox": sb})  # noqa: E731
    check_parity(binary, d, [
        box("a"), ("add_elements", {"sandbox": "sb1", "dimension": "Account", "elements": ["Xtra"]}), commit("sb1"), load("gone.csv", dry_run=True),
        box("b"), ("delete_element", {"sandbox": "sb2", "dimension": "Account", "element": "Xtra"}), commit("sb2"),
        load("gone.csv"), load("gone.csv", dry_run=True), load("gone.csv", skip_refused=True), read("Sales")], guard=False)
