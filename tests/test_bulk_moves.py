# SPDX-License-Identifier: AGPL-3.0-only
"""Runs of moves applied in one pass (structure.apply_all) give exactly the document that
applying them one by one gives (structure.apply_to_document), with the same "was" for each."""

from __future__ import annotations

import copy
import random

import pytest

from niisa_ref import structure
from niisa_ref.structure import apply_all, apply_to_document


def tree_doc(rng, n, cons_share=0.0, extra_hierarchy=False, cons_object=False):
    """A dimension of n elements in an outline (some totals' children in consolidations), with
    leaf totals waiting for children (as a load adds new totals before moving into them)."""
    names = [f"E{i}" for i in range(n)]
    lines, totals = ["All"], ["All"]
    depth_of = {"All": 0}
    cons = {}
    for i, name in enumerate(names):
        parent = rng.choice(totals)
        if parent != "All" and rng.random() < cons_share:
            cons.setdefault(parent, []).append(name if rng.random() < 0.7 else [name, rng.choice([-1, 0, "0.5"])])
            continue
        prefix = rng.choice(["", "", "", "-", "~", "*0.5 "])
        at = len(lines)
        # insert after the parent's subtree
        pi = next(j for j, l in enumerate(lines) if structure.outline_name(l) == parent)
        d = structure.outline_depth(lines[pi])
        at = pi + 1
        while at < len(lines) and structure.outline_depth(lines[at]) > d:
            at += 1
        lines.insert(at, "  " * (d + 1) + prefix + name)
        depth_of[name] = d + 1
        if rng.random() < 0.3:
            totals.append(name)
    groups = [f"G{g}" for g in range(rng.randint(1, 5))]
    for g in groups:  # leaf totals under All
        lines.insert(1, "  " + g)
    dim = {"name": "D", "hierarchies": {"H": lines}}
    if extra_hierarchy:
        dim["hierarchies"]["Other"] = ["Top", "  X1", "  X2"]
    if cons and cons_object:  # the other form a document may give: {child: weight}
        cons = {p: {(k if isinstance(k, str) else k[0]): (1 if isinstance(k, str) else k[1]) for k in kids} for p, kids in cons.items()}
    if cons:
        dim["consolidations"] = cons
    return {"format": 1, "name": "m", "dimensions": [dim], "cubes": []}, names, groups


def parents_of(doc):
    """Each element's parents, as the outline and consolidations list them."""
    out = {}
    dim = doc["dimensions"][0]
    for outline in dim.get("hierarchies", {}).values():
        stack = []
        for line in outline:
            d, name = structure.outline_depth(line), structure.outline_name(line)
            while stack and stack[-1][0] >= d:
                stack.pop()
            if stack:
                out.setdefault(name, []).append(stack[-1][1])
            stack.append((d, name))
    for p, kids in (dim.get("consolidations") or {}).items():
        for c in (kids if isinstance(kids, list) else list(kids)):
            out.setdefault(c if isinstance(c, str) else c[0], []).append(p)
    return out


def moves(rng, doc, names, groups, k):
    """k moves a load might make: an element from one of its parents to a group or another total."""
    ops = []
    for _ in range(k):
        el = rng.choice(names)
        cur = parents_of_live(doc, ops, el)
        if not cur:
            continue
        frm = rng.choice(cur)
        to = rng.choice(groups + ["All"] + [n for n in rng.sample(names, 3)])
        if to == el or to == frm:
            continue
        op = {"op": "move_element", "dimension": "D", "element": el, "from": frm, "to": to,
              "weight": rng.choice([None, None, 1, -1, "0.5"]), "before": rng.choice([None, None, rng.choice(names)])}
        if rng.random() < 0.1:
            op["from"] = None  # to only: a further parent
        ops.append(op)
    return ops


def parents_of_live(doc, ops, el):
    d = copy.deepcopy(doc)
    for o in ops:
        try:
            apply_to_document(d, o)
        except ValueError:
            pass
    return parents_of(d).get(el, [])


def one_by_one(doc, ops):
    d = copy.deepcopy(doc)
    was = []
    for o in ops:
        was.append(apply_to_document(d, o))
    return d, was


@pytest.mark.parametrize("seed", sorted(set(range(200)) | {140}))  # 140: a move under its own descendant
def test_one_pass_is_one_by_one(seed):
    rng = random.Random(seed)
    doc, names, groups = tree_doc(rng, rng.randint(5, 40), cons_share=rng.choice([0, 0, 0.3]), extra_hierarchy=rng.random() < 0.3, cons_object=seed % 3 == 1)
    ops = moves(rng, doc, names, groups, rng.randint(8, 30))
    try:
        want, want_was = one_by_one(doc, ops)
    except ValueError:
        pytest.skip("a move one by one refuses (an element under itself)")
    got = copy.deepcopy(doc)
    got_was = apply_all(got, ops)
    assert got == want and got_was == want_was


def test_the_run_is_done_in_one_pass(monkeypatch):
    """A run a load makes (new groups, then every element moved into one) is done in one pass, not
    one by one."""
    rng = random.Random(7)
    doc, names, groups = tree_doc(rng, 30)
    ops = [{"op": "move_element", "dimension": "D", "element": n, "from": parents_of(doc)[n][0], "to": groups[i % len(groups)],
            "weight": None, "before": None} for i, n in enumerate(names)]
    calls = []
    real = structure.apply_to_document
    monkeypatch.setattr(structure, "apply_to_document", lambda d, o: calls.append(o) or real(d, o))
    want, _ = one_by_one(doc, ops)
    calls.clear()
    got = copy.deepcopy(doc)
    apply_all(got, ops)
    assert got == want and calls == []


# ----- both engines, through load_dimension ------------------------------------------------------

from test_rust_engine import binary  # noqa: E402,F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir  # noqa: E402


def region_calls(n=40, groups=4, extra=None):
    places = [f"P{i:02d}" for i in range(n)]
    sb, sb2 = {"sandbox": "build"}, {"sandbox": "level"}
    rows = [{"element": "World", "parent": ""}] + [{"element": p, "parent": "World", **({"weight": "-1"} if i % 7 == 3 else {})} for i, p in enumerate(places)]
    level = [{"element": f"Zone {g}", "parent": "World"} for g in range(groups)] + \
            [{"element": p, "parent": f"Zone {i % groups}", **({"weight": "0.5"} if i % 5 == 1 else {})} for i, p in enumerate(places)]
    cells = [{"cell": {"Region": p, "Measure": "Local Amt"}, "value": str(i + 1)} for i, p in enumerate(places)]
    total = lambda s=None: ("read_slice", {"cube": "By Region", "rows": {"dimension": "Region", "elements": ["World"] + [f"Zone {g}" for g in range(groups)]},  # noqa: E731
                                           "filter": {"Measure": "Local Amt"}, **({"sandbox": s} if s else {})})
    calls = [
        ("create_sandbox", {"name": "build"}),
        ("load_dimension", {**sb, "dimension": "Region", "rows": rows}),
        ("add_cube", {**sb, "cube": {"name": "By Region", "dimensions": ["Region", "Measure"]}}),
        ("commit_sandbox", sb),
        ("write_cells", {"cube": "By Region", "cells": cells}),
        ("load_dimension", {"dimension": "Region", "rows": level, "dry_run": True}),
        ("create_sandbox", {"name": "level"}),
        ("load_dimension", {**sb2, "dimension": "Region", "rows": level, "move": True}),
        ("describe_model", {**sb2, "dimension": "Region"}), total("sb2"), ("diff_sandbox", sb2),
        ("commit_sandbox", sb2), total(), ("describe_model", {"document": True}),
        ("explain_cell", {"cube": "By Region", "cell": {"Region": "Zone 1", "Measure": "Local Amt"}}),
        ("load_dimension", {"dimension": "Region", "rows": level, "move": True, "dry_run": True}),  # nothing left to move
        ("create_sandbox", {"revert_version": 3, "name": "back"}), ("commit_sandbox", {"sandbox": "back"}),  # back as it was
        total(), ("describe_model", {"dimension": "Region"}), ("describe_model", {"document": True}),
    ]
    return calls + (extra or [])


def test_inserting_a_level_matches_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), region_calls(), guard=False)


def test_moves_into_a_committed_leaf_and_a_loop_are_refused_alike(binary, tmp_path):  # noqa: F811
    places = [f"P{i:02d}" for i in range(12)]
    loop = [{"element": "Ring", "parent": "World"}, {"element": "World", "parent": "Ring"}] + [{"element": p, "parent": "Ring"} for p in places]
    into_leaf = [{"element": p, "parent": "P11"} for p in places[:11]]
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), region_calls(12, 2, extra=[
        ("load_dimension", {"dimension": "Region", "rows": into_leaf, "move": True}),
        ("load_dimension", {"dimension": "Region", "rows": loop, "move": True}),
        ("describe_model", {"dimension": "Region"})]), guard=False)


def test_inserting_a_level_over_many_elements_is_quick(binary, tmp_path):  # noqa: F811
    """20,000 elements moved under 10 new totals: seconds (one by one it took minutes)."""
    import json as _json
    import time
    n = 20000
    places = [f"P{i:05d}" for i in range(n)]
    rows = [{"element": "World", "parent": ""}] + [{"element": p, "parent": "World"} for p in places]
    level = [{"element": f"Zone {g}", "parent": "World"} for g in range(10)] + [{"element": p, "parent": f"Zone {i % 10}"} for i, p in enumerate(places)]
    d = hand_built_model_dir(tmp_path / "m")
    from test_rust_server import export_dir, RustServer
    rust = RustServer(binary, export_dir(d))
    try:
        def call(tool, **a):
            r = rust.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": a}})["result"]
            assert not r["isError"], r
            return _json.loads(r["content"][0]["text"])
        call("load_dimension", dimension="Region", rows=rows)
        t = time.time()
        out = call("load_dimension", dimension="Region", rows=level, move=True)
        took = time.time() - t
        assert out["moved"] == n and took < 20, (out, took)
        assert call("search_elements", dimension="Region", query="P00013")["matches"][0]["parents"] == ["Zone 3"]
    finally:
        rust.close()


def test_rust_one_pass_is_one_by_one(binary):  # noqa: F811
    """The same random documents and runs of moves in the Rust engine: its one pass, and its one by
    one, give exactly what the reference gives one by one."""
    import json as _json
    import subprocess
    cases, want = [], []
    for seed in range(400):
        rng = random.Random(seed)
        doc, names, groups = tree_doc(rng, rng.randint(5, 40), cons_share=rng.choice([0, 0, 0.3]), extra_hierarchy=rng.random() < 0.3, cons_object=seed % 3 == 1)
        ops = moves(rng, doc, names, groups, rng.randint(8, 30))
        try:
            d, was = one_by_one(doc, ops)
        except ValueError:
            continue
        cases.append((doc, ops))
        want.append(_json.loads(_json.dumps({"doc": d, "was": was})))
    lines = "".join(_json.dumps({"doc": doc, "ops": ops, "one_by_one": by}) + "\n" for doc, ops in cases for by in (False, True))
    out = subprocess.run([str(binary), "apply-ops"], input=lines, capture_output=True, text=True, timeout=120, check=True).stdout.splitlines()
    got = [_json.loads(x) for x in out]
    assert len(got) == 2 * len(cases) and len(cases) > 300
    for i, w in enumerate(want):
        assert got[2 * i] == w, f"one pass, case {i}"
        assert got[2 * i + 1] == w, f"one by one, case {i}"
