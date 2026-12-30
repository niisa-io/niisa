# SPDX-License-Identifier: AGPL-3.0-only
"""Parity tests: the Rust MCP server against the Python reference server, call for call.

Random tool calls (good ones, typos, bad names, limits and error paths) go to both servers; every
JSON-RPC response must match once parsed (floats to 1e-12 relative). Tool definitions must match
the reference's exactly, so engine/src/tools.json cannot drift from niisa_ref/mcp_server.py.
"""

import copy
import json
import random
import re
import subprocess

import pytest

from conftest import CONSTANT_RULES, FINANCE_INPUTS, FX_INPUTS, MODEL
from niisa_ref import Model, mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from niisa_ref.generator import generate
from test_rust_engine import SLOW, binary  # noqa: F401 (binary is a fixture)

PORTED = ["describe_model", "search_elements", "read_slice", "read_cells"]


@pytest.fixture(autouse=True, params=["default", "grid"])
def grid_path(request, monkeypatch):
    """Run each server test twice: as configured, and with read_slice answering every uncovered
    total through the one-scan grid path (NIISA_GRID_MIN=1)."""
    if request.param == "grid":
        monkeypatch.setenv("NIISA_GRID_MIN", "1")
    else:
        monkeypatch.delenv("NIISA_GRID_MIN", raising=False)
    return request.param


class RustServer:
    """The Rust server on an engine directory. Parity tests run it --memory-only, so engine
    directories reused across tests keep their exported state; durable=True writes commits to the
    directory's log (stderr then goes to `stderr_path` when given)."""

    def __init__(self, binary, engine_dir, durable=False, env=None, stderr_path=None):
        args = [str(binary), "serve", str(engine_dir)] + ([] if durable else ["--memory-only"])
        self.stderr_file = open(stderr_path, "w") if stderr_path else None
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.stderr_file or subprocess.PIPE, text=True, env=env)

    def handle(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, self.proc.stderr.read()[-2000:] if self.proc.stderr else "server ended"
        return json.loads(line)

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)
        if self.stderr_file:
            self.stderr_file.close()


def py_handle(server, message):
    return json.loads(mcp_server._dumps(server.handle(message)))


def same(a, b, path="$"):
    """Equal JSON, with tool-result text compared as parsed JSON and floats approximately."""
    if isinstance(a, dict) and isinstance(b, dict):
        if path.endswith(".serverInfo"):
            # The Rust server adds what the build is: its licence, source link and commit
            # (engine/src/about.rs), which the reference does not know.
            assert b["license"] == "AGPL-3.0-only" and b["source"].startswith("http"), (path, b)
            b = {k: v for k, v in b.items() if k not in ("license", "source", "commit")}
        assert list(a) == list(b), (path, list(a), list(b))
        for k in a:
            if k == "text" and isinstance(a[k], str) and set(a) == {"type", "text"}:  # an MCP content item, not a cell's display text
                same(json.loads(a[k]), json.loads(b[k]), f"{path}.text")
            else:
                same(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b), (path, len(a), len(b), a[:3], b[:3])
        for i, (x, y) in enumerate(zip(a, b)):
            same(x, y, f"{path}[{i}]")
    elif isinstance(a, float) or isinstance(b, float):
        assert isinstance(a, (int, float)) and isinstance(b, (int, float)), (path, a, b)
        assert a == pytest.approx(b, rel=1e-12, abs=1e-15), (path, a, b)
    else:
        assert a == b, (path, a, b)


def typo(rng, name):
    if len(name) < 3:
        return name + "x"
    i = rng.randrange(len(name))
    return rng.choice([name[:i] + name[i + 1:], name[:i] + name[i] + name[i:], name[:i] + "q" + name[i + 1:]])


def element_name(rng, dim):
    e = rng.choice(dim.elements)
    roll = rng.random()
    if roll < 0.08:
        return typo(rng, e.name)
    if roll < 0.15:
        return e.name.upper()
    if roll < 0.2 and e.aliases:
        return rng.choice(e.aliases)
    return e.name


def random_cell(rng, cube, keep=0.6):
    cell = {}
    for d in cube.dims:
        if rng.random() < keep:
            key = d.name if rng.random() < 0.9 else d.name.lower()
            cell[key] = element_name(rng, d)
    if rng.random() < 0.03:
        cell[typo(rng, cube.dims[0].name)] = cube.dims[0].elements[0].name
    return cell


def random_axis(rng, cube, avoid=()):
    dim = rng.choice([d for d in cube.dims if d.name not in avoid])
    axis = {"dimension": dim.name}
    if rng.random() < 0.25:  # a subset, model or standard; now and then a wrong name or a parent as well
        axis["subset"] = rng.choice(list(dim.subsets))
        roll = rng.random()
        if roll < 0.05:
            axis["subset"] = typo(rng, axis["subset"])
        elif roll < 0.08:
            axis["parent" if rng.random() < 0.5 else "leaves"] = rng.choice(dim.elements).name
        if dim.attribute_defs and rng.random() < 0.2:
            axis["where"] = {rng.choice(list(dim.attribute_defs)): rng.choice(["APAC", {"!=": "APAC"}])}
        return axis
    consolidated = [e for e in dim.elements if e.children]
    roll = rng.random()
    if roll < 0.6 and consolidated:
        axis["parent"] = rng.choice(consolidated).name
    elif roll < 0.7:
        axis["parent"] = rng.choice(dim.elements).name  # may be a leaf: an error
    if rng.random() < 0.15:
        axis["leaves"] = True
    return axis


def make_calls(model, rng, n):
    cubes = list(model.cubes.values())
    dims = list(model.dimensions.values())
    aliases = [a for d in dims for e in d.elements for a in e.aliases]
    calls = [("describe_model", {})]
    for _ in range(n):
        cube = rng.choice(cubes)
        cube_name = cube.name if rng.random() < 0.9 else rng.choice([cube.name.lower(), typo(rng, cube.name)])
        roll = rng.random()
        if roll < 0.25:
            d = rng.choice(dims)
            e = rng.choice(d.elements)
            q = rng.choice([e.name, e.name.lower(), e.name[: rng.randint(1, max(1, len(e.name)))], typo(rng, e.name),
                            *(e.aliases or []), "  " + e.name.upper() + " ", "zzzz"])
            if aliases and rng.random() < 0.15:
                q = rng.choice([rng.choice(aliases), rng.choice(aliases).lower()])
            args = {"query": q}
            if rng.random() < 0.4:
                args["dimension"] = rng.choice([d.name, d.name.upper(), typo(rng, d.name)])
            if rng.random() < 0.3:
                args["limit"] = rng.choice([1, 3, 5, 100, 500, 0, "4"])
            calls.append(("search_elements", args))
        elif roll < 0.55:
            k = rng.choice([1, 1, 2, 5, 12])
            args = {"cube": cube_name, "cells": [random_cell(rng, cube) for _ in range(k)]}
            if rng.random() < 0.02:
                args["cells"] = []
            calls.append(("read_cells", args))
        elif roll < 0.75:
            tool = rng.choice(["explain_cell", "explain_cell", "drill_through"])
            args = {"cube": cube_name, "cell": random_cell(rng, cube, keep=rng.choice([0.3, 0.7, 1.0]))}
            if tool == "drill_through" and rng.random() < 0.4:
                args["limit"] = rng.choice([1, 3, 300])
            if rng.random() < 0.03:
                args["sandbox"] = "nope"
            calls.append((tool, args))
        else:
            args = {"cube": cube_name, "rows": random_axis(rng, cube)}
            if rng.random() < 0.3:
                args["columns"] = random_axis(rng, cube, avoid=() if rng.random() < 0.1 else (args["rows"]["dimension"],))
            if rng.random() < 0.7:
                f = random_cell(rng, cube, keep=0.4)
                if rng.random() < 0.85:
                    on_axis = {args["rows"]["dimension"].lower(), args.get("columns", {}).get("dimension", "").lower()}
                    f = {k: v for k, v in f.items() if k.lower() not in on_axis}
                args["filter"] = f
            if rng.random() < 0.2 and ("columns" not in args or rng.random() < 0.1):
                d = rng.choice(cube.dims)
                args["compare_with"] = {d.name: element_name(rng, d)}
            if rng.random() < 0.2:
                args["top"] = rng.choice([1, 3, 10])
            if rng.random() < 0.2:
                args["include_empty"] = True
            if rng.random() < 0.2:
                args["limit"] = rng.choice([1, 5, 300])
            calls.append(("read_slice", args))
    calls += [("read_cells", {"cube": cubes[0].name}), ("read_cells", {"cube": cubes[0].name, "cells": [{}], "nope": 1}),
              ("search_elements", {})]
    return calls


def check_parity(binary, model_dir, calls, guard=True):
    model, data = load_model_dir(model_dir)
    engine_dir = export_dir(model_dir)
    py = mcp_server.Server(Api(model, data))
    rust = RustServer(binary, engine_dir)
    try:
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        same(py_handle(py, init), rust.handle(init))
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        assert rust.handle(listing) == py_handle(py, listing)
        errors = 0
        for i, (tool, args) in enumerate(calls, start=2):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py, message), rust.handle(message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {json.dumps(args)}\n{exc}") from None
            errors += expected["result"]["isError"]
        unknown = {"jsonrpc": "2.0", "id": 9999, "method": "tools/call", "params": {"name": "nope", "arguments": {}}}
        same(py_handle(py, unknown), rust.handle(unknown))
        # Guard against a vacuous pass: both good calls and errors were compared.
        assert not guard or (errors > 0 and len(calls) - errors >= 100), (errors, len(calls))
    finally:
        rust.close()


@pytest.mark.parametrize("preset,cells,seed", [
    ("tiny", None, 1), ("tiny", None, 2),
    pytest.param("standard", 30_000, 3, marks=SLOW),
    pytest.param("deep_wide", 30_000, 4, marks=SLOW)])
def test_read_tools_match_reference(binary, tmp_path, preset, cells, seed):
    generate(preset, tmp_path / "m", cells=cells, seed=13)
    add_random_subsets(tmp_path / "m", seed)
    model, _ = load_model_dir(tmp_path / "m")
    check_parity(binary, tmp_path / "m", make_calls(model, random.Random(seed), 400))


TEXT_ROWS = [  # (Entity, Department, Time, Currency, text) for Account Comment, Measure Local Amt
    ("AU01", "Sales Dept", "Jan", "AUD", "Price review due"),
    ("AU01", "Ops", "Feb", "AUD", 'Said "hold", then, later: go'),
    ("NZ01", "Ops", "Jan", "NZD", "line one\nline two"),
    ("NZ01", "Corporate", "Feb", "NZD", "  spaced  "),
    ("AU01", "Corporate", "Jan", "AUD", "Ünïcödé ✓"),
]


def _csv(text):
    return '"' + text.replace('"', '""') + '"' if any(ch in text for ch in ',"\n\r') or text != text.strip() else text


# Overrides, a value with a comma, and a clear (AU01's Exclude FX), so an element has no value.
ATTRIBUTE_ROWS = ["element,attribute,value", "NZ01,Exclude FX,2", 'AU01,Region,"Oceania, south"', "Group,Code,GRP2", "AU01,Exclude FX,"]


def hand_built_model_dir(path, default_type=None, graph=False, text=False, attributes=False, constant_terms=False):
    """The hand-built test model (aliases, units, descriptions) as a model directory. With graph,
    dimensions are general graphs: a month under several totals in one hierarchy, a second root
    with fractional weights (an average, and thirds that do not terminate as decimals), and a
    consolidated department shared by two hierarchies. With constant_terms, CONSTANT_RULES (leaf
    rules with constant and cross-cube terms, and ones with no same-cube reference) come first."""
    (path / "data").mkdir(parents=True)
    # Plus a fixed(4) statistic beside fixed(1) Headcount, so totals under Statistics mix
    # store scales (4 and 2) and the scale handling of sums is exercised.
    model = json.loads(json.dumps(MODEL))
    account = next(d for d in model["dimensions"] if d["name"] == "Account")
    account["hierarchies"]["Statistics"] += ["  Utilisation", "  Visits"]  # Visits is untyped: the cube's default
    account["elements"]["Utilisation"] = {"type": "fixed(4)"}
    if graph:
        time = next(d for d in model["dimensions"] if d["name"] == "Time")
        time["hierarchies"]["Calendar"] = ["FY", "  H1", "    Jan", "    Feb", "  ~Feb YTD", "    Jan", "    Feb", "  ~Jan"]
        time["consolidations"] = {"Avg": [["Jan", "1/2"], ["Feb", "1/2"]], "Thirds": [["Jan", "1/3"], ["Feb", "2/3"]],
                                  "Twice Jan": [["Jan", 2], ["Feb YTD", "-1/1000"]],
                                  # Rows of a slice under different denominators (the weights here are 0).
                                  "Measures": [["FY", 0], ["Avg", 0], ["Thirds", 0], ["Twice Jan", 0]],
                                  "Spare": ["Feb"]}  # one more root
        entity = next(d for d in model["dimensions"] if d["name"] == "Entity")
        entity["hierarchies"]["Halves"] = ["Half Group", "  *1/2 AU01", "  *0.5 NZ01"]  # fractional weights in an outline
        # A totals-only rule: Visits keeps its leaf inputs; its totals are a ratio.
        finance = next(c for c in model["cubes"] if c["name"] == "Finance")
        finance["rules"] = finance["rules"] + [
            "rule visits_per_head at totals_only: [Visits, Local Amt] = safe_div([Utilisation, Local Amt], [Headcount, Local Amt])"]
        dept = next(d for d in model["dimensions"] if d["name"] == "Department")
        dept["hierarchies"]["Other"] = ["Everything", "  Back Office", "  Sales Dept"]
    if text:  # a text account (Comment) under a zero-weight Notes total, with text inputs
        account["hierarchies"]["Notes"] = ["Notes", "  ~Comment"]
        account["elements"]["Comment"] = {"type": "text"}
    if attributes:  # Entity attributes (alias, text, numeric), a rule reading one, and an attribute file
        entity = next(d for d in model["dimensions"] if d["name"] == "Entity")
        entity["attributes"] = {"Code": {"kind": "alias"}, "Region": {"kind": "text"}, "Exclude FX": {"kind": "numeric", "type": "fixed(0)"}}
        entity["elements"] = {"Group": {"attributes": {"Code": "GRP", "Region": "Global", "Exclude FX": 7}},
                              "AU01": {"attributes": {"Code": "E01", "Region": "APAC", "Exclude FX": 1}},
                              "NZ01": {"attributes": {"Code": "E02", "Region": "APAC"}}}
        finance = next(c for c in model["cubes"] if c["name"] == "Finance")
        finance["rules"] = ["rule flagged at leaf_only: [Reporting Amt, Account:Salaries] = [Local Amt] * #_Entity![#_Entity_:Exclude FX]",
                            "rule group_flag at totals_only: [Reporting Amt, Account:Headcount] = #_Entity![#_Entity_:Exclude FX]"] + finance["rules"]
    if constant_terms:
        finance = next(c for c in model["cubes"] if c["name"] == "Finance")
        finance["rules"] = CONSTANT_RULES + finance["rules"]
    if default_type:  # the type of every account no element types (Sales, Opex, ...)
        next(c for c in model["cubes"] if c["name"] == "Finance")["default_type"] = default_type
    (path / "model.json").write_text(json.dumps(model))
    rows = ["Entity,Account,Department,Time,Scenario,Currency,Measure,value"]
    rows += [f"{e},{a},{d},{t},Actual,{c},Local Amt,{v}" for e, a, d, t, c, v in FINANCE_INPUTS]
    rows += [f"{e},Utilisation,{d},{t},Actual,AUD,Local Amt,{v}" for e, d, t, v in [
        ("AU01", "Sales Dept", "Jan", "0.8125"), ("AU01", "Ops", "Feb", "0.6667"), ("AU01", "Corporate", "Jan", "1.0003")]]
    rows += [f"{e},Visits,{d},{t},Actual,AUD,Local Amt,{v}" for e, d, t, v in [
        ("AU01", "Sales Dept", "Jan", "120"), ("NZ01", "Ops", "Feb", "35.5"), ("AU01", "Corporate", "Feb", "7.25")]]
    if text:
        rows += [f"{e},Comment,{d},{t},Actual,{c},Local Amt,{_csv(s)}" for e, d, t, c, s in TEXT_ROWS]
    (path / "data" / "Finance.csv").write_text("\n".join(rows) + "\n")
    if attributes:
        (path / "data" / "Entity.attributes.csv").write_text("\n".join(ATTRIBUTE_ROWS) + "\n")
    fx_rows = ["Currency,Time,FX Measure,value"] + [f"{c},{t},Rate,{v}" for c, t, v in FX_INPUTS]
    (path / "data" / "FX.csv").write_text("\n".join(fx_rows) + "\n")
    add_random_subsets(path, 100 + 8 * graph + 4 * text + 2 * attributes + (default_type is not None) + 16 * constant_terms)
    return path


# ----- random subsets (7c) -----------------------------------------------------------------------
def _random_cell(rng, dim, cube):
    """A cell of cube for a data stage or value sort on dim: some other dimensions named, the
    ones with no single top element always."""
    from niisa_ref.model import default_name
    return {d.name: rng.choice(d.elements).name for d in cube.dims
            if d is not dim and (default_name(d) is None or rng.random() < 0.5)}


def random_subset(rng, model, dim):
    """A valid subset definition on dim, with each stage present at random."""
    names = [e.name for e in dim.elements]
    totals = [e.name for e in dim.elements if e.children]
    cubes = [c for c in model.cubes.values() if any(d is dim for d in c.dims)]
    attrs = dim.attribute_defs
    spec = {}
    if rng.random() < 0.6:
        h = {}
        r = rng.random()
        if r < 0.35 and totals:
            h["below"] = rng.choice(totals)
        elif r < 0.6:
            h["above"] = rng.choice(names)
        if dim.hierarchies and rng.random() < 0.3:
            hname = rng.choice(list(dim.hierarchies))
            inside = dim.descendants(dim.hierarchies[hname])
            h = {k: v for k, v in h.items() if dim.resolve(v).id in inside}
            h["hierarchy"] = hname
        if h and rng.random() < 0.4:
            h["depth"] = rng.randint(0, 3)
        r = rng.random()
        if r < 0.25:
            h["leaves"] = True
        elif r < 0.4:
            h["totals"] = True
        if rng.random() < 0.15:
            h["level"] = rng.randint(0, 2)
        spec["hierarchy"] = h
    if rng.random() < 0.3:
        word = re.sub(r"[^A-Za-z0-9]", "", rng.choice(names)) or "a"
        patterns = [rng.choice(["^" + word[:2], word[-2:] + "$", word[:1], "[0-9]", "(?-i)^" + word[:1], "^(" + word[:1] + "|" + word[-1:] + ")"])
                    for _ in range(rng.choice([1, 1, 2]))]
        spec["text"] = {"regex": patterns if len(patterns) > 1 else patterns[0]}
        textual = [a for a, (k, _) in attrs.items() if k != "numeric"]
        if textual and rng.random() < 0.5:
            spec["text"]["on"] = rng.choice(textual)
    if attrs and rng.random() < 0.3:
        a = rng.choice(list(attrs))
        if attrs[a][0] == "numeric":
            spec["where"] = {a: rng.choice([{">": rng.choice(["0", "1", "2"])}, {"<=": "5"}, "1", {"in": ["1", "2", None]}, {"!=": "7"}])}
        else:
            spec["where"] = {a: rng.choice(["APAC", "apac", "Global", {"!=": "APAC"}, {"in": ["APAC", "GRP", "E01"]}, ""])}
    if cubes and rng.random() < 0.35:
        cube = rng.choice(cubes)
        op = rng.choice(["top", "above", "below"])
        spec["data"] = {"cube": cube.name, "cell": _random_cell(rng, dim, cube),
                        op: rng.randint(1, 4) if op == "top" else rng.choice(["0", "100", "-1", "1000.5", "1e3"])}
    if rng.random() < 0.25:
        spec["picklist"] = {"elements": rng.sample(names, min(len(names), rng.randint(1, 3))),
                            "mode": rng.choice(["only", "add_front", "add_end"])}
    if rng.random() < 0.4:
        by = rng.choice(["definition", "name", "attribute", "value"])
        sort = {"by": by}
        if by == "attribute":
            if attrs:
                sort["attribute"] = rng.choice(list(attrs))
            else:
                sort["by"] = "name"
        if by == "value":
            if cubes:
                cube = rng.choice(cubes)
                sort.update({"cube": cube.name, "cell": _random_cell(rng, dim, cube)})
            else:
                sort["by"] = "definition"
        if rng.random() < 0.5:
            sort["descending"] = True
        spec["sort"] = sort
    return spec


def add_random_subsets(model_dir, seed, per_dim=5):
    """Give every dimension of the model in model_dir random valid subsets (rewriting its
    model.json), unless it declares some already."""
    path = model_dir / "model.json"
    doc = json.loads(path.read_text())
    if any("subsets" in d for d in doc["dimensions"]):
        return
    model = Model.from_dict(copy.deepcopy(doc))
    rng = random.Random(seed)
    for spec in doc["dimensions"]:
        dim = model.dimensions[spec["name"]]
        spec["subsets"] = {f"S{k}": random_subset(rng, model, dim) for k in range(per_dim)}
    Model.from_dict(copy.deepcopy(doc))  # every definition is valid
    path.write_text(json.dumps(doc))


@pytest.mark.parametrize("seed,default_type,graph", [(5, None, False), (6, "fixed(5)", False), (7, None, True), (8, "fixed(3)", True)])
def test_read_tools_match_reference_on_hand_built_model(binary, tmp_path, seed, default_type, graph):
    model_dir = hand_built_model_dir(tmp_path / "m", default_type, graph)
    model, _ = load_model_dir(model_dir)
    check_parity(binary, model_dir, make_calls(model, random.Random(seed), 400))


@pytest.mark.parametrize("seed,graph", [(9, False), (10, True)])
def test_read_tools_match_reference_with_text(binary, tmp_path, seed, graph):
    model_dir = hand_built_model_dir(tmp_path / "m", None, graph, text=True)
    model, _ = load_model_dir(model_dir)
    check_parity(binary, model_dir, make_calls(model, random.Random(seed), 400))
    comment = {"Entity": "AU01", "Account": "Comment", "Department": "Ops", "Time": "Feb", "Scenario": "Actual", "Currency": "AUD",
               "Measure": "Local Amt"}
    rows = {"dimension": "Department", "parent": "All Departments"}
    check_parity(binary, model_dir, [
        ("read_cells", {"cube": "Finance", "cells": [comment, {**comment, "Entity": "Group"}, {**comment, "Account": "Notes"}]}),
        ("read_slice", {"cube": "Finance", "rows": rows, "filter": {"Account": "Comment", "Entity": "AU01", "Currency": "AUD"}, "top": 2}),
        ("read_slice", {"cube": "Finance", "rows": rows, "filter": {"Account": "Comment", "Time": "Feb"}, "compare_with": {"Account": "Sales"}}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "parent": "Notes"}, "columns": rows,
                        "filter": {"Entity": "AU01", "Time": "Feb", "Currency": "AUD"}}),
        ("explain_cell", {"cube": "Finance", "cell": comment}), ("explain_cell", {"cube": "Finance", "cell": {**comment, "Entity": "Group"}}),
        ("drill_through", {"cube": "Finance", "cell": {**comment, "Department": "All Departments", "Entity": "Group"}}),
        ("describe_model", {}), ("search_elements", {"query": "Comment"}),
        # paging (Dec 29, for the REST API's table): offset, total_rows and next_offset
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "leaves": True}, "include_empty": True, "limit": 2}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "leaves": True}, "include_empty": True, "limit": 2, "offset": 2}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "leaves": True}, "include_empty": True, "limit": 3, "offset": 1,
                        "columns": rows}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "leaves": True}, "include_empty": True, "offset": 999}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "leaves": True}, "top": 3, "offset": 1, "limit": 1}),
    ], guard=False)


@pytest.mark.parametrize("seed,graph", [(19, False), (20, True)])
def test_read_tools_match_reference_with_attributes(binary, tmp_path, seed, graph):
    model_dir = hand_built_model_dir(tmp_path / "m", None, graph, attributes=True)
    model, _ = load_model_dir(model_dir)
    check_parity(binary, model_dir, make_calls(model, random.Random(seed), 300))
    f = {"Measure": "Local Amt", "Account": "Sales"}
    au = {"Entity": "E01", "Account": "Salaries", "Department": "Sales Dept", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD",
          "Measure": "Reporting Amt"}
    rows = {"dimension": "Entity", "parent": "GRP2"}
    check_parity(binary, model_dir, [
        ("describe_model", {}), ("search_elements", {"query": "E02"}), ("search_elements", {"query": "grp"}),
        ("read_cells", {"cube": "Finance", "cells": [au, {**au, "Entity": "e02"}, {**au, "Entity": "GRP2", "Account": "Headcount",
                                                                                       "Department": "All Departments"}]}),
        ("read_cells", {"cube": "#_Entity", "cells": [{"Entity": e, "#_Entity_": a} for e in ("Group", "AU01", "NZ01")
                                                               for a in ("Code", "Region", "Exclude FX")]}),
        ("read_slice", {"cube": "#_Entity", "rows": {"dimension": "Entity"}, "columns": {"dimension": "#_Entity_"}}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": "apac"}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"!=": "APAC"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": {">": "1"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": {"in": [1, "2", None]}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": ""}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": {"<": "5"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": {">=": "0"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Colour": "red"}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"~": 1}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {">": "A"}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"in": "APAC"}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": {"<": "lots"}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": "APAC"}, "filter": f}),
        # contains: text and alias attributes, ignoring case and repeated spaces (the Explorer's column filters)
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"contains": "PA"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"contains": "south"}, "Code": {"contains": "au"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Code": {"contains": "gr"}}}, "filter": f, "include_empty": True}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Exclude FX": {"contains": "1"}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"contains": ""}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {**rows, "where": {"Region": {"contains": 3}}}, "filter": f}),
        ("explain_cell", {"cube": "Finance", "cell": au}),
        ("explain_cell", {"cube": "Finance", "cell": {**au, "Entity": "Group", "Account": "Headcount", "Department": "All Departments"}}),
        ("explain_cell", {"cube": "#_Entity", "cell": {"Entity": "Group", "#_Entity_": "Exclude FX"}}),
        ("drill_through", {"cube": "#_Entity", "cell": {"Entity": "Group", "#_Entity_": "Region"}}),
    ], guard=False)


def test_where_matches_reference_without_attributes(binary, tmp_path):
    """Until attributes reach Rust (7b step 5), 'where' on any axis gets the same answer from both."""
    model_dir = hand_built_model_dir(tmp_path / "m")
    f = {"Measure": "Local Amt"}
    check_parity(binary, model_dir, [
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Entity", "where": {"Region": "APAC"}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"},
                        "columns": {"dimension": "Entity", "parent": "Group", "where": {"x": {">": 1}}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Entity", "parent": "Nope", "where": {"Region": "APAC"}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Entity", "where": {}}, "filter": f}),
    ], guard=False)


def test_graph_slices_match_reference(binary, tmp_path):
    """Slices whose rows or columns are totals over different fractional denominators (an
    average, thirds, a total with a month counted twice), so each grid cell is divided by its
    own denominator; against shared and multi-parent elements on the other axis."""
    model_dir = hand_built_model_dir(tmp_path / "m", "fixed(3)", graph=True)
    time = {"dimension": "Time", "parent": "Measures"}
    calls = [("describe_model", {}), ("search_elements", {"query": "Jan"}), ("search_elements", {"query": "Back Office"})]
    for other in ({"dimension": "Department", "parent": "Everything"}, {"dimension": "Entity"}, {"dimension": "Currency"},
                  {"dimension": "Account", "parent": "EBITDA"}):
        for measure in ("Local Amt", "Reporting Amt"):
            f = {"Measure": measure}
            calls.append(("read_slice", {"cube": "Finance", "rows": time, "columns": other, "filter": f}))
            calls.append(("read_slice", {"cube": "Finance", "rows": other, "columns": time, "filter": f}))
            calls.append(("read_slice", {"cube": "Finance", "rows": time, "filter": {**f, "Department": "Back Office"}}))
    for t in ("Avg", "Thirds", "Twice Jan", "Feb YTD"):
        cell = {"Time": t, "Account": "Sales", "Measure": "Local Amt"}
        calls += [("read_cells", {"cube": "Finance", "cells": [cell, {**cell, "Entity": "NZ01"}]}),
                  ("explain_cell", {"cube": "Finance", "cell": cell}), ("drill_through", {"cube": "Finance", "cell": cell})]
    check_parity(binary, model_dir, calls, guard=False)


# Subsets (7c step 3): a stage of every kind on Account (deep, two hierarchies) and Entity
# (attributes), read in the base and in a sandbox whose writes change the data stages' answers.
SUBSET_DEFS = {
    "Account": {
        "Costs": {"hierarchy": {"below": "EBITDA", "leaves": True}, "text": {"regex": ["^S", "ials$"]}},
        "Top Two": {"hierarchy": {"leaves": True}, "description": "Largest two in Jan",
                    "data": {"cube": "Finance", "cell": {"Time": "Jan", "Measure": "Local Amt", "Entity": "AU01"}, "top": 2}},
        "Above 1000": {"data": {"cube": "Finance", "cell": {"Time": "Jan", "Measure": "Local Amt", "Entity": "Group"}, "above": "1000"}},
        "By Value": {"hierarchy": {"below": "EBITDA", "depth": 2},
                     "sort": {"by": "value", "cube": "Finance", "cell": {"Time": "Jan", "Measure": "Local Amt"}, "descending": True}},
        "Above Sales": {"hierarchy": {"above": "Sales", "hierarchy": "P&L"}},
        "Above Sales Any": {"hierarchy": {"above": "Sales", "depth": 1}, "sort": {"by": "name"}},
        "Picked": {"picklist": {"elements": ["Salaries", "Sales", "Opex"], "mode": "add_front"}, "hierarchy": {"below": "Opex"}},
        "Only": {"picklist": {"elements": ["Materials", "Revenue", "Sales"]}, "hierarchy": {"below": "Gross Margin", "level": 0}},
        "Level 1 Down": {"hierarchy": {"level": 1}, "sort": {"by": "definition", "descending": True}},
        "No Case": {"text": {"regex": "(?-i)^s"}},
    },
    "Entity": {
        "APAC": {"where": {"Region": "APAC"}, "sort": {"by": "attribute", "attribute": "Exclude FX", "descending": True}},
        "Coded": {"text": {"regex": "^E0", "on": "Code"}, "picklist": {"elements": ["GRP"], "mode": "add_end"}},
        "By Region": {"sort": {"by": "attribute", "attribute": "Region"}},
    },
}


def test_subsets_match_reference(binary, tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m", None, False, attributes=True)
    doc = json.loads((model_dir / "model.json").read_text())
    for d in doc["dimensions"]:
        d["subsets"] = copy.deepcopy(SUBSET_DEFS.get(d["name"], {}))
    # Thresholds equal to a value the data stage reads (above and below are strict), and an
    # element whose place in a name sort depends on case (names sort case-insensitively).
    model, data = load_model_dir(model_dir)
    cell = {"Time": "Jan", "Measure": "Local Amt", "Entity": "AU01"}
    sales = Api(model, data).read_cells("Finance", [{**cell, "Account": "Sales"}])["cells"][0]["value"]
    assert sales not in (None, "0")
    account = next(d for d in doc["dimensions"] if d["name"] == "Account")
    for op in ("above", "below"):
        account["subsets"][f"Data {op} Sales"] = {"data": {"cube": "Finance", "cell": cell, op: sales}}
    entity = next(d for d in doc["dimensions"] if d["name"] == "Entity")
    entity["hierarchies"]["Legal"].append("  au02")
    entity["subsets"]["By Name"] = {"sort": {"by": "name"}}
    (model_dir / "model.json").write_text(json.dumps(doc))
    SUBSET_DEFS_HERE = {d["name"]: d["subsets"] for d in doc["dimensions"]}
    model, _ = load_model_dir(model_dir)
    f = {"Time": "Jan", "Measure": "Local Amt"}
    reads = [("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "subset": name}, "filter": f, "include_empty": True})
             for name in list(SUBSET_DEFS_HERE["Account"]) + ["#_All", "#_Leaves", "#_Totals", "#_EBITDA tree", "#_FX Translated tree", "#_Level 0", "#_Level 3", "#_Default"]]
    reads += [("read_slice", {"cube": "Finance", "rows": {"dimension": "Entity", "subset": name}, "columns": {"dimension": "Account", "subset": "Top Two"},
                              "filter": f, "include_empty": True}) for name in list(SUBSET_DEFS_HERE["Entity"]) + ["#_Group tree"]]
    reads += [("read_slice", {"cube": "#_Entity", "rows": {"dimension": "Entity", "subset": "Coded"}, "columns": {"dimension": "#_Entity_", "subset": "#_All"}})]
    au_jan = {"Entity": "AU01", "Department": "Sales Dept", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
    calls = reads + [
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Entity", "subset": "APAC", "where": {"Region": "APAC"}}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "subset": "Costz"}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "subset": "Costs", "parent": "EBITDA"}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account"}, "columns": {"dimension": "Entity", "subset": "#_All", "leaves": True}, "filter": f}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "subset": None}, "filter": f}),
        ("describe_model", {}), ("search_elements", {"query": "above"}), ("search_elements", {"query": "Top Two"}),
        ("search_elements", {"query": "o", "limit": 2}), ("search_elements", {"query": "apac", "dimension": "Entity"}),
        ("create_sandbox", {}),
        ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": {**au_jan, "Account": "Materials"}, "value": "999999"}]}),
        ("write_cells", {"sandbox": "sb1", "cube": "#_Entity", "cells": [{"cell": {"Entity": "NZ01", "#_Entity_": "Exclude FX"}, "value": "9"},
                                                                         {"cell": {"Entity": "Group", "#_Entity_": "Region"}, "value": "APAC"}]}),
    ] + [(tool, {**args, "sandbox": "sb1"}) for tool, args in reads]
    check_parity(binary, model_dir, calls, guard=False)


def test_format_1_matches_reference(binary, tmp_path):
    """A format 1 model (rules in words, '/', descriptions): describe_model shows the
    descriptions, explain_cell gives a rule's description, and random reads agree."""
    from conftest import RULES_1
    model_dir = hand_built_model_dir(tmp_path / "m")
    doc = json.loads((model_dir / "model.json").read_text())
    doc = {"format": 1, **doc}
    rules = json.loads(json.dumps(RULES_1))  # fx_reporting's target as a subset of the FX Translated leaves
    rules[1]["rule"] = rules[1]["rule"].replace("Account:FX Translated", "Account:{FX Accounts}")
    # explain_cell's formula: brackets on either side, negation, functions and numbers.
    # (Rules with constant terms have their own test, test_constant_terms_match_reference.)
    rules.insert(0, "rule nested for leaves: [Services, Reporting Amt] = [Local Amt] - ([Local Amt] * 2.50 - -[Local Amt]) / "
                    "([Local Amt] + [Local Amt]) + min(abs(-([Local Amt] - [Local Amt] * 3)), [Local Amt]) * (2 / [Local Amt]) "
                    "- ([Local Amt] - [Local Amt] * 2)")
    next(c for c in doc["cubes"] if c["name"] == "Finance")["rules"] = rules
    account = next(d for d in doc["dimensions"] if d["name"] == "Account")
    account.setdefault("subsets", {})["FX Accounts"] = {"hierarchy": {"below": "FX Translated", "leaves": True}}
    (model_dir / "model.json").write_text(json.dumps(doc))
    model, _ = load_model_dir(model_dir)
    cell = {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD"}
    calls = [("describe_model", {}),
             ("explain_cell", {"cube": "Finance", "cell": {**cell, "Account": "Services", "Measure": "Reporting Amt"}}),
             ("explain_cell", {"cube": "Finance", "cell": {**cell, "Account": "Allocated Overhead", "Measure": "Reporting Amt"}}),
             ("explain_cell", {"cube": "Finance", "cell": {**cell, "Account": "Margin %", "Measure": "Reporting Amt"}}),
             ("explain_cell", {"cube": "Finance", "cell": {**cell, "Account": "Services", "Measure": "Reporting Amt"}}),
             ("explain_cell", {"cube": "Finance", "cell": {**cell, "Account": "Services", "Department": "Sales Dept", "Measure": "Reporting Amt"}})]
    calls += make_calls(model, random.Random(7), 300)
    check_parity(binary, model_dir, calls)


@pytest.mark.parametrize("graph", [False, True])
def test_constant_terms_match_reference(binary, tmp_path, graph):
    """Leaf rules with constant terms ([Local Amt] * FX![Rate] - 1, min(..., 350) + 3 * 2, a
    product with a constant in one factor, a float rule plus 1) exist where their same-cube
    references are non-empty; rules with no same-cube reference calculate no leaf cells. Direct
    reads, totals above them, slices, explain_cell and drill_through agree, in a sandbox after
    writes that create and remove such cells too."""
    model_dir = hand_built_model_dir(tmp_path / "m", graph=graph, constant_terms=True)
    model, _ = load_model_dir(model_dir)
    base = {"Scenario": "Actual", "Time": "Jan"}

    def rep(entity, account, dept="All Departments", ccy="All Currencies", measure="Reporting Amt", **kw):
        return {**base, "Entity": entity, "Account": account, "Department": dept, "Currency": ccy, "Measure": measure, **kw}

    leaves = [rep("AU01", a, d, "AUD") for a in ["Services", "Materials", "Sales", "Salaries", "Margin %"] for d in ["Sales Dept", "Ops", "Corporate"]]
    leaves += [rep("NZ01", a, d, "NZD") for a in ["Sales", "Materials"] for d in ["Sales Dept", "Ops"]]
    leaves += [rep("AU01", "Shared Services Pool", "Ops", "AUD", "Local Amt"), rep("AU01", "Margin %", "Ops", "AUD", "Local Amt")]
    totals = [rep(e, a, d) for e in ["Group", "AU01"] for a in ["Services", "Salaries", "Revenue", "EBITDA", "Margin %"]
              for d in ["All Departments", "Back Office"]]
    totals += [rep("Group", "EBITDA", Time="FY"), rep("Group", "Shared Services Pool", measure="Local Amt")]
    slice_au = {"Entity": "AU01", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Reporting Amt"}
    reads = [("read_cells", {"cube": "Finance", "cells": leaves}), ("read_cells", {"cube": "Finance", "cells": totals}),
             ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA", "leaves": True},
                             "columns": {"dimension": "Department", "parent": "All Departments"}, "filter": slice_au, "include_empty": True}),
             ("read_slice", {"cube": "Finance", "rows": {"dimension": "Department", "parent": "All Departments"},
                             "filter": {**slice_au, "Account": "Services"}, "include_empty": True})]
    reads += [("explain_cell", {"cube": "Finance", "cell": c}) for c in leaves[:15:2] + totals[:6]]
    reads += [("drill_through", {"cube": "Finance", "cell": c}) for c in totals[:4]]
    local = lambda account, dept: {"cell": rep("AU01", account, dept, "AUD", "Local Amt"), "value": None}  # noqa: E731
    writes = [
        [{**local("Services", "Sales Dept"), "value": "50.00"}, {**local("Salaries", "Corporate"), "value": "10.00"}],
        [local("Headcount", "Corporate"), local("Services", "Ops")],
        [{**local("Headcount", "Corporate"), "value": "4"}, {**local("Sales", "Ops"), "value": "-2.00"}, local("Materials", "Ops")],
    ]
    calls = [("describe_model", {})] + reads + [("create_sandbox", {})]
    for cells in writes:
        calls.append(("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": cells}))
        calls += [(tool, {**args, "sandbox": "sb1"}) for tool, args in reads]
    calls += [("write_cells", {"sandbox": "sb1", "cube": "FX", "cells": [{"cell": {"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}, "value": "0.8"}]})]
    calls += [(tool, {**args, "sandbox": "sb1"}) for tool, args in reads[:3]]
    # A total written with a spread: the leaves it creates are inputs, and rules follow them.
    calls += [("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": rep("AU01", "Revenue", ccy="AUD", measure="Local Amt"),
                                                                              "value": "3000.00"}], "spread": "equal"}),
              ("commit_sandbox", {"sandbox": "sb1"})] + reads
    calls += make_calls(model, random.Random(41 + graph), 300)
    check_parity(binary, model_dir, calls)
