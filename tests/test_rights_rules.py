# SPDX-License-Identifier: AGPL-3.0-only
"""Rights rules, security step 4a (docs/data-driven-rights.md): rights rules in the model document,
compiled by both engines as rules of their cubes (results the right names), the dimensions each
varies over, the 1M limit, save_rights in a sandbox, commits, undos and document diffs. Both
servers alike. Nothing is limited by rights rules yet (step 4b)."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity

STATUS = 'if(Status![Closed] = 1, "read", "write")'


def _model_dir(path, rights=None):
    path.mkdir(parents=True)
    doc = {"format": 1, "name": "m",
           "dimensions": [{"name": "Month", "hierarchies": {"Main": ["Year", "  Jan", "  Feb", "  Mar"]}},
                          {"name": "Version", "elements": {"Actual": {}, "Budget": {}}},
                          {"name": "Flag", "elements": {"Closed": {}}},
                          {"name": "Product", "hierarchies": {"Main": ["All", "  P1", "  P2"]}}],
           "cubes": [{"name": "Status", "dimensions": ["Month", "Version", "Flag"]},
                     {"name": "Fin", "dimensions": ["Product", "Month", "Version"]}]}
    if rights is not None:
        doc["rights"] = rights
    (path / "model.json").write_text(json.dumps(doc))
    return path


def rights(sb, **kw):
    return ("save_rights", {"sandbox": sb, **kw})


def test_rights_rules_alike(binary, tmp_path):  # noqa: F811
    d = _model_dir(tmp_path / "m")
    calls = [
        ("create_sandbox", {}),
        rights("sb1", role="Planners", cube="fin", rule=STATUS),
        rights("sb1", role="  planners ", cube="Fin", slice={"version": "actual"}, rule='"read"'),
        rights("sb1", role="Planners", cube="Fin", slice={"Version": "Actual"}, rule='"none"'),  # replaces the read
        rights("sb1", role="Close", cube="Fin", rule='if(Month = "Jan", "read", if(Product = "P1", "none", "write"))', deciders=["Close managers"]),
        ("describe_model", {"sandbox": "sb1"}),
        rights("sb1", role="R", cube="Fin", rule='"reed"'),  # refused: not a right
        rights("sb1", role="R", cube="Fin", rule='1'),  # refused: not a right by name
        rights("sb1", role="R", cube="Fin", rule='if(Status![Mnth] = 1, "read", "write")'),  # refused: no such element
        rights("sb1", role="R", cube="Fin", rule='if([Actual] > 1, "read")'),  # refused: if takes 3
        rights("sb1", role="R", cube="Nope", rule='"read"'),  # refused: no such cube
        rights("sb1", role="R", cube="#_Product", rule='"read"'),  # refused: not a model cube
        rights("sb1", role="R", cube="Fin", slice={"Vrsion": "Actual"}, rule='"read"'),  # refused: no such dimension
        rights("sb1", role="R", cube="Fin", slice={"Version": "Nope"}, rule='"read"'),  # refused: no such element
        rights("sb1", role="R", cube="Fin", slice="Actual", rule='"read"'),  # refused: not an object
        rights("sb1", role="", cube="Fin", rule='"read"'),  # refused: no role
        rights("sb1", role="R", cube="Fin"),  # refused: no rule
        rights("sb1", role="R", cube="Fin", rule='"read"', delete=True),  # refused: both
        rights("sb1", role="R", cube="Fin", delete=True),  # refused: no such rule
        rights("sb1", role="Planners", cube="Fin", slice={"Version": "Budget"}, delete=True),  # refused: no such rule (listed)
        rights("sb1", role="R", cube="Fin", rule='"read"', deciders="Close"),  # refused: not a list
        ("save_rights", {"role": "R", "cube": "Fin", "rule": '"read"'}),  # refused: no sandbox
        ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("describe_model", {}),
        ("describe_model", {"document": True}),
        ("create_sandbox", {}),
        rights("sb2", role="Planners", cube="Fin", slice={"Version": "Actual"}, delete=True),
        rights("sb2", role="Close", cube="Fin", rule='"read"'),
        ("undo_structure", {"sandbox": "sb2"}),
        ("describe_model", {"sandbox": "sb2", "document": True}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("describe_model", {}),
        ("create_sandbox", {"revert_version": 2}),
        ("commit_sandbox", {"sandbox": "sb3"}),
        ("describe_model", {}),
        ("create_sandbox", {}),
        ("apply_model_document", {"sandbox": "sb4", "document": {**json.loads((d / "model.json").read_text()),
                                                                  "rights": [{"role": "Planners", "cube": "Fin", "rule": '"read"'}]}}),
        ("diff_sandbox", {"sandbox": "sb4"}),
        ("describe_model", {"sandbox": "sb4"}),
        ("discard_sandbox", {"sandbox": "sb4"}),
        # renames reach rights rules: their cube, their slice and the names in their text
        ("create_sandbox", {}),
        rights("sb5", role="Planners", cube="Fin", slice={"Version": "Actual"}, rule='if(Status![Closed] = 1, "read", "write")'),
        ("rename", {"sandbox": "sb5", "kind": "element", "dimension": "Flag", "from": "Closed", "to": "Locked"}),
        ("rename", {"sandbox": "sb5", "kind": "element", "dimension": "Version", "from": "Actual", "to": "Act"}),
        ("rename", {"sandbox": "sb5", "kind": "dimension", "from": "Version", "to": "Scenario"}),
        ("rename", {"sandbox": "sb5", "kind": "cube", "from": "Status", "to": "Lock"}),
        ("rename", {"sandbox": "sb5", "kind": "cube", "from": "Fin", "to": "Finance"}),
        ("describe_model", {"sandbox": "sb5"}),
        ("commit_sandbox", {"sandbox": "sb5"}),
        ("describe_model", {}),
    ]
    check_parity(binary, d, calls, guard=False)


def test_rights_rules_limit_alike(binary, tmp_path):  # noqa: F811
    """A rights rule that varies over more than 1,000,000 combinations is refused when saved."""
    d = tmp_path / "m"
    d.mkdir()
    big = {f"E{i}": {} for i in range(1100)}
    doc = {"format": 1, "name": "m",
           "dimensions": [{"name": "A", "elements": big}, {"name": "B", "elements": big}, {"name": "C", "elements": {"x": {}}}],
           "cubes": [{"name": "Q", "dimensions": ["A", "B", "C"]}]}
    (d / "model.json").write_text(json.dumps(doc))
    calls = [
        ("create_sandbox", {}),
        rights("sb1", role="R", cube="Q", rule='if(A = "E1", "read", "write")'),  # 1,100: fine
        rights("sb1", role="R2", cube="Q", rule='if(A = "E1" and B = "E2", "read", "write")'),  # 1,210,000: refused
        rights("sb1", role="R3", cube="Q", rule='if([x] > 0, "read", "write")'),  # follows A and B: refused
        ("describe_model", {"sandbox": "sb1"}),
    ]
    check_parity(binary, d, calls, guard=False)


def test_rights_rules_in_force_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security step 4b: a rights rule lowers its role's right on the cells of its cube, worked
    out from the committed base: a month whose status cell is 1 is read only, a slice given "none"
    is no access. Writes are refused when written and again at commit, against the base as it is
    then; a sandbox's own status value changes nothing. Roles without rights rules are not limited."""
    import test_rights_parity
    from test_rights import cli, model_folder
    from test_rights_parity import RustSessions, reference_sessions
    from test_rust_server import py_handle, same
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "pl", "free", "cm", "mgr", "reader", "fc"))
    folder = model_folder(binary, tmp_path / "models")
    imports = tmp_path / "import"
    imports.mkdir()
    (imports / "rows.csv").write_text("Product,Month,Measure,value\nP04,Feb,Units,1\nP04,Jan,Units,1\n")
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imports))
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "pl", "--role", "plan")
    cli(binary, folder, "principal", "free", "--role", "other")
    cli(binary, folder, "principal", "cm", "--role", "close")
    cli(binary, folder, "principal", "mgr", "--role", "managers")
    for role in ("plan", "other", "close"):
        cli(binary, folder, "grant", role, "A", "write")
    cli(binary, folder, "grant", "managers", "A", "admin")
    cell = lambda p, m, x="Units": {"Product": p, "Month": m, "Measure": x}  # noqa: E731
    status = lambda m: {"cell": cell("P00", m, "Price"), "value": "1"}  # noqa: E731
    lock = 'if([Product:P00, Measure:Price] = 1, "read", "write")'
    w = lambda sb, cells, **kw: ("pl", "write_cells", {"model": "A", "sandbox": sb, "cube": "Sales", "cells": cells, **kw})  # noqa: E731
    calls = [
        ("boss", "write_cells", {"model": "A", "cube": "Sales", "cells": [status("Feb")] + [{"cell": cell(p, m), "value": "3"}
                                                                                           for p in ("P04", "P01") for m in ("Jan", "Feb", "Mar")]}),
        ("boss", "create_sandbox", {"model": "A", "name": "r"}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "plan", "cube": "Sales", "rule": lock, "deciders": ["close"]}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "plan", "cube": "Sales", "slice": {"Product": "G1"}, "rule": '"none"'}),
        # a rights rule reading a total of rule cells: the inputs under it are decided too (step 4c)
        ("boss", "save_rule", {"model": "A", "sandbox": "r", "cube": "Plan", "rule": "rule pr for leaves: [Price] = [Units] * 2"}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "plan", "cube": "Plan", "rule": 'if([Product:G0, Measure:Price] > 1000, "read", "write")'}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "r"}),
    ]
    for who in ("pl", "free", "boss"):
        calls += [
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04", "Jan"), cell("P04", "Feb"), cell("P01", "Jan"), cell("G1", "Jan")]}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "parent": "G0"},
                                 "columns": {"dimension": "Month", "subset": "#_All"}, "filter": {"Measure": "Units"}}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": cell("G1", "Jan")}),
            (who, "export", {"model": "A", "what": "cube", "name": "Sales"}),
        ]
    calls += [
        ("pl", "create_sandbox", {"model": "A", "name": "w"}),
        w("w", [{"cell": cell("P04", "Jan"), "value": "7"}]),  # 0: allowed
        w("w", [{"cell": cell("P04", "Feb"), "value": "7"}]),  # 1: Feb is closed: read only
        w("w", [{"cell": cell("P01", "Jan"), "value": "7"}]),  # 2: G1: no access
        w("w", [{"cell": cell("G0", "Mar"), "value": "40"}], spread="equal"),  # 3: a spread onto G0 in Mar: allowed
        w("w", [status("Jan")]),  # 4: a deciding cell: plan reads it, never writes it
        w("w", [{"cell": cell("P04", "Jan"), "value": "8"}]),  # 5: allowed
        ("free", "write_cells", {"model": "A", "cube": "Sales", "cells": [status("Jan")]}),  # not a decider either
        ("cm", "create_sandbox", {"model": "A", "name": "c"}),
        ("cm", "write_cells", {"model": "A", "sandbox": "c", "cube": "Sales", "cells": [status("Jan")]}),  # a decider
        ("cm", "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04", "Jan")]}),  # the base decides: Jan still open
        ("pl", "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04", "Jan"), cell("P00", "Jan", "Price")], "sandbox": "w"}),
        ("free", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": cell("P01", "Feb"), "value": "5"}]}),  # no rights rules
        ("boss", "write_cells", {"model": "A", "cube": "Sales", "cells": [status("Mar")]}),  # Mar closes after w wrote to it
        ("pl", "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04", "Mar")]}),
        ("pl", "commit_sandbox", {"model": "A", "sandbox": "w"}),  # refused: Mar is read only now
        ("pl", "load_data", {"model": "A", "cube": "Sales", "file": "rows.csv", "dry_run": True}),
        ("pl", "write_cells", {"model": "A", "cube": "Plan", "cells": [{"cell": {"Product": "P04", "Measure": "Units"}, "value": "5"}]}),  # G0 Units: decided
        ("pl", "write_cells", {"model": "A", "cube": "Plan", "cells": [{"cell": {"Product": "P01", "Measure": "Units"}, "value": "5"}]}),  # G1 Units: not
        ("mgr", "write_cells", {"model": "A", "cube": "Sales", "cells": [status("Jan")]}),  # a model admin writes deciding cells
        ("pl", "read_cells", {"model": "A", "cube": "Sales", "cells": [cell("P04", "Jan")]}),  # Jan is closed now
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
    pl = answers[("pl", "read_cells")][0]["cells"]
    assert [c["value"] for c in pl] == ["3.00", "3.00", none, none], pl
    assert [c.get("access") for c in pl] == [None, "read", None, None], pl
    for who in ("free", "boss"):
        cells = answers[(who, "read_cells")][0]["cells"]
        assert none not in [c["value"] for c in cells] and not any(c.get("access") for c in cells), (who, cells)
    grid = {r["row"]: r.get("read_only") for r in answers[("pl", "read_slice")][0]["rows"]}
    assert grid["P04"] == ["Year", "Feb"], grid  # Year: the lowest right of its months (step 4d)
    assert "You may not read" in answers[("pl", "explain_cell")][0]["problem"]
    exported = answers[("pl", "export")][0]["content"]
    assert "P04,Jan" in exported and "P01," not in exported, exported
    writes = answers[("pl", "write_cells")]
    assert writes[0]["written"] == 1, writes[0]
    assert "You may not write cell" in writes[1]["problem"] and "You may not write cell" in writes[2]["problem"], writes[1:3]
    assert writes[1]["problem"] == ("You may not write cell Product=P04, Month=Feb, Measure=Units: the rights rule of role 'plan' on cube 'Sales' "
                                    'gives "read" there: if([Product:P00, Measure:Price] = 1, "read", "write").'), writes[1]  # step 4c
    assert "role 'plan' on cube 'Sales' (Product: G1)" in writes[2]["problem"] and '"none"' in writes[2]["problem"], writes[2]
    assert "only model admins and the rule's deciders write the cells" in writes[4]["problem"], writes[4]
    assert "problem" not in writes[3], writes[3]
    assert "You may not write cell" in writes[4]["problem"] and writes[5]["written"] == 1, writes[4:6]
    free = answers[("free", "write_cells")]
    assert "You may not write cell" in free[0]["problem"] and free[1].get("committed_version"), free
    assert answers[("cm", "write_cells")][0]["written"] == 1, answers[("cm", "write_cells")]
    assert "access" not in answers[("cm", "read_cells")][0]["cells"][0]
    in_w = answers[("pl", "read_cells")][1]["cells"]
    assert [c.get("access") for c in in_w] == [None, "read"], in_w  # the deciding cell reads as read only
    assert answers[("pl", "read_cells")][2]["cells"][0].get("access") == "read"
    assert answers[("mgr", "write_cells")][0].get("committed_version"), answers[("mgr", "write_cells")]
    plan = answers[("pl", "write_cells")][-2:]
    assert "the rights rule of role 'plan' on cube 'Plan' reads" in plan[0]["problem"] and plan[1].get("committed_version"), plan
    assert answers[("pl", "read_cells")][3]["cells"][0].get("access") == "read"
    assert "you may no longer write" in answers[("pl", "commit_sandbox")][0]["problem"], answers[("pl", "commit_sandbox")][0]
    load = answers[("pl", "load_data")][0]
    assert load["refused_by_reason"]["a cell you may not write"]["rows"] == 1 and load["loaded"] == 1, load


def test_rights_rules_follow_what_they_read_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security step 4d: a rights table is kept until cells of a cube it may depend on change in
    the base, then worked out again: a direct write to the cube a rule reads, a write to the cells
    a rule of that cube reads, and a link filled from another model each change the rights at
    once; a write to a cube no rights rule depends on changes nothing. Both servers alike."""
    import test_rights_parity
    from test_rights import cli, model_folder
    from test_rights_parity import RustSessions, reference_sessions
    from test_rust_server import py_handle, same
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "pl", "r2", "r3"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    for who, role in (("pl", "plan"), ("r2", "two"), ("r3", "three")):
        cli(binary, folder, "principal", who, "--role", role)
        cli(binary, folder, "grant", role, "A", "write")
    sales = lambda p, m="Jan": {"Product": p, "Month": m, "Measure": "Units"}  # noqa: E731
    plan = lambda p, x="Price": {"Product": p, "Measure": x}  # noqa: E731
    look = lambda who, cube, cells: (who, "read_cells", {"model": "A", "cube": cube, "cells": cells})  # noqa: E731
    put = lambda model, cube, cell, v: ("boss", "write_cells", {"model": model, "cube": cube, "cells": [{"cell": cell, "value": v}]})  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "r"}),
        ("boss", "save_link", {"model": "A", "sandbox": "r", "link": {"name": "BL", "model": "B", "cube": "Plan",
                                                                      "map": {"Product": "Product", "Measure": "Measure"}}}),
        ("boss", "save_rule", {"model": "A", "sandbox": "r", "cube": "Plan",
                               "rule": "rule pp for leaves: [Product:P01, Measure:Price] = Sales![Product:P02, Month:Jan, Measure:Units]"}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "plan", "cube": "Sales",
                                 "rule": 'if(Plan![Product:P00, Measure:Price] = 1, "read", "write")'}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "two", "cube": "Plan",
                                 "rule": 'if(Plan![Product:P01, Measure:Price] = 1, "read", "write")'}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "three", "cube": "Sales",
                                 "rule": 'if(BL![Product:P00, Measure:Price] = 1, "read", "write")'}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "r"}),
        look("pl", "Sales", [sales("P04")]), look("r2", "Plan", [plan("P04", "Units")]), look("r3", "Sales", [sales("P04")]),  # 0: all writable
        put("A", "Sales", sales("P05", "Mar"), "4"),  # two depends on Sales through rule pp: worked out again, the same
        look("pl", "Sales", [sales("P04")]), look("r2", "Plan", [plan("P04", "Units")]), look("r3", "Sales", [sales("P04")]),  # 1: unchanged
        put("A", "Plan", plan("P00"), "1"),  # the cell plan's rule reads
        look("pl", "Sales", [sales("P04")]), look("r2", "Plan", [plan("P04", "Units")]), look("r3", "Sales", [sales("P04")]),  # 2: plan read only
        put("A", "Sales", sales("P02"), "1"),  # the cell rule pp reads, which two's rule reads
        look("pl", "Sales", [sales("P04")]), look("r2", "Plan", [plan("P04", "Units")]), look("r3", "Sales", [sales("P04")]),  # 3: two read only
        put("B", "Plan", plan("P00"), "1"),  # model B's cell, filled into A's link cube BL
        look("pl", "Sales", [sales("P04")]), look("r2", "Plan", [plan("P04", "Units")]), look("r3", "Sales", [sales("P04")]),  # 4: three read only
        put("A", "Plan", plan("P00"), "0"),
        put("B", "Plan", plan("P00"), "0"),
        look("pl", "Sales", [sales("P04")]), look("r2", "Plan", [plan("P04", "Units")]), look("r3", "Sales", [sales("P04")]),  # 5: open again
    ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    reads = []
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            body = json.loads(expected["result"]["content"][0]["text"])
            assert not expected["result"]["isError"], (i, who, tool, body)
            if tool == "read_cells":
                reads.append(body["cells"][0].get("access"))
    finally:
        rust.close()
    steps = [reads[i:i + 3] for i in range(0, len(reads), 3)]
    assert steps == [[None, None, None], [None, None, None], ["read", None, None], ["read", "read", None],
                     ["read", "read", "read"], [None, "read", None]], steps


def test_rights_on_totals_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security step 4d: a rights rule is worked out at leaves only; a total takes the lowest
    right of the leaves under it. Year is read only while any month is (two closed months keep it
    so), a group and All while any product under them is. Both servers alike."""
    import test_rights_parity
    from test_rights import cli, model_folder
    from test_rights_parity import RustSessions, reference_sessions
    from test_rust_server import py_handle, same
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "pl", "pp"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    for who, role in (("pl", "plan"), ("pp", "prod")):
        cli(binary, folder, "principal", who, "--role", role)
        cli(binary, folder, "grant", role, "A", "write")
    cell = lambda p, m: {"Product": p, "Month": m, "Measure": "Units"}  # noqa: E731
    closed = lambda m, v: ("boss", "write_cells", {"model": "A", "cube": "Sales",  # noqa: E731
                                                   "cells": [{"cell": {"Product": "P00", "Month": m, "Measure": "Price"}, "value": v}]})
    look = lambda who: (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [  # noqa: E731
        cell(p, m) for p in ("P04", "P01", "G0", "G1", "All Products") for m in ("Jan", "Feb", "Year")]})
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "r"}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "plan", "cube": "Sales",
                                 "rule": 'if([Product:P00, Measure:Price] = 1, "read", "write")'}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "prod", "cube": "Sales",
                                 "rule": 'if(Plan![Measure:Price] = 1, "read", "write")'}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "r"}),
        closed("Feb", "1"), look("pl"),  # 0: Feb and Year read only
        ("pl", "explain_cell", {"model": "A", "cube": "Sales", "cell": cell("P04", "Feb")}),  # read only: the rule says why
        ("pl", "explain_cell", {"model": "A", "cube": "Sales", "cell": {"Product": "P00", "Month": "Jan", "Measure": "Price"}}),  # deciding (Jan is open)
        ("pl", "explain_cell", {"model": "A", "cube": "Sales", "cell": cell("P04", "Jan")}),  # writable: nothing said
        closed("Mar", "1"), look("pl"),  # 1: two months closed: Year still read only
        closed("Feb", ""), closed("Mar", ""), look("pl"),  # 2: open again
        ("boss", "write_cells", {"model": "A", "cube": "Plan", "cells": [{"cell": {"Product": "P04", "Measure": "Price"}, "value": "1"}]}),
        look("pp"),  # 3: P04, its group G0 and All Products read only
    ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    reads, explained = [], []
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            body = json.loads(expected["result"]["content"][0]["text"])
            assert not expected["result"]["isError"], (i, who, tool, body)
            if tool == "read_cells":
                reads.append(["r" if c.get("access") == "read" else "-" for c in body["cells"]])
            if tool == "explain_cell":
                explained.append((body.get("access"), body.get("read_only_because")))
    finally:
        rust.close()
    # per product P04, P01, G0, G1, All Products: Jan, Feb, Year
    assert reads[0] == list("-rr" * 5), reads[0]
    assert reads[1] == list("-rr" * 5), reads[1]
    assert reads[2] == list("---" * 5), reads[2]
    assert reads[3] == list("rrr" "---" "rrr" "---" "rrr"), reads[3]
    assert explained[0] == ("read", "the rights rule of role 'plan' on cube 'Sales' gives \"read\" there: "
                                    'if([Product:P00, Measure:Price] = 1, "read", "write").'), explained[0]
    assert explained[1][0] == "read" and explained[1][1].startswith("only model admins and the rule's deciders write"), explained[1]
    assert explained[2] == (None, None), explained[2]


def test_rights_checked_by_brute_force_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security step 4d, the checker: rights from stored values (a Lock cube holding 1 for none,
    2 for read, anything else write per product and month) changed at random, round after round,
    each change worked out only where it reads (NIISA_CHECK_RIGHTS compares that with working
    everything out). After each round every cell's right, totals too, is the one worked out here
    by brute force: the leaf's code, and for a total the lowest over the leaves under it."""
    import random

    import test_rights_parity
    from test_activity import MONTHS, PRODUCTS
    from test_rights import cli
    from test_rights_parity import RustSessions, reference_sessions
    from test_rust_server import py_handle, same
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "pl"))
    monkeypatch.setenv("NIISA_CHECK_RIGHTS", "1")
    from test_activity import doc
    folder = tmp_path / "models"
    for name in ("A", "B"):
        d = folder / name
        d.mkdir(parents=True)
        model = {**doc(), "name": name}
        model["cubes"] = model["cubes"] + [{"name": "Lock", "dimensions": ["Product", "Month"]}]
        (d / "model.json").write_text(json.dumps(model))
        import subprocess
        subprocess.run([str(binary), "compile", str(d)], check=True, capture_output=True)
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "pl", "--role", "plan")
    cli(binary, folder, "grant", "plan", "A", "write")
    groups = {f"G{g}": [p for i, p in enumerate(PRODUCTS) if i % 4 == g] for g in range(4)}
    products = list(PRODUCTS) + list(groups) + ["All Products"]
    months = list(MONTHS) + ["Year"]
    leaves_p = {p: [p] for p in PRODUCTS} | groups | {"All Products": list(PRODUCTS)}
    leaves_m = {m: [m] for m in MONTHS} | {"Year": list(MONTHS)}
    rnd = random.Random(11)
    lock = {}
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "r"}),
        ("boss", "save_rights", {"model": "A", "sandbox": "r", "role": "plan", "cube": "Sales",
                                 "rule": 'if(Lock![] = 1, "none", if(Lock![] = 2, "read", "write"))'}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "r"}),
    ]
    rounds = []
    for _ in range(60):
        writes = []
        for _ in range(rnd.randint(1, 4)):
            p, m, v = rnd.choice(PRODUCTS), rnd.choice(MONTHS), rnd.choice(["1", "2", "3", ""])
            writes.append({"cell": {"Product": p, "Month": m}, "value": v})
            lock[(p, m)] = v
        calls.append(("boss", "write_cells", {"model": "A", "cube": "Lock", "cells": writes}))
        code = lambda p, m: {"1": 0, "2": 1}.get(lock.get((p, m), ""), 2)  # noqa: E731
        rounds.append({(p, m): min(code(lp, lm) for lp in leaves_p[p] for lm in leaves_m[m]) for p in products for m in months})
        calls.append(("pl", "read_cells", {"model": "A", "cube": "Sales", "cells": [
            {"Product": p, "Month": m, "Measure": "Units"} for p in products for m in months]}))
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    got_rounds = []
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            body = json.loads(expected["result"]["content"][0]["text"])
            assert not expected["result"]["isError"], (i, who, tool, body)
            if tool == "read_cells":
                got_rounds.append([0 if c["value"] == {"access": "none"} else 1 if c.get("access") == "read" else 2 for c in body["cells"]])
    finally:
        rust.close()
    for n, (want, got) in enumerate(zip(rounds, got_rounds)):
        assert got == [want[(p, m)] for p in products for m in months], n
