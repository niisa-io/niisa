"""Security step 5a (docs/security-model.md, Dimensions): a role's right on a dimension itself.
none hides the dimension and every cube that uses it from the role; read limits nothing. Both
servers alike, call by call."""

from __future__ import annotations

import json

from test_rights import cli, model_folder
from test_rights_parity import RustSessions, reference_sessions
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import py_handle, same

import test_rights_parity


def run(binary, folder, calls):  # noqa: F811
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    out = []
    try:
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            out.append((expected["result"]["isError"], json.loads(expected["result"]["content"][0]["text"])))
    finally:
        rust.close()
    return out


def test_dimension_rights_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "nm", "mix", "rd"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "nm", "--role", "nomonth")
    cli(binary, folder, "grant", "nomonth", "A", "write")
    cli(binary, folder, "principal", "mix", "--role", "nomonth", "--role", "plan")
    cli(binary, folder, "grant", "plan", "A", "write")
    cli(binary, folder, "principal", "rd", "--role", "rdmonth")
    cli(binary, folder, "grant", "rdmonth", "A", "write")
    grant = lambda role, right, **on: ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Month", "role": role, "right": right, **on})  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        grant("nomonth", "write"),  # 1: refused, a right on the dimension is none or read
        grant("nomonth", "none"),
        grant("rdmonth", "read"),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "plan", "element": "G0", "right": "write"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Month", "role": "plan", "delete": True}),  # 5: refused, no such grant
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
        ("boss", "check_rights", {"model": "A", "dimension": "Month", "roles": ["nomonth", "rdmonth", "plan"], "elements": ["Jan"]}),
        ("boss", "describe_model", {"model": "A", "document": True}),
    ]
    jan = {"Product": "P00", "Month": "Jan", "Measure": "Units"}
    for who in ("nm", "mix", "rd"):
        calls += [
            (who, "describe_model", {"model": "A"}),
            (who, "describe_model", {"model": "A", "cube": "Sales"}),
            (who, "describe_model", {"model": "A", "dimension": "Month"}),
            (who, "search_elements", {"model": "A", "query": "Jan"}),
            (who, "search_elements", {"model": "A", "query": "J", "dimension": "Month"}),
            (who, "read_cells", {"model": "A", "cube": "Plan", "cells": [{"Product": "P00", "Measure": "Units"}, {"Product": "P01", "Measure": "Units"}]}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [jan]}),
            (who, "write_cells", {"model": "A", "cube": "Plan", "cells": [{"cell": {"Product": "P00", "Measure": "Units"}, "value": 1}]}),
        ]
    out = run(binary, folder, calls)
    assert out[1][0] and "none, read or maintain" in out[1][1]["problem"], out[1]
    assert out[5][0] and "the dimension itself" in out[5][1]["problem"], out[5]
    month = next(d for d in out[8][1]["document"]["dimensions"] if d["name"] == "Month")
    assert {"role": "nomonth", "right": "none"} in month["grants"] and {"role": "rdmonth", "right": "read"} in month["grants"], month
    roles = {r["role"]: r for r in out[7][1]["roles"]}
    assert roles["nomonth"]["counts"]["none"] == 4 and roles["nomonth"]["elements"][0]["grant"] == {"dimension": "Month"}, roles
    assert not roles["rdmonth"]["limited"] and not roles["plan"]["limited"], roles
    own = lambda xs: [x["name"] for x in xs if not x["name"].startswith("#")]  # noqa: E731 (not the attribute cubes and their dimensions)
    per = {who: out[9 + 8 * k: 17 + 8 * k] for k, who in enumerate(("nm", "mix", "rd"))}
    # nm: Month and Sales are not there; Plan is
    summary, cube, dim, search, search_dim, plan, sales, write = per["nm"]
    assert own(summary[1]["dimensions"]) == ["Product", "Measure"], summary
    assert own(summary[1]["cubes"]) == ["Plan"], summary
    assert cube[0] and cube[1]["problem"] == "There is no cube 'Sales'." and "Sales" not in cube[1]["valid_options"], cube
    assert dim[0] and dim[1]["problem"] == "There is no dimension 'Month'.", dim
    assert not search[0] and search[1]["matches"] == [], search
    assert search_dim[0] and "Month" not in str(search_dim[1]["valid_options"]), search_dim
    assert not plan[0] and sales[0] and not write[0], (plan, sales, write)
    # mix: 'plan' reads Month, so it is there, but Sales cells come from 'plan' alone (G0)
    summary, cube, dim, search, search_dim, plan, sales, write = per["mix"]
    assert own(summary[1]["cubes"]) == ["Sales", "Plan"] and not cube[0] and not dim[0], summary
    assert [m["element"] for m in search[1]["matches"]] == ["Jan"], search
    assert [c["value"] for c in sales[1]["cells"]] == [None], sales  # P00 is in G0
    assert not write[0], write
    # rd: a read on the dimension limits nothing
    summary, cube, dim, search, search_dim, plan, sales, write = per["rd"]
    assert own(summary[1]["cubes"]) == ["Sales", "Plan"] and not sales[0] and not write[0], summary


def test_attribute_rights_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """A role's right on an attribute (step 5a): none hides it from the role, not listed, not
    usable in where, its alias values name nothing, its cells read as unknown; read limits
    nothing. A grant follows its attribute through a rename and keeps it from being deleted."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "nc", "mix", "rd"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "nc", "--role", "nocode")
    cli(binary, folder, "grant", "nocode", "A", "write")
    cli(binary, folder, "principal", "mix", "--role", "nocode", "--role", "seer")
    cli(binary, folder, "grant", "seer", "A", "write")
    cli(binary, folder, "principal", "rd", "--role", "rdcode")
    cli(binary, folder, "grant", "rdcode", "A", "write")
    attr = lambda p, a: {"Product": p, "#_Product_": a}  # noqa: E731
    grant = lambda role, right, a="Code": ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": role, "attribute": a, "right": right})  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "s"}),
        ("boss", "add_attribute", {"model": "A", "sandbox": "s", "dimension": "Product", "name": "Region", "kind": "text"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "s"}),
        ("boss", "create_sandbox", {"model": "A", "name": "v"}),
        ("boss", "write_cells", {"model": "A", "sandbox": "v", "cube": "#_Product", "cells": [
            {"cell": attr("P00", "Code"), "value": "X00"}, {"cell": attr("P00", "Region"), "value": "APAC"}, {"cell": attr("P01", "Region"), "value": "EMEA"}]}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "v"}),
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        grant("nocode", "write"),  # 7: refused, a right on an attribute is none or read
        grant("nocode", "none"),
        grant("nocode", "none", "Region"),
        grant("rdcode", "read"),
        grant("nocode", "none", "Colour"),  # 11: refused, no such attribute
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
        ("boss", "create_sandbox", {"model": "A", "name": "x"}),
        ("boss", "delete_attribute", {"model": "A", "sandbox": "x", "dimension": "Product", "attribute": "Code"}),  # 14: refused, grants use it
        ("boss", "rename", {"model": "A", "sandbox": "x", "kind": "attribute", "dimension": "Product", "from": "Code", "to": "SKU"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "x"}),
        ("boss", "describe_model", {"model": "A", "document": True}),
    ]
    jan = lambda p: {"Product": p, "Month": "Jan", "Measure": "Units"}  # noqa: E731
    for who in ("nc", "mix", "rd"):
        calls += [
            (who, "describe_model", {"model": "A", "dimension": "Product"}),
            (who, "search_elements", {"model": "A", "query": "X00"}),
            (who, "search_elements", {"model": "A", "query": "P00", "dimension": "Product"}),
            (who, "read_cells", {"model": "A", "cube": "Sales", "cells": [jan("X00")]}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "where": {"Region": "APAC"}},
                                 "columns": {"dimension": "Month"}, "filter": {"Measure": "Units"}}),
            (who, "read_cells", {"model": "A", "cube": "#_Product", "cells": [attr("P00", "SKU")]}),
        ]
    out = run(binary, folder, calls)
    assert out[7][0] and "none or read" in out[7][1]["problem"], out[7]
    assert out[11][0] and "Colour" in out[11][1]["problem"], out[11]
    assert out[14][0] and "the grant of role 'nocode' on attribute 'Code'" in out[14][1]["valid_options"], out[14]
    product = next(d for d in out[17][1]["document"]["dimensions"] if d["name"] == "Product")
    assert {"role": "nocode", "attribute": "SKU", "right": "none"} in product["grants"], product  # followed the rename
    per = {who: out[18 + 6 * k: 24 + 6 * k] for k, who in enumerate(("nc", "mix", "rd"))}
    describe, search_alias, search_name, by_alias, where, cell = per["nc"]
    assert [a["name"] for a in describe[1]["dimensions"][0].get("attributes", [])] == [], describe
    assert all(m["match"] == "close" for m in search_alias[1]["matches"]), search_alias  # a near spelling, never the hidden alias
    assert "alias_attributes" not in search_name[1]["matches"][0], search_name
    assert by_alias[0] and by_alias[1]["problem"] == "'X00' is not an element of dimension 'Product'.", by_alias
    assert where[0] and where[1]["problem"] == "Dimension 'Product' has no attribute 'Region'.", where
    assert cell[0] and "'SKU' is not an element" in cell[1]["problem"], cell
    for who in ("mix", "rd"):  # another role sees them; a read on an attribute limits nothing
        describe, search_alias, search_name, by_alias, where, cell = per[who]
        assert [a["name"] for a in describe[1]["dimensions"][0]["attributes"]] == ["SKU", "Region"], (who, describe)
        assert [(m["element"], m["match"]) for m in search_alias[1]["matches"]] == [("P00", "exact")] and not by_alias[0] and not where[0], (who, search_alias)
        assert [c["value"] for c in cell[1]["cells"]] == ["X00"], (who, cell)


def test_maintain_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """A right of maintain on a dimension (step 5b): a writer adds, moves, renames and deletes its
    elements and sets their metadata, in a sandbox, without model admin, and commits that; its
    element grants still decide which elements it may change. Nothing else of model admin."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "md", "full", "plain"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    for who, role in (("md", "mdata"), ("full", "mfull"), ("plain", "plainw")):
        cli(binary, folder, "principal", who, "--role", role)
        cli(binary, folder, "grant", role, "A", "write")
    g = lambda role, right, **on: ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": role, "right": right, **on})  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        g("mdata", "maintain"), g("mfull", "maintain"), g("mdata", "write", element="G0"), g("mdata", "read", element="G1"),
        g("mfull", "maintain", attribute="Code"),  # 6: refused, an attribute's right is none or read
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
        ("md", "create_sandbox", {"model": "A", "name": "m"}),
        ("md", "add_elements", {"model": "A", "sandbox": "m", "dimension": "Product", "elements": ["N1"], "under": "G0"}),
        ("md", "add_elements", {"model": "A", "sandbox": "m", "dimension": "Product", "elements": ["N2"], "under": "G1"}),  # 10: refused, G1 is read
        ("md", "add_elements", {"model": "A", "sandbox": "m", "dimension": "Product", "elements": ["N3"]}),  # 11: refused, at the top
        ("md", "add_elements", {"model": "A", "sandbox": "m", "dimension": "Product", "elements": ["N4"], "under": "G2"}),  # 12: refused, G2 hidden
        ("md", "move_element", {"model": "A", "sandbox": "m", "dimension": "Product", "element": "P00", "from": "G0", "to": "G1"}),  # 13: refused
        ("md", "rename", {"model": "A", "sandbox": "m", "kind": "element", "dimension": "Product", "from": "P08", "to": "P08x"}),
        ("md", "delete_element", {"model": "A", "sandbox": "m", "dimension": "Product", "element": "P04"}),
        ("md", "set_metadata", {"model": "A", "sandbox": "m", "dimension": "Product", "element": "P00", "description": "kept"}),
        ("md", "load_dimension", {"model": "A", "sandbox": "m", "dimension": "Product", "rows": [{"element": "N5", "parent": "G0"}]}),  # 17: refused
        ("md", "rename", {"model": "A", "sandbox": "m", "kind": "element", "dimension": "Month", "from": "Jan", "to": "January"}),  # 18: refused
        ("md", "set_metadata", {"model": "A", "sandbox": "m", "dimension": "Product", "description": "all"}),  # 19: refused, not one element
        ("md", "commit_sandbox", {"model": "A", "sandbox": "m"}),
        ("full", "create_sandbox", {"model": "A", "name": "f"}),
        ("full", "add_elements", {"model": "A", "sandbox": "f", "dimension": "Product", "elements": ["Top9"]}),
        ("full", "commit_sandbox", {"model": "A", "sandbox": "f"}),
        ("plain", "create_sandbox", {"model": "A", "name": "p"}),
        ("plain", "add_elements", {"model": "A", "sandbox": "p", "dimension": "Product", "elements": ["X"], "under": "G0"}),  # 25: refused
        ("boss", "search_elements", {"model": "A", "query": "N1"}),
        ("boss", "search_elements", {"model": "A", "query": "Top9"}),
        ("boss", "search_elements", {"model": "A", "query": "P08x"}),
    ]
    out = [(False, {})] + run(binary, folder, calls)  # numbered from 1, as the comments count
    refused = {i for i, (err, _) in enumerate(out) if err}
    assert refused == {6, 10, 11, 12, 13, 17, 18, 19, 25}, [(i, out[i][1].get("problem")) for i in sorted(refused)]
    assert "write on it" in out[10][1]["problem"] and "top" in out[11][1]["problem"], (out[10], out[11])
    assert out[12][1]["problem"] == "'G2' is not an element of dimension 'Product'.", out[12]
    assert "needs admin" in out[18][1]["problem"] and "needs admin" in out[25][1]["problem"], (out[18], out[25])
    assert [m["element"] for m in out[26][1]["matches"] if m["match"] == "exact"] == ["N1"], out[26]
    assert [m["element"] for m in out[27][1]["matches"] if m["match"] == "exact"] == ["Top9"], out[27]
    assert [m["element"] for m in out[28][1]["matches"] if m["match"] == "exact"] == ["P08x"], out[28]


def test_definitions_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """Who reads a definition (step 5c): a rule's text only if the caller may read all it names and
    reads (here a cube it may not read); a subset only if it may read all its definition reads
    (elements, attributes, cells), else the subset is not there; a link's definition only to a
    reader of its source cube, else a note. Both servers alike."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "lim", "both"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "lim", "--role", "limg")
    cli(binary, folder, "grant", "limg", "A", "write")
    cli(binary, folder, "grant", "limg", "A/Plan", "none")
    cli(binary, folder, "principal", "both", "--role", "reader")
    cli(binary, folder, "grant", "reader", "A", "read")
    cli(binary, folder, "grant", "reader", "B", "read")
    sub = lambda name, definition: ("boss", "save_subset", {"model": "A", "sandbox": "d", "dimension": "Product", "name": name, "definition": definition})  # noqa: E731
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "d"}),
        ("boss", "save_rule", {"model": "A", "sandbox": "d", "cube": "Sales", "rule": "rule p for leaves: [Price] = Plan![Measure:Units]"}),
        ("boss", "save_rule", {"model": "A", "sandbox": "d", "cube": "Sales", "rule": "rule u for leaves: [Units] = 1"}),
        ("boss", "save_link", {"model": "A", "sandbox": "d", "link": {"name": "FromB", "model": "B", "cube": "Plan",
                                                                         "map": {"Product": "Product", "Measure": "Measure"}}}),
        sub("Under G0", {"hierarchy": {"below": "G0"}}),
        sub("Under G1", {"hierarchy": {"below": "G1"}}),
        sub("Picked", {"picklist": {"elements": ["P00", "P01"]}}),
        sub("Coded", {"text": {"regex": "^X", "on": "Code"}}),
        sub("Big plan", {"data": {"cube": "Plan", "cell": {"Measure": "Units"}, "top": 2}}),
        sub("Big sales", {"data": {"cube": "Sales", "cell": {"Month": "Jan", "Measure": "Units"}, "top": 2}}),
        ("boss", "save_grant", {"model": "A", "sandbox": "d", "dimension": "Product", "role": "limg", "element": "G0", "right": "write"}),
        ("boss", "save_grant", {"model": "A", "sandbox": "d", "dimension": "Product", "role": "limg", "attribute": "Code", "right": "none"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "d"}),
    ]
    for who in ("boss", "lim", "both"):
        calls += [
            (who, "describe_model", {"model": "A"}),
            (who, "search_elements", {"model": "A", "query": "Under"}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "subset": "Under G0"},
                                 "columns": {"dimension": "Measure"}, "filter": {"Month": "Jan"}}),
            (who, "read_slice", {"model": "A", "cube": "Sales", "rows": {"dimension": "Product", "subset": "Picked"},
                                 "columns": {"dimension": "Measure"}, "filter": {"Month": "Jan"}}),
            (who, "explain_cell", {"model": "A", "cube": "Sales", "cell": {"Product": "P00", "Month": "Jan", "Measure": "Price"}}),
        ]
    out = run(binary, folder, calls)
    assert not any(err for err, _ in out[:13]), [(i, x[1].get("problem")) for i, x in enumerate(out[:13]) if x[0]]
    by = {who: out[13 + 5 * k: 18 + 5 * k] for k, who in enumerate(("boss", "lim", "both"))}
    subsets = lambda d: {s["name"] for x in d["dimensions"] if x["name"] == "Product" for s in x.get("subsets", [])}  # noqa: E731
    cube = lambda d, n: next(c for c in d["cubes"] if c["name"] == n)  # noqa: E731
    assert not any(by[w][0][0] for w in by), {w: by[w][0] for w in by if by[w][0][0]}
    boss, lim, both = (by[w][0][1] for w in ("boss", "lim", "both"))
    assert subsets(boss) == {"Under G0", "Under G1", "Picked", "Coded", "Big plan", "Big sales"}, subsets(boss)
    assert subsets(lim) == {"Under G0"}, subsets(lim)  # G1, P01, Code, Plan and Sales cells of G1-G3 are hidden
    assert subsets(both) == subsets(boss), subsets(both)
    assert len(cube(boss, "Sales")["rules"]) == 2 and len(cube(lim, "Sales")["rules"]) == 1, cube(lim, "Sales")
    assert cube(lim, "Sales")["rules_you_cannot_read"] == 1, cube(lim, "Sales")
    assert "pins" in cube(boss, "FromB")["link"] and "pins" in cube(both, "FromB")["link"], cube(both, "FromB")
    assert cube(lim, "FromB")["link"] == {"note": "Filled by a link from a cube you cannot read; its definition is not shown."}, cube(lim, "FromB")
    assert [s["subset"] for s in by["lim"][1][1].get("subsets", [])] == ["Under G0"], by["lim"][1]
    assert not by["lim"][2][0] and by["lim"][3][0], (by["lim"][2], by["lim"][3])
    assert by["lim"][3][1]["problem"].startswith("Dimension 'Product' has no subset 'Picked'"), by["lim"][3]
    assert not by["both"][3][0], by["both"][3]
    lim_x, boss_x = by["lim"][4][1], by["boss"][4][1]
    assert "rule_note" in lim_x and lim_x["inputs_you_cannot_read"] == 1 and "Plan!" not in json.dumps(lim_x), lim_x
    assert "rule_note" not in boss_x and "Plan!" in json.dumps(boss_x), boss_x


def test_private_subsets_alike(binary, tmp_path, monkeypatch):  # noqa: F811
    """Private subsets (step 5d): any principal with read on the model saves and deletes its own,
    with no sandbox; only it sees them, under the names it gave, apart from another owner's of the
    same name; a shared subset's name is refused; a definition naming what it cannot see is
    refused as unknown. Server admins see them all. Both servers alike."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "ana", "ben", "wri"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    for who, role, right in (("ana", "ra", "read"), ("ben", "rb", "read"), ("wri", "rw", "write")):
        cli(binary, folder, "principal", who, "--role", role)
        cli(binary, folder, "grant", role, "A", right)
    priv = lambda who, name, definition: (who, "save_subset", {"model": "A", "dimension": "Product", "name": name,  # noqa: E731
                                                               "definition": {**definition, "scope": "private"}})
    rows = lambda who, subset: (who, "read_slice", {"model": "A", "cube": "Plan", "rows": {"dimension": "Product", "subset": subset},  # noqa: E731
                                                    "columns": {"dimension": "Measure"}})
    calls = [
        ("boss", "create_sandbox", {"model": "A", "name": "g"}),
        ("boss", "save_subset", {"model": "A", "sandbox": "g", "dimension": "Product", "name": "Team", "definition": {"hierarchy": {"below": "G2"}}}),
        ("boss", "save_grant", {"model": "A", "sandbox": "g", "dimension": "Product", "role": "ra", "attribute": "Code", "right": "none"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "g"}),
        priv("ana", "Mine", {"picklist": {"elements": ["P00", "P01"]}}),
        priv("ben", "Mine", {"hierarchy": {"below": "G1"}}),
        priv("ana", "Team", {"hierarchy": {"below": "G3"}}),  # 7: refused, a shared subset's name
        priv("ana", "Coded", {"text": {"regex": "^X", "on": "Code"}}),  # 8: refused, Code is hidden from ana
        priv("ana", "Typo", {"text": {"regex": "^X", "on": "Cdoe"}}),  # 9: refused the same way
        priv("ana", "Ghost", {"picklist": {"elements": ["P99"]}}),  # 10: refused, no such element
        ("ana", "describe_model", {"model": "A", "dimension": "Product"}),
        ("ben", "describe_model", {"model": "A", "dimension": "Product"}),
        ("boss", "describe_model", {"model": "A", "dimension": "Product"}),
        rows("ana", "Mine"), rows("ben", "Mine"), rows("wri", "Mine"),  # 16: refused, not wri's
        ("ana", "search_elements", {"model": "A", "query": "Mine"}),
        ("ana", "save_subset", {"model": "A", "dimension": "Product", "name": "Team", "delete": True}),  # 18: refused, shared
        ("ana", "save_subset", {"model": "A", "dimension": "Product", "name": "Mine", "delete": True}),
        rows("ana", "Mine"),  # 20: refused, deleted
        rows("ben", "Mine"),
        ("wri", "save_subset", {"model": "A", "dimension": "Product", "name": "Team", "definition": {"hierarchy": {"below": "G3"}}}),  # 22: refused
    ]
    out = [(False, {})] + run(binary, folder, calls)
    refused = {i for i, (err, _) in enumerate(out) if err}
    assert refused == {7, 8, 9, 10, 16, 18, 20, 22}, [(i, out[i][1].get("problem")) for i in sorted(refused)]
    assert out[8][1]["problem"] == "Dimension 'Product' has no attribute 'Code'.", out[8]
    assert out[9][1]["problem"] == "Dimension 'Product' has no attribute 'Cdoe'.", out[9]
    names = lambda d: sorted(s["name"] for x in d["dimensions"] if x["name"] == "Product" for s in x.get("subsets", []))  # noqa: E731
    assert names(out[11][1]) == ["Mine", "Team"] and names(out[12][1]) == ["Mine", "Team"], (names(out[11][1]), names(out[12][1]))
    assert names(out[13][1]) == ["#_private:ana:Mine", "#_private:ben:Mine", "Team"], names(out[13][1])
    assert out[14][1] != out[15][1], (out[14], out[15])  # each owner's own "Mine"
    assert [s["subset"] for s in out[17][1].get("subsets", [])] == ["Mine"], out[17]
    assert "is shared" in out[18][1]["problem"] and "needs admin" in out[22][1]["problem"], (out[18], out[22])
    assert not out[21][0] and out[21][1] == out[15][1] | {"context": out[21][1]["context"]}, out[21]  # ben's kept


def test_replays_and_activity_are_the_callers_own(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security review (Dec 28): an op_id is the caller's own, so another principal giving the same
    op_id has its call run, not another's answer replayed (both servers alike); and activity counts
    a change to another principal's private subset without showing it (the Rust server's record)."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "ana", "ben"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    for who, role in (("ana", "ra"), ("ben", "rb")):
        cli(binary, folder, "principal", who, "--role", role)
        cli(binary, folder, "grant", role, "A", "write")
    priv = lambda who, name: (who, "save_subset", {"model": "A", "dimension": "Product", "name": name, "op_id": "same",  # noqa: E731
                                                   "definition": {"picklist": {"elements": ["P00"]}, "scope": "private"}})
    write = lambda who, v: (who, "write_cells", {"model": "A", "cube": "Plan", "op_id": "w",  # noqa: E731
                                                 "cells": [{"cell": {"Product": "P00", "Measure": "Units"}, "value": v}]})
    out = run(binary, folder, [priv("ana", "Secret plan"), priv("ben", "Other"), write("ana", "5"), write("ben", "7"), write("ben", "9")])
    assert out[1][1]["changes"][0]["subset"] == "Other" and "replayed" not in out[1][1], out[1]
    assert out[3][1]["cells"][0]["value"] == "7.00" and "replayed" not in out[3][1], out[3]
    assert out[4][1].get("replayed") is True and out[4][1]["cells"][0]["value"] == "7.00", out[4]  # ben's own replay
    rust = RustSessions(binary, folder)
    try:
        call = lambda who, i, tool, args: json.loads(rust.handle(who, {"jsonrpc": "2.0", "id": i, "method": "tools/call",  # noqa: E731
                                                                     "params": {"name": tool, "arguments": args}})["result"]["content"][0]["text"])
        call("ana", 1, *priv("ana", "Secret plan")[1:])
        mine, theirs = call("ana", 2, "activity", {"model": "A"}), call("ben", 3, "activity", {"model": "A"})
    finally:
        rust.close()
    assert "#_private:ana:Secret plan" in json.dumps(mine), mine
    assert "Secret plan" not in json.dumps(theirs) and theirs["commits"][0]["structure_you_cannot_read"] == 1, theirs


def test_misspelt_cube_lists_only_readable_cubes(binary, tmp_path, monkeypatch):  # noqa: F811
    """Security review (Dec 28): a misspelt cube's valid options list only the cubes the caller may
    read. Both servers alike."""
    monkeypatch.setattr(test_rights_parity, "PEOPLE", ("boss", "ana"))
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "ana", "--role", "ra")
    cli(binary, folder, "grant", "ra", "A", "write")
    cli(binary, folder, "grant", "ra", "A/Plan", "none")
    cell = {"Product": "P00", "Measure": "Units"}
    out = run(binary, folder, [
        ("ana", "read_cells", {"model": "A", "cube": "Plam", "cells": [cell]}),
        ("ana", "explain_cell", {"model": "A", "cube": "Plam", "cell": cell}),
        ("boss", "read_cells", {"model": "A", "cube": "Plam", "cells": [cell]}),
    ])
    for err, body in out[:2]:
        assert err and "Plan" not in body["valid_options"] and "Sales" in body["valid_options"], body
    assert "Plan" in out[2][1]["valid_options"], out[2]
