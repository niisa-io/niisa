# SPDX-License-Identifier: AGPL-3.0-only
"""Structure changes that touch nothing else, fast (the user, Dec 8: "element add/deletions/
restructures/reordering should all be super fast, especially if they are not touching anything
else"). A leaf given children that holds nothing (a grow), and an element deleted that holds
nothing, now take the derive path like any add; a load's short runs of adds or moves make one
rebuild; validate and commit look for rule cells left empty only in cubes that can hold them.

Random sessions of those changes, writes on new and old elements (so some grows and deletes
must still clear or move cells), attribute values a rule reads, loads, renames, reorders,
validates, commits and reads go to two Rust servers, one with NIISA_REBUILD=1 (every change a
rebuild, every cube scanned, as before), and must get the same answer to every call. The fast
one checks every view it takes over (NIISA_CHECK_VIEWS=1) and logs its derives, so the test also
checks the changes took the fast path."""

from __future__ import annotations

import os
import random

import pytest

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, hand_built_model_dir, same

AT = {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
TOTALS = {"Department": ["All Departments", "Front Office", "Back Office"], "Entity": ["Group"]}
LEAVES = {"Department": ["Sales Dept", "Ops", "Corporate"], "Entity": ["AU01", "NZ01"]}
# Each total's children as the hand-built model has them (Department is a graph: Sales Dept under two).
KIDS = {"Department": {"All Departments": ["Sales Dept", "Ops", "Corporate"], "Front Office": ["Sales Dept"], "Back Office": ["Ops", "Corporate"]},
        "Entity": {"Group": ["AU01", "NZ01"]}}


def reads(sb):
    s = {"sandbox": sb} if sb else {}
    return [
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Department"}, "columns": {"dimension": "Entity"},
                        "filter": {"Account": "EBITDA", "Measure": "Reporting Amt", "Time": "FY", "Scenario": "Actual", "Currency": "All Currencies"},
                        "include_empty": True, "limit": 200, **s}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account"}, "columns": {"dimension": "Entity"},
                        "filter": {"Department": "All Departments", "Measure": "Reporting Amt", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD"},
                        "include_empty": True, "limit": 200, **s}),
        ("read_slice", {"cube": "#_Entity", "rows": {"dimension": "Entity"}, "columns": {"dimension": "#_Entity_"}, "include_empty": True, "limit": 200, **s}),
    ]


def random_calls(rng, n):
    calls = []
    counter = [0]
    fresh_leaves = {d: [] for d in TOTALS}
    fresh_totals = {d: [] for d in TOTALS}
    sb = [None]
    sandboxes = [0]
    outline = {d: {p: list(c) for p, c in k.items()} for d, k in KIDS.items()}  # roughly: refused calls are fine

    def note_under(dim, parent, name):
        outline[dim].setdefault(parent, []).append(name)

    def forget(dim, name):
        for c in outline[dim].values():
            if name in c:
                c.remove(name)
        outline[dim].pop(name, None)

    def fresh(prefix="N"):
        counter[0] += 1
        return f"{prefix}{counter[0]}"

    def open_sandbox():
        sandboxes[0] += 1
        sb[0] = f"sb{sandboxes[0]}"
        calls.append(("create_sandbox", {}))

    open_sandbox()
    for _ in range(n):
        s = sb[0]
        dim = rng.choice(list(TOTALS))
        r = rng.random()
        if r < 0.14:  # a new leaf under a total
            name = fresh("E" if dim == "Entity" else "N")
            parent = rng.choice(TOTALS[dim] + fresh_totals[dim])
            calls.append(("add_elements", {"sandbox": s, "dimension": dim, "elements": [name], "under": parent}))
            fresh_leaves[dim].append(name)
            note_under(dim, parent, name)
        elif r < 0.28:  # a grow: under a new leaf (empty unless written) or an old one (holding data)
            pool = fresh_leaves[dim] if fresh_leaves[dim] and rng.random() < 0.75 else LEAVES[dim]
            under = rng.choice(pool)
            kids = [fresh("E" if dim == "Entity" else "N") for _ in range(rng.randint(1, 2))]
            args = {"sandbox": s, "dimension": dim, "elements": kids, "under": under}
            k = rng.random()
            if k < 0.3:
                args["move_to"] = kids[0]
            elif k < 0.45:
                args["clear"] = True
            calls.append(("add_elements", args))
            if under in fresh_leaves[dim]:
                fresh_leaves[dim].remove(under)
                fresh_totals[dim].append(under)
            fresh_leaves[dim].extend(kids)
            for kid in kids:
                note_under(dim, under, kid)
        elif r < 0.40:  # a write on a new leaf or an old one, or an attribute value a rule reads
            if dim == "Entity" and rng.random() < 0.5:
                e = rng.choice(fresh_leaves["Entity"] + LEAVES["Entity"])
                calls.append(("write_cells", {"sandbox": s, "cube": "#_Entity", "cells": [
                    {"cell": {"Entity": e, "#_Entity_": "Exclude FX"}, "value": str(rng.randint(0, 3))},
                    {"cell": {"Entity": e, "#_Entity_": "Region"}, "value": rng.choice(["APAC", "EMEA"])}]}))
            else:
                cell = {**AT, "Account": rng.choice(["Sales", "Services", "Salaries"]), dim: rng.choice(fresh_leaves[dim] + LEAVES[dim])}
                calls.append(("write_cells", {"sandbox": s, "cube": "Finance", "cells": [{"cell": cell, "value": str(rng.randint(1, 900))}]}))
        elif r < 0.50:  # a delete: a new leaf (empty or written), an old one, or a new total
            pool = fresh_leaves[dim] + fresh_totals[dim] if rng.random() < 0.8 else LEAVES[dim]
            if pool:
                e = rng.choice(pool)
                calls.append(("delete_element", {"sandbox": s, "dimension": dim, "element": e}))
                for lst in (fresh_leaves[dim], fresh_totals[dim]):
                    if e in lst:
                        lst.remove(e)
                forget(dim, e)
        elif r < 0.58:  # a reorder, or a move to another total
            families = [(p, c) for p, c in outline[dim].items() if len(c) >= 2]
            if families and rng.random() < 0.6:  # Dec 9: a reorder among a parent's children (a label)
                parent, children = rng.choice(families)
                e, before = rng.sample(children, 2)
                calls.append(("move_element", {"sandbox": s, "dimension": dim, "element": e, "from": parent, "to": parent, "before": before}))
                children.remove(e)
                children.insert(children.index(before), e)
            elif fresh_leaves[dim]:
                e = rng.choice(fresh_leaves[dim])
                to = rng.choice(TOTALS[dim])
                args = {"sandbox": s, "dimension": dim, "element": e, "to": to}
                if rng.random() < 0.5:
                    args["before"] = rng.choice(LEAVES[dim])
                calls.append(("move_element", args))
        elif r < 0.64:  # a rename
            if fresh_leaves[dim]:
                e = rng.choice(fresh_leaves[dim])
                new = e + "r"
                calls.append(("rename", {"sandbox": s, "kind": "element", "dimension": dim, "from": e, "to": new}))
                fresh_leaves[dim][fresh_leaves[dim].index(e)] = new
                for c in outline[dim].values():
                    if e in c:
                        c[c.index(e)] = new
        elif r < 0.72:  # a load: new elements under several parents (one rebuild), some with attribute values
            rows = []
            for _ in range(rng.randint(2, 4)):
                name = fresh("E" if dim == "Entity" else "N")
                row = {"element": name, "parent": rng.choice(TOTALS[dim] + fresh_totals[dim] + fresh_leaves[dim][:2])}
                if dim == "Entity" and rng.random() < 0.6:
                    row["Region"] = rng.choice(["APAC", "EMEA"])
                    row["Exclude FX"] = rng.randint(0, 2)
                rows.append(row)
            calls.append(("load_dimension", {"sandbox": s, "dimension": dim, "rows": rows}))
            for row in rows:
                if row["parent"] in fresh_leaves[dim]:
                    fresh_leaves[dim].remove(row["parent"])
                    fresh_totals[dim].append(row["parent"])
                fresh_leaves[dim].append(row["element"])
                note_under(dim, row["parent"], row["element"])
        elif r < 0.80:
            calls.append(("validate_sandbox", {"sandbox": s}))
        elif r < 0.86:
            calls.append(("undo_structure", {"sandbox": s}))
        elif r < 0.94:
            calls.append(("commit_sandbox", {"sandbox": s}))
            calls.extend(reads(None))
            open_sandbox()
            continue
        else:
            calls.append(("diff_sandbox", {"sandbox": s}))
        calls.extend(reads(s))
    return calls


def run_both(binary, tmp_path, calls):
    engine = export_dir(hand_built_model_dir(tmp_path / "m", attributes=True, text=True))
    log = tmp_path / "derive.txt"
    fast = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "0", "NIISA_DERIVE_LOG": "1", "NIISA_CHECK_VIEWS": "1"}, stderr_path=log)
    slow = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "1"})
    errors = 0
    try:
        for i, (tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = slow.handle(message), fast.handle(message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {args}\n{exc}") from None
            errors += bool(expected["result"].get("isError"))
    finally:
        fast.close()
        slow.close()
    return [line for line in log.read_text().splitlines() if line.startswith(("derive:", "rename: a label"))], errors


@pytest.mark.parametrize("seed", range(1, 9))
def test_fast_structure_matches_rebuild(binary, tmp_path, seed):
    calls = random_calls(random.Random(seed), 120)
    derived, errors = run_both(binary, tmp_path, calls)
    # not vacuous: the fast server derived (no rebuild) many times, or took a rename as a label
    # (Dec 10: no engine at all), and some calls were refused
    assert sum("rules dirty" in x or "a label" in x for x in derived) >= 15, derived
    assert 0 < errors < len(calls) // 3, errors


def test_a_grow_and_a_delete_that_hold_nothing_are_derived(binary, tmp_path):
    """Days under a month, the month's days loaded with their parents, one deleted: every change
    derived (the user's Day dimension, Dec 8: each a rebuild of the whole model, 30 s)."""
    s = "sb1"
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": s, "dimension": "Department", "elements": ["New"], "under": "All Departments"}),
             ("add_elements", {"sandbox": s, "dimension": "Department", "elements": ["New A", "New B"], "under": "New"}),
             ("load_dimension", {"sandbox": s, "dimension": "Department", "rows": [{"element": "A1", "parent": "New A"}, {"element": "B1", "parent": "New B"}]}),
             ("delete_element", {"sandbox": s, "dimension": "Department", "element": "B1"}),
             ("move_element", {"sandbox": s, "dimension": "Department", "element": "New B", "from": "New", "to": "New", "before": "New A"}),
             ("validate_sandbox", {"sandbox": s}), *reads(s), ("commit_sandbox", {"sandbox": s}), *reads(None)]
    derived, errors = run_both(binary, tmp_path, calls)
    assert errors == 0
    # four changes derived (none rebuilt): the load's two adds made in one; the reorder (Dec 9)
    # neither derived nor rebuilt: a label
    assert sum("rules dirty" in x for x in derived) == 4, derived
