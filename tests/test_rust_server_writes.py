# SPDX-License-Identifier: AGPL-3.0-only
"""Parity tests for writing: sandboxes, write_cells, diff, refresh, validate, commit, discard and
revert on the Rust MCP server against the Python reference server, call for call.

The script is chosen as it runs: each call is picked from the state the reference reports (open
sandboxes, committed versions), sent to both servers, and the two responses must match exactly,
including the order of every list.
"""

import json
import random

import pytest

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from niisa_ref.generator import generate
from test_rust_engine import SLOW, binary  # noqa: F401 (binary is a fixture)
from test_rust_server import add_random_subsets, RustServer, grid_path, hand_built_model_dir, py_handle, same, typo  # noqa: F401 (grid_path is a fixture)


def body_of(response):
    content = response.get("result", {}).get("content")
    return json.loads(content[0]["text"]) if content else None


class Script:
    """Picks calls from the reference's state."""

    def __init__(self, model, data, rng):
        self.model, self.rng = model, rng
        self.open = []
        self.version = 0
        self.undos = set()  # versions that undid another: not undone again (refused, Dec 5)
        self.reverting = {}  # open sandbox -> the version it undoes
        self.op_ids = []
        self.written = []  # (cube, cell, sandbox) of every successful write item, to explain later
        self.spread = []  # (cube, cell, sandbox) of every total spread
        self.inputs = {name: sorted(data.get(name, {})) for name in model.cubes}
        # Leaf cells of text type near the inputs (the Comment account beside each input).
        self.text_cells = {}
        for name, cube in model.cubes.items():
            cells = set()
            for p, d in enumerate(cube.dims):
                for t in (e.id for e in d.elements if e.numeric_type is not None and e.numeric_type.kind == "text"):
                    cells |= {k[:p] + (t,) + k[p + 1:] for k in self.inputs[name]}
            if cells:
                self.text_cells[name] = sorted(cells)

    def names(self, cube, coord):
        names = dict(cube.names(coord))
        # Now and then name an element by a committed alias (the reference's model holds the
        # current ones), so alias resolution after each commit is compared too.
        for d, e in zip(cube.dims, coord):
            aliases = getattr(d, "alias_values", {}).get(e)
            if aliases and self.rng.random() < 0.3:
                names[d.name] = self.rng.choice(sorted(aliases.values()))
        return names

    def leaf_cell(self, cube):
        rng = self.rng
        if self.inputs[cube.name] and rng.random() < 0.75:
            coord = rng.choice(self.inputs[cube.name])
        else:
            coord = tuple(rng.choice(d.leaf_ids) for d in cube.dims)
        return coord

    def total_of(self, cube, base):
        p = self.rng.choice([i for i, (d, e) in enumerate(zip(cube.dims, base)) if d.ancestor_weights(e)])
        return tuple(self.rng.choice(sorted(d.ancestor_weights(e))) if i == p else e for i, (d, e) in enumerate(zip(cube.dims, base)))

    def total_cell(self, cube):
        """A total above an input, each dimension rolled up to a random ancestor (or kept)."""
        rng = self.rng
        base = self.leaf_cell(cube)
        coord = tuple(rng.choice(sorted(d.ancestor_weights(e))) if rng.random() < 0.4 else e for d, e in zip(cube.dims, base))
        if coord == base:
            p = rng.randrange(len(coord))
            coord = tuple(rng.choice(sorted(d.ancestor_weights(e))) if i == p else e for i, (d, e) in enumerate(zip(cube.dims, base)))
        return coord

    def value(self, cube, coord, mode):
        rng = self.rng
        if cube.kind == "attribute" and cube.dims[0].attribute_defs[cube.dims[1].elements[coord[1]].name][0] == "alias":
            # A small pool, so clashes with names and other elements' aliases, swaps and clears happen.
            return rng.choice(["E01", "E02", "GRP", "GRP2", "X1", "x1", "NZ01", "", "E9"])
        if cube.cell_type(coord).kind == "text":
            return rng.choice(["Approved", "Approved", "needs, review", 'quote "here"', "two\nlines", "", " ", "Ünï ✓",
                               5, 12.5, None, "x" * 65_537, "é" * 32_768])
        scale = cube.cell_type(coord).scale
        roll = rng.random()
        if mode == "scale":
            return rng.choice(["0.97", "1.1", "2", "0.5", "1.000001", 3, "abc", "0"])
        if roll < 0.04:
            return ""
        if roll < 0.08:
            return "0"
        if roll < 0.12:
            return rng.choice([5, 100, 12.5, -3])
        if roll < 0.15:
            return f"{rng.randint(1, 999)}.{'7' * (scale + 1)}"  # too many decimals
        if roll < 0.16:
            return "1e2"
        digits = rng.randint(-10**6, 10**7)
        if mode == "add":
            digits //= 10
        s = f"{abs(digits) // 10**scale}" + (f".{abs(digits) % 10**scale:0{scale}d}" if scale else "")
        return ("-" if digits < 0 else "") + s

    def sandbox_arg(self):
        rng = self.rng
        if self.open and rng.random() < 0.9:
            return rng.choice(self.open)
        return rng.choice(["sb999", "nope", ""])

    def write_call(self):
        rng = self.rng
        attribute = [c for c in self.model.cubes.values() if c.kind == "attribute"]
        if attribute and rng.random() < 0.25:
            cube = rng.choice(attribute)
            items = [{"cell": {cube.dims[0].name: rng.choice(cube.dims[0].elements).name,
                               cube.dims[1].name: rng.choice(cube.dims[1].elements).name}} for _ in range(rng.choice([1, 1, 2, 3]))]
            for item in items:
                item["value"] = self.value(cube, cube.coord(item["cell"]), "set")
            args = {"cube": cube.name, "cells": items}
            if rng.random() < 0.15:
                args["mode"] = rng.choice(["add", "scale"])
            if rng.random() < 0.85:
                args["sandbox"] = self.sandbox_arg()
            return "write_cells", args
        cube = self.model.cube("Finance") if rng.random() < 0.85 else rng.choice([c for c in self.model.cubes.values() if c.kind == "model"])
        mode = rng.choice(["set"] * 5 + ["add", "add", "scale", "bogus"])
        items, spread, shape_from = [], None, None
        for _ in range(rng.choice([1, 1, 1, 2, 3])):
            if rng.random() < 0.45:
                coord = self.total_cell(cube)
                spread = rng.choice(["proportional"] * 4 + ["equal", "repeat", "last_pattern", None, "bogus"])
                if spread == "proportional" and rng.random() < 0.3:
                    d = rng.choice(cube.dims)
                    e = coord[cube.dims.index(d)]
                    peers = [x.id for x in d.elements if bool(x.children) == bool(d.elements[e].children)]
                    shape_from = {d.name: d.elements[rng.choice(peers)].name}
            elif self.text_cells.get(cube.name) and rng.random() < 0.25:
                coord = rng.choice(self.text_cells[cube.name])
                if rng.random() < 0.15:  # a text total: refused
                    coord = self.total_of(cube, coord)
            else:
                coord = self.leaf_cell(cube)
            items.append({"cell": self.names(cube, coord), "value": self.value(cube, coord, mode)})
        args = {"cube": cube.name, "cells": items}
        if mode != "set" or rng.random() < 0.1:
            args["mode"] = mode
        if spread is not None or rng.random() < 0.05:
            args["spread"] = spread
        if shape_from:
            args["shape_from"] = shape_from
        if rng.random() < 0.3:
            if self.op_ids and rng.random() < 0.4:
                args["op_id"] = rng.choice(self.op_ids)
            else:
                args["op_id"] = f"op{len(self.op_ids)}"
                self.op_ids.append(args["op_id"])
        if rng.random() < 0.85:
            args["sandbox"] = self.sandbox_arg()
        return "write_cells", args

    def slice_call(self):
        """read_slice in a sandbox: rows of Account children (weights of -1 under margins and
        EBITDA) against another dimension, filtered to a region the script writes to."""
        rng = self.rng
        cube = self.model.cube("Finance")
        acc = cube.dims[cube.dim_index("Account")]
        parents = [e.name for e in acc.elements if e.children]
        other = rng.choice([d for d in cube.dims if d.name != "Account" and any(e.children for e in d.elements)])
        args = {"cube": cube.name, "rows": {"dimension": "Account", "parent": rng.choice(parents)}}
        if rng.random() < 0.3:
            args["rows"]["leaves"] = True
        if rng.random() < 0.5:  # by subset: data stages read cells the script writes, so answers move
            args["rows"] = {"dimension": "Account", "subset": rng.choice(list(acc.subsets))}
        if rng.random() < 0.7:
            args["columns"] = {"dimension": other.name, "parent": rng.choice([e.name for e in other.elements if e.children])}
        cell = self.names(cube, self.leaf_cell(cube))
        args["filter"] = {k: v for k, v in cell.items() if k not in {"Account", other.name} and rng.random() < 0.6}
        for d in cube.dims:  # dimensions with no single top element must be named
            if d.name not in args["filter"] and d.name != "Account" and d.name != other.name and len([e for e in d.elements if not e.parents]) > 1:
                args["filter"][d.name] = cell[d.name]
        if "columns" not in args and rng.random() < 0.3:
            args["compare_with"] = {other.name: rng.choice([e.name for e in other.elements])}
        if self.open and rng.random() < 0.8:
            args["sandbox"] = rng.choice(self.open)
        return "read_slice", args

    def read_call(self):
        rng = self.rng
        cube = self.model.cube("Finance")
        coords = [self.total_cell(cube) if rng.random() < 0.5 else self.leaf_cell(cube) for _ in range(rng.choice([1, 3]))]
        args = {"cube": cube.name, "cells": [self.names(cube, c) for c in coords]}
        if self.open and rng.random() < 0.7:
            args["sandbox"] = rng.choice(self.open)
        return "read_cells", args

    def explain_call(self):
        """explain_cell or drill_through, mostly on cells written or spread before (history, last_spread)."""
        rng = self.rng
        sandbox = rng.choice(self.open) if self.open and rng.random() < 0.6 else None
        if self.spread and rng.random() < 0.4:
            cube_name, cell, where = rng.choice(self.spread)
            if where in self.open and rng.random() < 0.8 or where is None and rng.random() < 0.5:
                sandbox = where
        elif self.written and rng.random() < 0.6:
            cube_name, cell, where = rng.choice(self.written)
            if where in self.open and rng.random() < 0.8 or where is None and rng.random() < 0.5:
                sandbox = where
        else:
            cube = self.model.cube("Finance")
            cube_name = cube.name
            cell = self.names(cube, self.total_cell(cube) if rng.random() < 0.5 else self.leaf_cell(cube))
        if self.text_cells.get(cube_name) and rng.random() < 0.15:
            cell = self.names(self.model.cube(cube_name), rng.choice(self.text_cells[cube_name]))
        elif rng.random() < 0.4:
            # A neighbour: often a rule cell (a margin, a ratio) whose inputs this sandbox changed.
            cube = self.model.cube(cube_name)
            if cube.rules and rng.random() < 0.8:
                cell = self.rule_neighbour(cube_name, cell)
            else:
                d = rng.choice(cube.dims)
                cell = {**cell, d.name: rng.choice(d.elements).name}
        tool = "explain_cell" if rng.random() < 0.7 else "drill_through"
        args = {"cube": cube_name, "cell": cell}
        if sandbox:
            args["sandbox"] = sandbox
        if tool == "drill_through" and rng.random() < 0.4:
            args["limit"] = rng.choice([1, 5, 300])
        return tool, args

    def rule_neighbour(self, cube_name, cell):
        cube = self.model.cube(cube_name)
        rule = self.rng.choice(cube.rules)
        return {**cell, **{cube.dims[p].name: cube.dims[p].elements[self.rng.choice(sorted(ids))].name
                           for p, ids in rule.target_sets.items()}}

    def sweep(self):
        """Closing calls that explain recent writes where they live: uncommitted ones in their
        sandbox, committed ones (history, committed patterns) in the base, rule cells beside them.
        A generator: each call is answered (and observed) before the next is made."""
        if not any(w in self.open for _, _, w in self.written[-30:] if w):
            # Since commit refreshes other sandboxes itself (8a.5c), a run can end with no open
            # sandbox holding writes; open one and write in it, so uncommitted history is explained.
            yield ("create_sandbox", {})
            if self.open:
                cube = self.model.cube("Finance")
                cells = [{"cell": self.names(cube, self.leaf_cell(cube)), "value": str(self.rng.randint(1, 999))} for _ in range(2)]
                yield ("write_cells", {"sandbox": self.open[-1], "cube": "Finance", "cells": cells})
        calls = []
        for kind, items in [("written", self.written[-30:]), ("spread", self.spread[-30:])]:
            for cube_name, cell, where in items:
                if where is not None and where not in self.open:
                    continue
                base = {"cube": cube_name, **({"sandbox": where} if where else {})}
                calls.append(("explain_cell", {**base, "cell": cell}))
                if self.model.cube(cube_name).rules:
                    calls.append(("explain_cell", {**base, "cell": self.rule_neighbour(cube_name, cell)}))
                if kind == "spread":
                    calls.append(("drill_through", {**base, "cell": cell, "limit": 5}))
        yield from calls

    def next(self):
        rng = self.rng
        roll = rng.random()
        if roll < 0.1 or not self.open and roll < 0.3:
            args = {}
            r = rng.random()
            if r < 0.2:
                args["name"] = "plan"
            elif r < 0.35 and self.open:
                args["from_sandbox"] = rng.choice(self.open + ["nope"])
            elif r < 0.55:
                args["revert_version"] = rng.randint(0, self.version + 1)
                while args["revert_version"] in self.undos:
                    args["revert_version"] -= 1
            elif r < 0.58 and self.open:
                args = {"from_sandbox": self.open[0], "revert_version": 1}
            return "create_sandbox", args
        if roll < 0.55:
            return self.write_call()
        if roll < 0.59:
            return self.read_call()
        if roll < 0.66:
            return self.slice_call()
        if roll < 0.78:
            return self.explain_call()
        if roll < 0.84:
            args = {"sandbox": self.sandbox_arg()}
            if len(self.open) > 1 and rng.random() < 0.3:
                args["against"] = rng.choice(self.open)
            if rng.random() < 0.3:
                cube = self.model.cube("Finance")
                args["cells"] = [self.names(cube, self.total_cell(cube)) for _ in range(2)]
                if rng.random() < 0.9:
                    args["cube"] = cube.name
            if rng.random() < 0.2:
                args["limit"] = rng.choice([1, 3, 500])
            return "diff_sandbox", args
        tool = rng.choice(["refresh_sandbox", "validate_sandbox", "commit_sandbox", "commit_sandbox", "commit_sandbox", "discard_sandbox"])
        return tool, {"sandbox": self.sandbox_arg()}

    def observe(self, tool, args, body):
        if body is None or "error" in body:
            return
        if tool == "create_sandbox":
            self.open.append(body["sandbox"])
            if args.get("revert_version") is not None:
                self.reverting[body["sandbox"]] = args["revert_version"]
        elif tool == "commit_sandbox":
            self.open.remove(body["committed"])
            if body["committed"] in self.reverting:
                self.undos.add(body["version"])
            # Its cells now have committed history (and spreads a committed pattern) in the base.
            self.written = [(cu, ce, None if w == body["committed"] else w) for cu, ce, w in self.written]
            self.spread = [(cu, ce, None if w == body["committed"] else w) for cu, ce, w in self.spread]
            self.version = body["version"]
        elif tool == "discard_sandbox":
            self.open.remove(body["discarded"])
        if tool == "write_cells":
            self.spread += [(args["cube"], dict(e["cell"]), args.get("sandbox")) for e in body.get("spreads", [])]
            self.written += [(args["cube"], item["cell"], args.get("sandbox")) for item in args["cells"]]
        if tool == "write_cells" and "committed_version" in body and not body.get("replayed"):
            # A replayed op_id answers with the original write's version, not the current one.
            self.version = body["committed_version"]


def set_spread_limit(model_dir, limit):
    """Give the model a max_new_spread_cells setting (None leaves the default, 1000)."""
    if limit is None:
        return
    path = model_dir / "model.json"
    doc = json.loads(path.read_text())
    doc["settings"] = {"max_new_spread_cells": limit}
    path.write_text(json.dumps(doc))


def run_script(binary, model_dir, seed, calls, limit="random"):
    set_spread_limit(model_dir, random.Random(seed).choice([None, None, 0, 2, 5, 25]) if limit == "random" else limit)
    model, data = load_model_dir(model_dir)
    engine_dir = export_dir(model_dir)
    py = mcp_server.Server(Api(model, data))
    rust = RustServer(binary, engine_dir)
    script = Script(model, data, random.Random(seed))
    counts = {}
    try:
        planned = iter(script.next, None)
        for i in range(calls + 1000):
            if i == calls:
                planned = iter(script.sweep())
            tool, args = next(planned, (None, None))
            if tool is None:
                break
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py, message), rust.handle(message)
            try:
                if "result" in expected and "result" in got:
                    assert expected["result"]["isError"] == got["result"]["isError"], (expected, got)
                    same(body_of(expected), body_of(got))
                else:
                    same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {json.dumps(args)}\n{exc}") from None
            body = body_of(expected)
            ok = body is not None and "error" not in body
            counts[(tool, ok)] = counts.get((tool, ok), 0) + 1
            if tool == "write_cells" and ok and any(isinstance(c.get("value"), str) and c.get("type") == "text" for c in body.get("cells", [])):
                counts["text_writes"] = counts.get("text_writes", 0) + 1
            if any(v in json.dumps(args) for v in ('"E01"', '"E02"', '"GRP"', '"GRP2"', '"X1"', '"E9"')) and tool != "write_cells":
                counts["alias_names"] = counts.get("alias_names", 0) + 1
            if tool == "read_slice" and ok and "subset" in args["rows"]:
                counts["subset_reads"] = counts.get("subset_reads", 0) + 1
            if tool == "write_cells" and ok and args["cube"].startswith("#_"):
                counts["attribute_writes"] = counts.get("attribute_writes", 0) + 1
            if tool == "write_cells" and not ok and args["cube"].startswith("#_") and "Alias" in json.dumps(body):
                counts["alias_clashes"] = counts.get("alias_clashes", 0) + 1
            if tool == "write_cells" and ok and body.get("spreads"):
                counts["spreads"] = counts.get("spreads", 0) + 1
                if any(e.get("method", body.get("spreads_same", {}).get("method")) == "repeat" for e in body["spreads"]):
                    counts["repeat_spreads"] = counts.get("repeat_spreads", 0) + 1
                if any(e["new_cells"] for e in body["spreads"]):
                    counts["filled_empty"] = counts.get("filled_empty", 0) + 1
            if tool == "write_cells" and args.get("spread") == "repeat":
                counts["repeat_calls"] = counts.get("repeat_calls", 0) + 1
            if tool == "write_cells" and not ok and "max_new_spread_cells" in json.dumps(body):
                counts["limit_refusals"] = counts.get("limit_refusals", 0) + 1
            if tool == "explain_cell" and ok and args.get("sandbox") and body.get("source") == "rule":
                counts["sandbox_rule"] = counts.get("sandbox_rule", 0) + 1
            if tool == "explain_cell" and ok:
                for key in ["last_spread", "history"]:
                    if body.get(key):
                        counts[key] = counts.get(key, 0) + 1
                if any(not h.get("committed", True) for h in body.get("history", [])):
                    counts["uncommitted"] = counts.get("uncommitted", 0) + 1
            script.observe(tool, args, body)
    finally:
        rust.close()
    return counts


def check_counts(counts):
    # Guard against a vacuous pass: every tool succeeded at least once, and spreads ran.
    for tool in ["create_sandbox", "write_cells", "diff_sandbox", "refresh_sandbox", "validate_sandbox", "commit_sandbox", "discard_sandbox",
                 "explain_cell", "drill_through", "read_slice"]:
        assert counts.get((tool, True), 0) > 0, (tool, counts)
    assert counts.get("spreads", 0) >= 10, counts
    assert counts.get("subset_reads", 0) >= 10, counts
    for key in ["last_spread", "history", "sandbox_rule"]:
        assert counts.get(key, 0) >= 3, (key, counts)
    # Fewer sandboxes stay open to the end since commit refreshes them itself (8a.5c).
    assert counts.get("uncommitted", 0) >= 2, ("uncommitted", counts)


@pytest.mark.parametrize("seed,default_type,graph", [(11, None, False), (12, "fixed(3)", False), (13, "fixed(5)", False),
                                                    (14, "fixed(3)", True), (15, None, True)])
def test_writes_match_reference_on_hand_built_model(binary, tmp_path, seed, default_type, graph):
    counts = run_script(binary, hand_built_model_dir(tmp_path / "m", default_type, graph), seed, 600)
    check_counts(counts)


@pytest.mark.parametrize("seed,graph", [(26, False), (27, True), (28, False)])
def test_attribute_writes_match_reference(binary, tmp_path, seed, graph):
    """Attribute cubes: writes to leaves and totals, alias clashes refused on write and at commit,
    aliases resolving after commit, rules reading attributes re-computed."""
    counts = run_script(binary, hand_built_model_dir(tmp_path / "m", None, graph, attributes=True), seed, 600)
    check_counts(counts)
    assert counts.get("attribute_writes", 0) >= 10 and counts.get("alias_clashes", 0) >= 3, counts
    assert counts.get("alias_names", 0) >= 10, counts


@pytest.mark.parametrize("seed,graph", [(16, False), (17, True), (18, False)])
def test_text_writes_match_reference(binary, tmp_path, seed, graph):
    """Text cells: writes (strings, clears, numbers and over-long text refused), add and scale
    refused, text totals refused, diffs, commits, reverts, history and drill-through."""
    counts = run_script(binary, hand_built_model_dir(tmp_path / "m", None, graph, text=True), seed, 600)
    check_counts(counts)
    assert counts.get("text_writes", 0) >= 10, counts


@pytest.mark.parametrize("preset,cells,seed", [
    ("tiny", None, 21), ("tiny", None, 22),
    pytest.param("standard", 30_000, 23, marks=SLOW),
    pytest.param("deep_wide", 30_000, 24, marks=SLOW)])
def test_writes_match_reference(binary, tmp_path, preset, cells, seed):
    generate(preset, tmp_path / "m", cells=cells, seed=13)
    add_random_subsets(tmp_path / "m", seed)
    counts = run_script(binary, tmp_path / "m", seed, 400)
    check_counts(counts)


@pytest.mark.parametrize("seed,limit,graph", [(31, 3, False), (32, 0, True), (33, 12, False)])
def test_spread_safety_matches_reference(binary, tmp_path, seed, limit, graph):
    """A low max_new_spread_cells: spreads that would fill too many empty cells are refused,
    repeat writes the value into every leaf, and both engines agree on every count."""
    counts = run_script(binary, hand_built_model_dir(tmp_path / "m", None, graph), seed, 600, limit=limit)
    check_counts(counts)
    assert counts.get("repeat_calls", 0) >= 10 and counts.get("limit_refusals", 0) >= 3, counts
    if limit:  # with a limit of 0 nearly every repeat is refused, as it should be
        assert counts.get("repeat_spreads", 0) >= 3 and counts.get("filled_empty", 0) >= 3, counts


@pytest.mark.parametrize("seed,graph", [(41, False), (42, True)])
def test_constant_term_writes_match_reference(binary, tmp_path, seed, graph):
    """Leaf rules with constant terms (conftest CONSTANT_RULES): random writes, spreads, diffs,
    commits and reads in sandboxes create and remove their cells the same way in both engines."""
    counts = run_script(binary, hand_built_model_dir(tmp_path / "m", None, graph, constant_terms=True), seed, 600)
    check_counts(counts)


def test_rule_result_on_a_rounding_tie_matches_reference(binary, tmp_path):
    """Exactly -23.55 / 6 = -3.925, halfway between two cents: the reference's 50-digit decimal
    steps (1/6 rounded up in the 50th digit) give -3.93, which Rust must match. Found by the
    random write script."""
    from test_rust_server import check_parity
    base = {"Entity": "AU01", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD"}
    target = {**base, "Account": "Allocated Overhead", "Department": "Ops", "Measure": "Reporting Amt"}
    calls = [("write_cells", {"cube": "FX", "cells": [{"cell": {"Currency": "AUD", "Time": "Jan", "FX Measure": "Rate"}, "value": "7.849223"}]}),
             ("write_cells", {"cube": "Finance", "cells": [{"cell": {**base, "Account": "Shared Services Pool", "Department": "Corporate",
                                                                    "Measure": "Local Amt"}, "value": -3}]}),
             ("read_cells", {"cube": "Finance", "cells": [target]}),
             ("explain_cell", {"cube": "Finance", "cell": target})]
    check_parity(binary, hand_built_model_dir(tmp_path / "m", None, True), calls, guard=False)


def test_empty_and_bad_values_spread_onto_totals_match_reference(binary, tmp_path):
    """An empty value on a total clears its inputs ('set') or changes nothing ('add'); a value
    that is not a finite number is a DataError. Both used to be internal errors."""
    from test_rust_server import check_parity
    revenue = {"Entity": "AU01", "Account": "Revenue", "Time": "Jan", "Currency": "AUD", "Measure": "Local Amt", "Scenario": "Actual",
               "Department": "All Departments"}
    calls = [("create_sandbox", {})]
    for v in ["", "  ", None, "abc", "NaN", "Infinity", "-inf", [1], True, "1,000", {"x": 1}]:
        for spread, mode in [("proportional", "set"), ("equal", "set"), ("proportional", "add")]:
            calls.append(("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": revenue, "value": v}], "spread": spread, "mode": mode}))
            calls.append(("read_slice", {"cube": "Finance", "sandbox": "sb1", "rows": {"dimension": "Account", "parent": "Revenue"},
                                         "filter": {k: x for k, x in revenue.items() if k != "Account"}, "include_empty": True}))
        calls.append(("write_cells", {"cube": "Finance", "cells": [{"cell": revenue, "value": v}], "spread": "proportional"}))  # direct
    # Zero proportionally onto an empty total does nothing and keeps the earlier pattern; with an
    # empty shape_from it still clears the total's own inputs.
    write = lambda v, spread, **kw: ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": revenue, "value": v}],  # noqa: E731
                                                    "spread": spread, **kw})
    calls += [write("300.00", "equal"), write("0", "proportional"), write("0.00", "proportional"), write(None, "proportional", mode="add"),
              write("300.00", "last_pattern"), write("", "proportional", shape_from={"Time": "Feb"}), write("0.01", "proportional"),
              write("300.00", "last_pattern")]
    calls.append(("diff_sandbox", {"sandbox": "sb1"}))
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), calls, guard=False)


def test_spreads_too_large_to_store_match_reference(binary, tmp_path):
    """A value that spreads into cells too large for their type is refused, and nothing is written."""
    from test_rust_server import check_parity
    revenue = {"Entity": "AU01", "Account": "Revenue", "Time": "Jan", "Currency": "AUD", "Measure": "Local Amt", "Scenario": "Actual",
               "Department": "All Departments"}
    calls = [("create_sandbox", {})]
    for v in ["1" + "0" * 16, "1" + "0" * 30, "-1" + "0" * 30]:
        for spread, mode in [("repeat", "set"), ("repeat", "add"), ("equal", "set"), ("equal", "add"), ("proportional", "set"), ("proportional", "scale")]:
            calls.append(("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": revenue, "value": v}], "spread": spread, "mode": mode}))
    calls += [("diff_sandbox", {"sandbox": "sb1"}),
              ("read_slice", {"cube": "Finance", "sandbox": "sb1", "rows": {"dimension": "Account", "parent": "Revenue"},
                              "filter": {k: x for k, x in revenue.items() if k != "Account"}, "include_empty": True})]
    d = hand_built_model_dir(tmp_path / "m")
    py = mcp_server.Server(Api(*load_model_dir(d)))
    refused = 0
    for i, (tool, args) in enumerate(calls, start=2):
        out = py_handle(py, {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        refused += "too large for its type" in json.dumps(out)
    assert refused >= 6, refused
    check_parity(binary, d, calls, guard=False)
