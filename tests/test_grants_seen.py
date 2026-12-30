# SPDX-License-Identifier: AGPL-3.0-only
"""Security step 1c in both engines (docs/security-model.md, "What the caller sees"): a caller
whose roles carry element grants cannot see the elements they do not reach. A name it cannot see
is refused as unknown, the same answer as a misspelling, with close matches only from what it can
see; search leaves the rest out; a default it cannot see is no default. Callers whose roles are
not limited in a dimension (a role with no grant there, a server admin) see it all, and a tool
that needs model admin works on the whole model. Every answer is compared between the reference
and the Rust server, over one server shared by several principals."""

from __future__ import annotations

import json

from test_rights import cli, model_folder
from test_rights_parity import RustSessions, reference_sessions
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import py_handle, same

import test_rights_parity

UNKNOWN = "is not an element of dimension"


def test_hidden_names_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "reader", "fc", "both", "apac", "mgr"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "reader", "--role", "readers")
    cli(binary, folder, "grant", "readers", "A", "read")
    cli(binary, folder, "principal", "fc", "--role", "forecasters")
    cli(binary, folder, "grant", "forecasters", "A", "write")
    cli(binary, folder, "principal", "both", "--role", "forecasters", "--role", "readers")
    cli(binary, folder, "principal", "apac", "--role", "apac")
    cli(binary, folder, "grant", "apac", "A", "write")
    cli(binary, folder, "principal", "mgr", "--role", "forecasters", "--role", "managers")
    cli(binary, folder, "grant", "managers", "A", "admin")
    cell = lambda p, m="Jan": {"Product": p, "Month": m, "Measure": "Units"}  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "forecasters", "element": "G0", "right": "read"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "forecasters", "element": "G1", "right": "write"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "forecasters", "element": "P04", "right": "none"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "apac", "element": "G2", "right": "write"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Month", "role": "apac", "element": "Jan", "right": "read"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
    ]
    for who in ("fc", "reader", "both", "apac", "boss", "mgr"):
        calls += [
            (who, "search_elements", {"model": "A", "query": "P0"}),
            (who, "search_elements", {"model": "A", "query": "G", "dimension": "Product"}),
            (who, "search_elements", {"model": "A", "query": "P02"}),
            (who, "search_elements", {"model": "A", "query": "P0x", "limit": 3}),
            (who, "search_elements", {"model": "A", "query": "Feb"}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P01")]}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P02")]}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04")]}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P06", "Feb")]}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [{"Month": "Jan", "Measure": "Units"}]}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "parent": "G2"},
                                 "columns": {"dimension": "Month", "parent": "Year"}, "filter": {"Measure": "Units"}}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "parent": "P05"},
                                 "filter": {"Measure": "Units"}}),
            (who, "check_rights", {"model": "A", "dimension": "Product", "roles": ["forecasters"], "elements": ["P02"]}),
        ]
    calls += [
        ("fc", "create_sandbox", {"model": "A", "name": "f"}),
        ("fc", "write_cells", {"model": "A", "sandbox": "f", "cube": "Sales", "cells": [{"cell": cell("P01"), "value": "5"}]}),
        ("fc", "write_cells", {"model": "A", "sandbox": "f", "cube": "Sales", "cells": [{"cell": cell("P02"), "value": "5"}]}),
        ("fc", "read_cells", {"model": "A", "sandbox": "f", "cube": "Sales", "cells": [cell("P03"), cell("P01")]}),
        ("fc", "batch", {"model": "A", "calls": [{"tool": "search_elements", "arguments": {"query": "P1"}},
                                                 {"tool": "read_cells", "arguments": {"cube": "Sales", "cells": [cell("P10")]}}]}),
        ("fc", "search_elements", {"model": "A", "query": "P1", "_viewer_roles": []}),
        ("mgr", "create_sandbox", {"model": "A", "name": "m"}),
        ("mgr", "add_elements", {"model": "A", "sandbox": "m", "dimension": "Product", "elements": ["P99"], "under": "G2"}),
        ("mgr", "search_elements", {"model": "A", "sandbox": "m", "query": "P99"}),
    ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    try:
        hidden = 0
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            text = expected["result"]["content"][0]["text"]
            hidden += who in ("fc", "apac") and UNKNOWN in text
            if who in ("fc", "apac") and tool == "search_elements" and args.get("query") in ("P0", "P0x"):
                found = {m["element"] for m in json.loads(text)["matches"]}
                seen = {f"P{i:02d}" for i in range(40) if i % 4 in ((0, 1) if who == "fc" else (2,))} - {"P04"}
                assert found and found <= seen, (who, found)
        assert hidden >= 6, hidden  # not a vacuous pass
    finally:
        rust.close()


def _shaped_folder(exe, root):
    """A model with a weighted hierarchy (a subtracted region, a doubled group), a closed month and
    typed measures, as models A and B (the parity sessions open both)."""
    import subprocess
    product = ["Total", "  -North", "    *2 Sub A", "      P1", "      P2", "    P3", "  South", "    P4"]
    for name in ("A", "B"):
        d = root / name
        d.mkdir(parents=True)
        (d / "model.json").write_text(json.dumps({
            "format": 1, "name": name,
            "dimensions": [{"name": "Product", "hierarchies": {"Main": product}, "elements": ["Loose"]},
                           {"name": "Month", "hierarchies": {"Year": ["Year", "  Jan", "  Feb", "  Mar", "  Apr"]}, "closed_through": "Feb"},
                           {"name": "Measure", "elements": {"Units": {"type": "fixed(0)"}, "Price": {"type": "fixed(4)"}}}],
            "cubes": [{"name": "Sales", "dimensions": ["Product", "Month", "Measure"], "type_dimensions": ["Measure"]}]}))
        subprocess.run([str(exe), "compile", str(d)], check=True, capture_output=True)
    return root


def test_hidden_elements_left_out_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """describe_model, read_slice axes, closed-period notes and export, for callers who cannot read
    a middle element (its children show under the nearest readable ancestor, weights multiplied
    through), a top (its readable parts become tops), a later month or the closed month."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "mid", "top", "late", "nofeb", "units"))
    folder = _shaped_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    for who in ("mid", "top", "late", "nofeb", "units"):
        cli(binary, folder, "principal", who, "--role", who)
        cli(binary, folder, "grant", who, "A", "write")
    grant = lambda role, dim, el, right: ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": dim, "role": role,  # noqa: E731
                                                                 "element": el, "right": right})
    cells = [{"cell": {"Product": p, "Month": m, "Measure": "Units"}, "value": str(v)}
             for v, (p, m) in enumerate([(p, m) for p in ("P1", "P2", "P3", "P4", "Loose") for m in ("Jan", "Feb", "Mar", "Apr")], start=1)]
    calls = [
        ("boss", "write_cells", {"model": "A", "cube": "Sales", "cells": cells}),
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        grant("mid", "Product", "Total", "read"), grant("mid", "Product", "Sub A", "none"), grant("mid", "Product", "P1", "read"),
        grant("top", "Product", "Sub A", "write"), grant("top", "Product", "South", "read"),
        grant("late", "Month", "Year", "read"), grant("late", "Month", "Mar", "none"),
        grant("nofeb", "Month", "Year", "read"), grant("nofeb", "Month", "Feb", "none"),
        grant("units", "Measure", "Units", "write"),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
    ]
    year = {"dimension": "Month", "parent": "Year"}
    for who in ("mid", "top", "late", "nofeb", "units", "boss"):
        calls += [
            (who, "describe_model", {"model": "A"}),
            (who, "describe_model", {"model": "A", "dimension": "Product"}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "subset": "#_All"}, "columns": year,
                                 "filter": {"Measure": "Units"}, "include_empty": True}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "subset": "#_Leaves"},
                                 "filter": {"Measure": "Units", "Month": "Year"}}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "parent": "Total", "leaves": True},
                                 "filter": {"Measure": "Units", "Month": "Year"}}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "parent": "North"},
                                 "filter": {"Measure": "Units", "Month": "Year"}}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": year, "filter": {"Measure": "Units", "Product": "P4"}}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Measure", "subset": "#_All"},
                                 "filter": {"Product": "P4", "Month": "Jan"}, "include_empty": True}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [{"Product": "P4", "Month": "Year", "Measure": "Units"}]}),
            (who, "export", {"model": "A", "what": "dimension", "name": "Product"}),
            (who, "export", {"model": "A", "what": "dimension", "name": "Month"}),
            (who, "export", {"model": "A", "what": "cube", "name": "Sales"}),
        ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    answers = {}
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            answers[(who, tool, json.dumps(args, sort_keys=True))] = json.loads(expected["result"]["content"][0]["text"])
    finally:
        rust.close()

    def get(who, tool, **args):
        return answers[(who, tool, json.dumps({"model": "A", **args}, sort_keys=True))]

    def product(who):
        return next(d for d in get(who, "describe_model", dimension="Product")["dimensions"] if d["name"] == "Product")

    # mid: Sub A and P2 hidden; P1 under North, doubled through Sub A; the total still counts P2.
    mid = product("mid")
    assert mid["outline"] == {"Main": ["Total", "  -North", "    *2 P1", "    P3", "  South", "    P4"]}, mid["outline"]
    assert mid["elements"] == 6 and mid["leaves"] == 3, mid
    assert "Loose" not in json.dumps(mid)
    north = get("mid", "read_slice", cube="Sales", rows={"dimension": "Product", "parent": "North"}, filter={"Measure": "Units", "Month": "Year"})
    assert [r["row"] for r in north["rows"]] == ["P3"], north  # Sub A, the child, is hidden
    total = get("boss", "read_cells", cube="Sales", cells=[{"Product": "P4", "Month": "Year", "Measure": "Units"}])
    assert get("units", "read_cells", cube="Sales", cells=[{"Product": "P4", "Month": "Year", "Measure": "Units"}]) == total
    exported = get("mid", "export", what="dimension", name="Product")["content"].splitlines()
    assert "P1,North,2,numeric" in exported and not any(x.startswith(("Sub A", "P2", "Loose")) for x in exported), exported
    cube = get("mid", "export", what="cube", name="Sales")["content"]
    assert "P1,Jan" in cube and "P2," not in cube and "Loose" not in cube, cube
    # top: Total hidden; Sub A and South stand as outlines of their own, no hierarchy named.
    top = product("top")
    assert top["outline"] == {"Sub A": ["Sub A", "  P1", "  P2"], "South": ["South", "  P4"]}, top
    assert top["hierarchies"] == {} and top["roots"] == 2, top
    # late: Mar hidden; the closed note names Apr only. nofeb: the closed month hidden, no note.
    late = get("late", "read_slice", cube="Sales", rows=year, filter={"Measure": "Units", "Product": "P4"})
    assert [r["row"] for r in late["rows"]] == ["Jan", "Feb", "Apr"], late
    assert any("covers later elements (Apr)" in n for n in late.get("notes", [])), late
    nofeb = get("nofeb", "read_slice", cube="Sales", rows=year, filter={"Measure": "Units", "Product": "P4"})
    assert "notes" not in nofeb and "Feb" not in json.dumps(nofeb), nofeb
    described = get("nofeb", "describe_model")
    assert "closed_through" not in described and all("closed_through" not in d for d in described["dimensions"]), "closed month shown"
    assert get("late", "describe_model")["closed_through"] == {"Month": "Feb"}
    # units: Price hidden from the axis and typed_elements.
    units = get("units", "describe_model")
    assert [t["element"] for t in units["cubes"][0]["typed_elements"]] == ["Units"], units["cubes"]
    # boss: everything.
    assert product("boss")["outline"]["Main"][2] == "    *2 Sub A"


def test_rights_per_role_then_across_roles(binary, tmp_path, monkeypatch):  # noqa: F811
    """docs/security-model.md, "Working out a right": per role first, then the highest across
    roles. A principal in a role that may write G0 in Jan and a role that may read G1 in Feb sees
    G0, G1, Jan and Feb, but a G0 product in Feb (or a G1 product in Jan) is readable by neither
    role, so it reads as no access, distinct from empty, and export leaves it out."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "mix", "one", "reader", "fc", "mgr"))
    folder = model_folder(binary, tmp_path / "models")
    imports = tmp_path / "import"
    imports.mkdir()
    (imports / "rows.csv").write_text("Product,Month,Measure,value\nP20,Jan,Units,1\nP01,Feb,Units,2\nP00,Feb,Units,3\nP02,Jan,Units,4\nP24,Jan,Units,5\n")
    (imports / "ok.csv").write_text("Product,Month,Measure,value\nP20,Jan,Units,6\n")
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imports))
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "mix", "--role", "jan", "--role", "feb")
    cli(binary, folder, "principal", "one", "--role", "jan")
    for role in ("jan", "feb"):
        cli(binary, folder, "grant", role, "A", "write")
    grant = lambda role, dim, el, right: ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": dim, "role": role,  # noqa: E731
                                                                 "element": el, "right": right})
    cell = lambda p, m: {"Product": p, "Month": m, "Measure": "Units"}  # noqa: E731
    calls = [
        ("boss", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": cell(p, m), "value": "3"}
                                                                          for p in ("P00", "P01", "P04", "P05") for m in ("Jan", "Feb")]}),
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        grant("jan", "Product", "G0", "write"), grant("jan", "Month", "Jan", "write"),
        grant("feb", "Product", "G1", "read"), grant("feb", "Month", "Feb", "read"), grant("jan", "Product", "P08", "read"),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
    ]
    for who in ("mix", "one", "boss"):
        calls += [
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P00", "Jan"), cell("P00", "Feb"), cell("P01", "Feb"),
                                                                         cell("P01", "Jan"), cell("P08", "Feb")]}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P00", "Feb")], "formatted": True}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "subset": "#_Leaves"},
                                 "columns": {"dimension": "Month", "subset": "#_All"}, "filter": {"Measure": "Units"}, "formatted": True}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "parent": "G0"},
                                 "filter": {"Measure": "Units", "Month": "Jan"}, "compare_with": {"Month": "Feb"}, "top": 3}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Month", "subset": "#_All"},
                                 "filter": {"Measure": "Units", "Product": "P04"}}),
            (who, "export", {"model": "A", "what": "cube", "name": "Sales"}),
        ]
    w = lambda cells, **kw: ("mix", "write_cells", {"model": "A", "sandbox": "w", "cube": "Sales", "cells": cells, **kw})  # noqa: E731
    calls += [
        ("mix", "create_sandbox", {"model": "A", "name": "w"}),
        w([{"cell": cell("P00", "Jan"), "value": "7"}]),  # 0: allowed
        w([{"cell": cell("P01", "Feb"), "value": "7"}]),  # 1: read only
        w([{"cell": cell("P00", "Feb"), "value": "7"}]),  # 2: no access
        w([{"cell": cell("G0", "Jan"), "value": "100"}], spread="equal"),  # 3: P08 under G0 is read only
        w([{"cell": cell("P12", "Jan"), "value": "5"}, {"cell": cell("P01", "Feb"), "value": "5"}]),  # 4: one of two refused
        ("mix", "copy_slice", {"model": "A", "sandbox": "w", "cube": "Sales", "source": {"Month": "Jan"}, "target": {"Month": "Feb"},
                               "filter": {"Measure": "Units"}}),
        ("mix", "diff_sandbox", {"model": "A", "sandbox": "w"}),
        ("mix", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": cell("P01", "Feb"), "value": "9"}]}),  # direct
        ("boss", "create_sandbox", {"model": "A", "name": "b"}),
        ("boss", "write_cells", {"model": "A", "sandbox": "b", "cube": "Sales", "cells": [{"cell": cell("G0", "Jan"), "value": "100"}],
                                 "spread": "equal"}),
        # step 2b: load_data rows and clear; the recheck at commit
        ("mix", "load_data", {"model": "A", "cube": "Sales", "file": "rows.csv", "dry_run": True}),
        ("mix", "load_data", {"model": "A", "cube": "Sales", "file": "rows.csv"}),
        ("mix", "load_data", {"model": "A", "cube": "Sales", "file": "ok.csv", "clear": {"Month": "Jan"}}),
        ("mix", "load_data", {"model": "A", "cube": "Sales", "file": "rows.csv", "skip_refused": True}),
        ("mix", "create_sandbox", {"model": "A", "name": "late"}),
        ("mix", "write_cells", {"model": "A", "sandbox": "late", "cube": "Sales", "cells": [{"cell": cell("P16", "Jan"), "value": "4"}]}),
        ("boss", "create_sandbox", {"model": "A", "name": "g2"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g2", "dimension": "Product", "role": "jan", "element": "G0", "right": "read"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g2"}),
        ("mix", "commit_sandbox", {"model": "A", "sandbox": "late"}),
        ("mix", "commit_sandbox", {"model": "A", "sandbox": "w"}),
    ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    answers = {}
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            answers.setdefault((who, tool), []).append(json.loads(expected["result"]["content"][0]["text"]))
    finally:
        rust.close()
    none = {"access": "none"}
    mix = answers[("mix", "read_cells")][0]["cells"]
    assert [c["value"] for c in mix] == ["3.00", none, "3.00", none, none], mix  # P08 is G0's, Feb is feb's: neither role's
    assert "text" not in answers[("mix", "read_cells")][1]["cells"][0]
    assert [c.get("access") for c in mix] == [None, None, "read", None, None], mix  # P01 in Feb: read, not write
    grid = {r["row"]: r.get("read_only") for r in answers[("mix", "read_slice")][0]["rows"]}
    assert grid["P01"] == ["Feb"] and grid["P08"] == ["Jan"] and grid.get("P00") is None, grid
    compare = answers[("mix", "read_slice")][1]["rows"]
    assert compare and all(r["compare"] == none and "variance" not in r for r in compare), compare
    months = {r["row"]: r["value"] for r in answers[("mix", "read_slice")][2]["rows"]}
    assert months == {"Jan": "3.00", "Feb": none}, months  # Year: no role may read it, so it is not on the axis
    exported = answers[("mix", "export")][0]["content"]
    assert "P00,Jan" in exported and "P01,Feb" in exported and "P00,Feb" not in exported and "P01,Jan" not in exported, exported
    assert UNKNOWN in answers[("one", "read_cells")][0]["problem"]  # one role: Feb is not a name it can see
    assert none not in [c["value"] for c in answers[("boss", "read_cells")][0]["cells"]]
    writes = answers[("mix", "write_cells")]
    assert writes[0]["written"] == 1, writes[0]
    assert "You may not write cell" in writes[1]["problem"] and "You may not write cell" in writes[2]["problem"], writes[1:3]
    assert "would change 1 cells you may not write" in writes[3]["problem"], writes[3]
    assert "P01" in writes[4]["problem"] and "written" not in writes[4], writes[4]  # nothing of a refused call is written
    assert "You may not read" in answers[("mix", "copy_slice")][0]["problem"]
    diff = json.dumps(answers[("mix", "diff_sandbox")][0])
    assert "P12" not in diff and "P01" not in diff, diff
    assert "You may not write cell" in writes[5]["problem"]
    loads = answers[("mix", "load_data")]
    reasons = loads[0]["refused_by_reason"]
    assert reasons["a cell you may not write"]["rows"] == 2 and reasons["unknown element in Product"]["rows"] == 1, reasons  # P02: G2, hidden
    assert loads[0]["loaded"] == 2, loads[0]
    assert "refused" in loads[1]["problem"], loads[1]
    assert "clear would empty" in loads[2]["problem"], loads[2]  # Jan holds P01's input, which mix may not write
    assert loads[3]["loaded"] == 2 and "committed_version" in loads[3], loads[3]
    commits = answers[("mix", "commit_sandbox")]
    assert "1 cells you may no longer write" in commits[0]["problem"], commits[0]
    assert "you may no longer write" in commits[1]["problem"], commits[1]  # P00 and P12 Jan, now read only
    assert "problem" not in answers[("boss", "write_cells")][0] and answers[("boss", "write_cells")][0]["written"] > 1  # unlimited


def test_explain_and_drill_count_what_is_hidden(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security step 3 (docs/security-model.md, "What the caller sees"): explain_cell and
    drill_through count the cells the caller may not read, never name or value them; a rule that
    reads such a cell, or names an element it cannot see, shows without its text or formula; a
    trace through such cells is not shown; a cell it may not read cannot be explained."""
    import subprocess
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "g0", "x1", "x2", "x3", "x4"))
    product = ["Total", "  G0", "    P1", "    P2", "  G1", "    P3", "    P4"]
    for name in ("A", "B"):
        d = tmp_path / "models" / name
        d.mkdir(parents=True)
        (d / "model.json").write_text(json.dumps({
            "format": 1, "name": name,
            "dimensions": [{"name": "Product", "hierarchies": {"Main": product}},
                           {"name": "Measure", "elements": {"Units": {}, "Price": {}, "Revenue": {}, "Share": {"type": "float"}, "Gap": {}}}],
            "cubes": [{"name": "Sales", "dimensions": ["Product", "Measure"], "type_dimensions": ["Measure"],
                       "rules": ["rule revenue for leaves: [Revenue] = [Units] * [Price]",
                                 "rule share for leaves: [Share] = [Units] / [Units, Product:Total]",
                                 "rule gap for leaves: [Gap] = [Revenue, Product:P2] - [Revenue]"]}]}))
        subprocess.run([str(binary), "compile", str(d)], check=True, capture_output=True)
    folder = tmp_path / "models"
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "g0", "--role", "g0")
    cli(binary, folder, "grant", "g0", "A", "write")
    c = lambda p, m: {"Product": p, "Measure": m}  # noqa: E731
    calls = [
        ("boss", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": c(p, m), "value": v}
                                                                          for p, v in (("P1", "3"), ("P2", "5"), ("P3", "7"), ("P4", "9"))
                                                                          for m in ("Units", "Price")]}),
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "g0", "element": "G0", "right": "write"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "g0", "element": "P2", "right": "none"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
    ]
    for who in ("g0", "boss"):
        calls += [
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": c("P1", "Revenue")}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": c("P1", "Share"), "trace": True}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": c("P1", "Gap"), "trace": True}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": c("G0", "Units")}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": c("G0", "Revenue"), "trace": True}),
            (who, "drill_through", {"model": "A", "cube": "Sales", "cell": c("G0", "Units")}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": c("P2", "Units")}),
        ]
    calls += [  # diff_sandbox and validate_sandbox: base changes in hidden cells are counted, not named
        ("g0", "create_sandbox", {"model": "A", "name": "s"}),
        ("g0", "write_cells", {"model": "A", "sandbox": "s", "cube": "Sales", "cells": [{"cell": c("P1", "Units"), "value": "4"}]}),
        ("boss", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": c("P2", "Units"), "value": "6"},
                                                                          {"cell": c("P1", "Price"), "value": "4"}]}),
        ("boss", "create_sandbox", {"model": "A", "name": "e"}),
        ("boss", "add_elements", {"model": "A", "sandbox": "e", "dimension": "Product", "elements": ["P6"], "under": "G1"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "e"}),
        ("g0", "diff_sandbox", {"model": "A", "sandbox": "s", "cube": "Sales", "cells": [c("P1", "Units"), c("P1", "Price")]}),
        ("g0", "validate_sandbox", {"model": "A", "sandbox": "s"}),
        ("boss", "diff_sandbox", {"model": "A", "sandbox": "s"}),
        ("g0", "describe_model", {"model": "A", "cube": "Sales"}),
        ("g0", "describe_model", {"model": "A", "document": True}),
    ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    got = {}
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, answer = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, answer)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            got.setdefault(who, []).append(json.loads(expected["result"]["content"][0]["text"]))

        def rust_call(who, tool, args):  # activity: only the Rust server keeps the record
            r = rust.handle(who, {"jsonrpc": "2.0", "id": 900, "method": "tools/call", "params": {"name": tool, "arguments": args}})
            return json.loads(r["result"]["content"][0]["text"])
        mine = rust_call("g0", "activity", {"model": "A"})
        theirs = rust_call("boss", "activity", {"model": "A"})
        searched = rust_call("g0", "activity", {"model": "A", "text": "P6"})
        two = next(r["version"] for r in theirs["commits"] if any(x["cells"] == 2 for x in r["cells"]) and r["version"] >= 3)
        cells_g0 = rust_call("g0", "activity", {"model": "A", "version": two, "cube": "Sales"})
        cells_boss = rust_call("boss", "activity", {"model": "A", "version": two, "cube": "Sales"})
    finally:
        rust.close()
    assert "P6" not in json.dumps(mine) and any(r.get("structure_you_cannot_read") == 1 for r in mine["commits"]), mine
    assert "P6" in json.dumps(theirs), theirs
    assert not searched["commits"], searched
    assert [x["cell"]["Measure"] for x in cells_g0["cells"]] == ["Price"] and cells_g0["cells_you_cannot_read"] == 1, cells_g0
    assert cells_g0["total"] == 2 and len(cells_boss["cells"]) == 2 and "cells_you_cannot_read" not in cells_boss, cells_boss
    described, doc = got["g0"][-2:]
    sales = described["cubes"][0]
    assert [r.split(":")[0] for r in sales["rules"]] == ["rule revenue for leaves"] and sales["rules_you_cannot_read"] == 2, sales
    assert "model admins" in doc["problem"], doc
    diff, valid = got["g0"][-4:-2]
    assert diff["changed_inputs"] == 1 and diff["base_changes_you_cannot_read"] == 1, diff
    assert [x["cell"] for x in diff["base_changes_since_branch"]] == [c("P1", "Price")], diff
    assert diff["base_structure_you_cannot_read"] == 1 and not diff.get("base_structure_since_branch"), diff
    assert "P2" not in json.dumps(diff) and "P6" not in json.dumps(diff), diff
    assert valid["valid"] is False and "P2" not in json.dumps(valid), valid
    boss_diff = got["boss"][-1]
    assert len(boss_diff["base_changes_since_branch"]) == 2 and "base_changes_you_cannot_read" not in boss_diff, boss_diff
    assert boss_diff["base_structure_since_branch"][0]["elements"] == ["P6"], boss_diff
    revenue, share, gap, units, rev_total, drill, p2 = got["g0"][-13:-6]
    assert revenue["rule_text"] and "rule_note" not in revenue, revenue  # reads only P1's own cells
    assert "rule_text" not in share and "formula" not in share and share["inputs_you_cannot_read"] == 1, share
    assert share["trace"] == [] and "trace_note" not in share, share  # its trace names only the cell itself
    assert "rule_text" not in gap and "trace" not in gap and gap["trace_note"] and "P2" not in json.dumps(gap), gap
    assert "Total" not in json.dumps(share) and "P2" not in json.dumps(share), share
    assert units["contributing_leaf_cells"] == 2 and units["contributors_you_cannot_read"] == 1, units
    assert [t["cell"].get("Product", units.get("fixed", {}).get("Product")) for t in units["top_contributors"]] == ["P1"], units
    assert units["value"] == "8.00", units  # the total keeps its full value
    assert drill["input_cells"] == 2 and drill["input_cells_you_cannot_read"] == 1 and "P2" not in json.dumps(drill), drill
    assert UNKNOWN in p2["problem"], p2  # P2 is hidden from g0
    boss = got["boss"][5:12]
    assert boss[2]["rule_text"] and boss[2]["trace"] and "contributors_you_cannot_read" not in boss[3], boss


def test_roles_without_rights_on_the_model_or_cube_open_nothing(binary, tmp_path, monkeypatch):  # noqa: F811
    """A caller's roles that give nothing on a model (rights on another model only), or nothing on
    a cube, are left out of its element and cell rights there: such a role has no grants in the
    model, so counted it would be "limited nowhere" and open every element. Both servers alike."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "two", "cubeless"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "two", "--role", "plan", "--role", "elsewhere")
    cli(binary, folder, "grant", "plan", "A", "write")
    cli(binary, folder, "grant", "elsewhere", "B", "write")  # nothing on model A
    cli(binary, folder, "principal", "cubeless", "--role", "plan", "--role", "nosales")
    cli(binary, folder, "grant", "nosales", "A", "read")
    cli(binary, folder, "grant", "nosales", "A/Sales", "none")  # model A, but not its Sales cube
    cell = lambda p: {"Product": p, "Month": "Jan", "Measure": "Units"}  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "plan", "element": "G0", "right": "write"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
    ]
    for who in ("two", "cubeless"):
        calls += [
            (who, "search_elements", {"model": "A", "query": "G", "dimension": "Product"}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04"), cell("P15")]}),
        ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    answers = []
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            answers.append(json.loads(expected["result"]["content"][0]["text"]))
    finally:
        rust.close()
    two_search, two_read, cl_search, cl_read = answers[3:]
    names = lambda a: sorted(m.get("element", m.get("name")) for m in a.get("matches", []))  # noqa: E731
    assert names(two_search) == ["G0"], two_search  # 'elsewhere' has no right in A: it opens nothing there
    assert "'P15' is not an element" in two_read["problem"], two_read  # P15 is hidden from two, as a misspelling
    assert names(cl_search) == ["G0", "G1", "G2", "G3"], cl_search  # 'nosales' reads model A's elements
    assert [c["value"] for c in cl_read["cells"]] == [None, {"access": "none"}], cl_read  # but gives no cell in Sales
