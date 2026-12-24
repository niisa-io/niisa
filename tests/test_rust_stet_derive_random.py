# SPDX-License-Identifier: AGPL-3.0-only
"""Rules that stet stay on the derive (Dec 9): an element added to, grown in or taken from a
dimension of a cube whose rules stet widens or narrows their area, which marks them changed;
they are calculated again on the derive while every input their companion holds stays under
them (Engine::companions_stay), and inputs newly under them take the rebuild (a clash). At full
size the sales model's currency rules stet over every customer and product: each element added
was a rebuild of 87M cells, 333 to 410 s.

Random sessions on the payroll model (a rule that stets for one employee and doubles the input
of the others, so every FTE input lives in the companion) go to a server on the derive and one
that always rebuilds (NIISA_REBUILD=1): every reply must match. Adds, grows (with move_to or
clear), deletes, renames, moves, inputs written on old and new employees, rule changes that move
the stet to another employee, validates, commits and undos."""

from __future__ import annotations

import os
import random

import pytest

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import RustServer, same

RULES = ['rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E1", stet, input([Payroll Measure:FTE]) * 2)',
         'rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E2", stet, input([Payroll Measure:FTE]) * 3)']
AT = {"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1"}
TOTALS = ["All Employees", "Team A", "Team B"]


def reads(sb, names):
    s = {"sandbox": sb} if sb else {}
    return [("read_cells", {"cube": "Payroll", "cells": [{**AT, "Employee": e, "Payroll Measure": m} for e in names for m in ("FTE", "Gross Salary")], **s}),
            ("read_slice", {"cube": "Payroll", "rows": {"dimension": "Employee"}, "filter": {**AT, "Payroll Measure": "FTE"}, "include_empty": True, "limit": 200, **s})]


def random_calls(rng, n):
    calls = [("create_sandbox", {}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULES[0]}), ("commit_sandbox", {"sandbox": "sb1"})]
    leaves, totals = ["E1", "E2", "E3"], list(TOTALS)
    count, sandboxes = [0], [1]

    def fresh():
        count[0] += 1
        return f"N{count[0]}"

    def open_sandbox():
        sandboxes[0] += 1
        calls.append(("create_sandbox", {}))
        return f"sb{sandboxes[0]}"

    sb = open_sandbox()
    for _ in range(n):
        r = rng.random()
        if r < 0.18:  # a new employee under a team (empty)
            e = fresh()
            calls.append(("add_elements", {"sandbox": sb, "dimension": "Employee", "elements": [e], "under": rng.choice(totals)}))
            leaves.append(e)
        elif r < 0.28:  # a grow: an employee becomes a team (with or without inputs)
            under = rng.choice(leaves)
            kids = [fresh() for _ in range(rng.randint(1, 2))]
            args = {"sandbox": sb, "dimension": "Employee", "elements": kids, "under": under}
            k = rng.random()
            if k < 0.4:
                args["move_to"] = kids[0]
            elif k < 0.7:
                args["clear"] = True
            calls.append(("add_elements", args))
            leaves.remove(under)
            totals.append(under)
            leaves.extend(kids)
        elif r < 0.45:  # an input on an old or new employee (FTE: held in the companion)
            e = rng.choice(leaves)
            m = rng.choice(["FTE", "FTE", "Gross Salary"])
            calls.append(("write_cells", {"sandbox": sb, "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": e, "Payroll Measure": m}, "value": str(rng.randint(1, 9))}]}))
        elif r < 0.53:  # a delete
            pool = [x for x in leaves if x not in ("E1", "E2")] + [t for t in totals if t not in TOTALS]
            if pool:
                e = rng.choice(pool)
                calls.append(("delete_element", {"sandbox": sb, "dimension": "Employee", "element": e}))
                for lst in (leaves, totals):
                    if e in lst:
                        lst.remove(e)
        elif r < 0.58:  # a rename
            e = rng.choice([x for x in leaves if x not in ("E1", "E2")] or ["E3"])
            if e in leaves:
                calls.append(("rename", {"sandbox": sb, "kind": "element", "dimension": "Employee", "from": e, "to": e + "r"}))
                leaves[leaves.index(e)] = e + "r"
        elif r < 0.64:  # a move to another team
            e = rng.choice(leaves)
            calls.append(("move_element", {"sandbox": sb, "dimension": "Employee", "element": e, "to": rng.choice(totals)}))
        elif r < 0.69:  # the rule moves its stet to another employee
            calls.append(("save_rule", {"sandbox": sb, "cube": "Payroll", "rule": rng.choice(RULES)}))
        elif r < 0.76:
            calls.append(("validate_sandbox", {"sandbox": sb}))
        elif r < 0.81:
            calls.append(("undo_structure", {"sandbox": sb}))
        elif r < 0.92:
            calls.append(("commit_sandbox", {"sandbox": sb}))
            calls.extend(reads(None, leaves[:8]))
            sb = open_sandbox()
            continue
        else:
            calls.append(("diff_sandbox", {"sandbox": sb}))
        calls.extend(reads(sb, leaves[:8]))
    return calls


def run_both(binary, tmp_path, calls):
    engine = export_dir(model_dir(tmp_path / "m"))
    log = tmp_path / "derive.txt"
    fast = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "0", "NIISA_DERIVE_LOG": "1", "NIISA_CHECK_VIEWS": "1"}, stderr_path=log)
    slow = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "1"})
    try:
        for i, (tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = slow.handle(message), fast.handle(message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {args}\n{exc}") from None
    finally:
        fast.close()
        slow.close()
    return log.read_text().splitlines()


@pytest.mark.parametrize("seed", range(1, 41))
def test_rules_that_stet_derive_as_the_rebuild_answers(binary, tmp_path, seed):
    lines = run_both(binary, tmp_path, random_calls(random.Random(seed), 90))
    # not vacuous: the rule that stets was calculated again on the derive
    dirty = [x for x in lines if x.startswith("derive:") and x.endswith("rules dirty") and not x.startswith("derive: 0/")]
    assert dirty, [x for x in lines if x.startswith("derive")]
