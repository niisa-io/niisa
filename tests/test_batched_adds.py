# SPDX-License-Identifier: AGPL-3.0-only
"""Batched adds (Nov 26): a load's new elements under many existing parents in one pass over each
outline and one rebuild, not one rebuild per parent (which grew with the square of the parents).
A run applied at once must give exactly what the operations give one by one: random documents
(outlines, several hierarchies, consolidations in both forms) and random runs of adds, in the
reference and in Rust; and loads under many parents match the reference and are quick."""

from __future__ import annotations

import copy
import json
import random
import subprocess
import time

import pytest

from niisa_ref import structure
from niisa_ref.structure import apply_all, apply_to_document
from test_bulk_moves import one_by_one, parents_of, tree_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)


def totals_of(doc):
    """Elements that are totals: with children in an outline or in consolidations."""
    return sorted({p for ps in parents_of(doc).values() for p in ps})


def adds(rng, doc, names, k):
    """k add_elements operations a load might make: new lines (some with children of their own,
    weight prefixes, and existing elements listed again by name) under existing elements: mostly
    totals, now and then a leaf (its new children go in consolidations)."""
    totals = totals_of(doc) or ["All"]
    leaves = [n for n in names if n not in totals]
    ops, n = [], 0
    for _ in range(k):
        under = rng.choice(leaves) if leaves and rng.random() < 0.1 else rng.choice(totals)
        lines = []
        for _ in range(rng.randint(1, 4)):
            n += 1
            lines.append(rng.choice(["", "", "-", "~", "*0.5 "]) + f"N{n}")
            for _ in range(rng.choice([0, 0, 0, 2])):
                n += 1
                lines.append("  " + rng.choice(["", "-"]) + f"N{n}")
            if rng.random() < 0.15:
                lines.append("  " + rng.choice(names))  # an existing element under the new total as well
        op = {"op": "add_elements", "dimension": "D", "under": under, "hierarchy": None, "elements": lines, "metadata": None, "after": None}
        if rng.random() < 0.1:
            op["metadata"] = {f"N{n}": {"description": f"about N{n}"}}
        ops.append(op)
    return ops


@pytest.mark.parametrize("seed", range(300))
def test_one_pass_is_one_by_one(seed):
    rng = random.Random(seed)
    doc, names, groups = tree_doc(rng, rng.randint(5, 40), cons_share=rng.choice([0, 0, 0.3]), extra_hierarchy=rng.random() < 0.3,
                                  cons_object=seed % 3 == 1)
    ops = adds(rng, doc, names, rng.randint(8, 30))
    want, _ = one_by_one(doc, ops)
    got = copy.deepcopy(doc)
    apply_all(got, ops)
    assert got == want


def test_the_run_is_done_in_one_pass(monkeypatch):
    rng = random.Random(5)
    doc, names, _ = tree_doc(rng, 30)
    ops = adds(rng, doc, names, 20)
    calls = []
    monkeypatch.setattr(structure, "_insert_under", lambda *a: calls.append(a))
    apply_all(copy.deepcopy(doc), ops)
    assert calls == []  # never one add at a time


def own_new_totals():
    """A run that adds a total, then adds under it: one by one finds it in the outline."""
    doc = {"format": 1, "name": "m", "dimensions": [{"name": "D", "hierarchies": {"H": ["All", "  A", "    a1"]}}], "cubes": []}
    ops = [{"op": "add_elements", "dimension": "D", "under": "A", "hierarchy": None, "elements": ["X", "  x1"], "metadata": None, "after": None}]
    ops += [{"op": "add_elements", "dimension": "D", "under": "X", "hierarchy": None, "elements": [f"x{i}"], "metadata": None, "after": None} for i in range(2, 10)]
    return doc, ops


def test_a_run_under_its_own_new_totals_goes_one_by_one():
    doc, ops = own_new_totals()
    want, _ = one_by_one(doc, ops)
    got = copy.deepcopy(doc)
    apply_all(got, ops)
    assert got == want and got["dimensions"][0]["hierarchies"]["H"][-1] == "      x9"


def test_rust_one_pass_is_one_by_one(binary):  # noqa: F811
    cases, want = [], []
    for seed in range(400):
        rng = random.Random(seed)
        doc, names, _ = tree_doc(rng, rng.randint(5, 40), cons_share=rng.choice([0, 0, 0.3]), extra_hierarchy=rng.random() < 0.3,
                                 cons_object=seed % 3 == 1)
        ops = adds(rng, doc, names, rng.randint(8, 30))
        d, was = one_by_one(doc, ops)
        cases.append((doc, ops))
        want.append(json.loads(json.dumps({"doc": d, "was": was})))
    doc, ops = own_new_totals()
    d, was = one_by_one(doc, ops)
    cases.append((doc, ops))
    want.append(json.loads(json.dumps({"doc": d, "was": was})))
    lines = "".join(json.dumps({"doc": doc, "ops": ops, "one_by_one": by}) + "\n" for doc, ops in cases for by in (False, True))
    out = subprocess.run([str(binary), "apply-ops"], input=lines, capture_output=True, text=True, timeout=120, check=True).stdout.splitlines()
    got = [json.loads(x) for x in out]
    assert len(got) == 2 * len(cases)
    for i, w in enumerate(want):
        assert got[2 * i] == w, f"one pass, case {i}"
        assert got[2 * i + 1] == w, f"one by one, case {i}"


def many_parents_calls():
    """Loads under many existing parents (a run of adds, one rebuild): teams first, then people
    under 40 teams with weights, a second parent, new subtotals with children, an existing
    element listed under a new total, attribute values; then a run that puts someone under a
    committed leaf, refused as one by one refuses it, leaving nothing behind."""
    from test_rust_load_dimension_8b import ld
    doc = ("describe_model", {"document": True})
    teams = [{"element": f"T{t:02d}", "parent": "All Employees"} for t in range(40)]
    people = []
    for i in range(400):
        people.append({"element": f"P{i:03d}", "parent": f"T{i % 40:02d}", "weight": ("", "2", "-1")[i % 3], "Note": f"n{i}"})
        if i % 17 == 0:
            people.append({"element": f"P{i:03d}", "parent": f"T{(i + 5) % 40:02d}"})  # a second parent
    for t in range(0, 40, 7):
        people.append({"element": f"S{t}", "parent": f"T{t:02d}"})  # a new subtotal
        people += [{"element": f"S{t}-{k}", "parent": f"S{t}"} for k in range(3)]
        people.append({"element": "E2", "parent": f"S{t}"})  # an existing element under it as well
    bad = [{"element": f"Q{t}", "parent": f"T{t:02d}"} for t in range(10)] + [{"element": "Q99", "parent": "E1"}]
    return [ld(rows=teams), ld(rows=people), doc, ("describe_model", {"dimension": "Employee"}),
            ("read_cells", {"cube": "#_Employee", "cells": [{"Employee": "P123", "#_Employee_": "Note"}]}),
            ld(rows=bad), doc]


def test_loads_under_many_parents_match_reference(binary, tmp_path):  # noqa: F811
    from test_rust_moves_8b import model_dir
    from test_rust_server import check_parity
    check_parity(binary, model_dir(tmp_path / "m"), many_parents_calls(), guard=False)


def test_a_load_under_many_parents_is_quick(binary, tmp_path):  # noqa: F811
    """3,000 elements under 1,000 parents took 171 s as a rebuild per parent; now one rebuild."""
    from test_rust_moves_8b import model_dir
    from test_rust_server import RustServer, export_dir
    s = RustServer(binary, export_dir(model_dir(tmp_path / "m")))

    def call(tool, args):
        m = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
        assert not m["isError"], m
        return json.loads(m["content"][0]["text"])
    try:
        call("load_dimension", {"dimension": "Employee", "rows": [{"element": f"G{g:04d}", "parent": "All Employees"} for g in range(1000)]})
        t = time.monotonic()
        r = call("load_dimension", {"dimension": "Employee", "rows": [{"element": f"X{i:05d}", "parent": f"G{i % 1000:04d}"} for i in range(3000)]})
        took = time.monotonic() - t
        assert r["elements_added"] == 3000 and r["steps"] == 1000, r
        assert took < 10, took
        found = call("search_elements", {"dimension": "Employee", "query": "X01234"})["matches"][0]
        assert found["parents"] == ["G0234"]
    finally:
        s.close()
