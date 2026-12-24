# SPDX-License-Identifier: AGPL-3.0-only
"""Elements added that hold nothing keep the rules' cells (Dec 9, step 2b): a rule calculated
again only because new leaves widen its area, or because its compiled form changes only at them
(a parent table, its target's leaves), keeps every cell it had; only its cells at the new
elements are looked at (Engine::gives_new_cells), and where one would hold a value, zero
included, every rule is worked out again as before. At full size an empty customer or product
added was 143 to 158 s, every rule of the sales model worked out again.

Random sessions on a payroll model with every kind of rule that new leaves touch go to a server
on the derive and one that always rebuilds (NIISA_REBUILD=1): every reply must match. Rules of
constants (one only for Team B: an employee added there gets a value, one added to Team A does
not), a rule driven from another cube, shares of a total, a roll forward along Month (prev),
a parent lookup, avgleaves, countleaves and lastleaf at totals, and a rule that stets. Employees
and months added, grown (with move_to, clear, or empty), deleted, moved; inputs on old and new
elements; validates, commits, undos."""

from __future__ import annotations

import json
import os
import random

import pytest

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, same

MONTHS = ["Jul-26", "Aug-26", "Sep-26", "Oct-26"]
MEASURES = ["FTE", "Gross", "Rate", "Bonus", "Share", "Cum", "Up", "Adj", "AvgT", "Cnt", "Last"]
TEAMS = ["All Employees", "  Team A", "    E1", "    E2", "  Team B", "    E3"]
RULES = [
    'rule gross for leaves: [Measure:Gross] = [Measure:FTE] * attr(Employee, "Monthly Salary")',
    'rule rate for leaves: [Measure:Rate] = Rates![Rates Measure:Rate] * [Measure:FTE]',
    'rule bonus for leaves: [Version:Budget, Employee:Team B, Measure:Bonus] = 5',
    'rule share for leaves: [Measure:Share] = [Measure:Gross] / [Measure:Gross, Employee:All Employees]',
    'rule cum for leaves: [Measure:Cum] = [Measure:Cum, Month:prev(Month)] + [Measure:Gross]',
    'rule up for leaves: [Employee:Team B, Measure:Up] = [Measure:Gross, Employee:parent(Employee)]',
    'rule adj for leaves: [Measure:Adj] = if(Employee = "E2", stet, [Measure:FTE] * 3)',
    'rule avg for totals: [Measure:AvgT] = avgleaves([Measure:FTE])',
    'rule cnt for totals: [Measure:Cnt] = countleaves([Measure:FTE])',
    'rule last for totals: [Measure:Last] = lastleaf([Measure:FTE], Month)',
]


def doc():
    return {
        "format": 1, "name": "HR",
        "dimensions": [
            {"name": "Version", "elements": ["Actual", "Budget"]},
            {"name": "Month", "hierarchies": {"Calendar": ["FY27"] + [f"  {m}" for m in MONTHS]}},
            {"name": "Employee", "hierarchies": {"Employees": list(TEAMS)},
             "attributes": {"Monthly Salary": {"kind": "numeric", "type": "fixed(2)"}},
             "elements": {"E1": {"attributes": {"Monthly Salary": 8000}}, "E2": {"attributes": {"Monthly Salary": 6000}},
                          "E3": {"attributes": {"Monthly Salary": 1000}}}},
            {"name": "Cost Centre", "hierarchies": {"Cost Centres": ["All Cost Centres", "  CC1", "  CC2"]}},
            {"name": "Measure", "elements": list(MEASURES)},
            {"name": "Rates Measure", "elements": ["Rate"]},
        ],
        "cubes": [
            {"name": "Rates", "dimensions": ["Version", "Month", "Rates Measure"]},
            {"name": "Payroll", "dimensions": ["Version", "Month", "Employee", "Cost Centre", "Measure"], "rules": list(RULES)},
        ],
    }


def model_dir(path):
    path.mkdir(parents=True)
    (path / "data").mkdir()
    (path / "model.json").write_text(json.dumps(doc()))
    rows = "".join(f"{v},{m},{e},{c},FTE,{1 + (i % 3)}\n" for i, (v, m, e, c) in enumerate(
        (v, m, e, c) for v in ("Actual", "Budget") for m in MONTHS for e in ("E1", "E2", "E3") for c in ("CC1", "CC2")))
    (path / "data" / "Payroll.csv").write_text("Version,Month,Employee,Cost Centre,Measure,value\n" + rows)
    rates = "".join(f"{v},{m},Rate,{i + 2}\n" for i, (v, m) in enumerate((v, m) for v in ("Actual", "Budget") for m in MONTHS[:2]))
    (path / "data" / "Rates.csv").write_text("Version,Month,Rates Measure,value\n" + rates)
    return path


def reads(sb):
    s = {"sandbox": sb} if sb else {}
    out = []
    for v in ("Actual", "Budget"):
        for c in ("CC1", "All Cost Centres"):
            out.append(("read_slice", {"cube": "Payroll", "rows": {"dimension": "Employee"}, "columns": {"dimension": "Measure"},
                                       "filter": {"Version": v, "Month": "Aug-26", "Cost Centre": c}, "include_empty": True, "limit": 400, **s}))
    out.append(("read_slice", {"cube": "Payroll", "rows": {"dimension": "Month"}, "columns": {"dimension": "Measure"},
                               "filter": {"Version": "Budget", "Employee": "All Employees", "Cost Centre": "CC2"}, "include_empty": True, "limit": 400, **s}))
    return out


def random_calls(rng, n):
    calls = []
    leaves, totals = ["E1", "E2", "E3"], ["All Employees", "Team A", "Team B"]
    months = list(MONTHS)
    count, sandboxes = [0], [0]

    def fresh(prefix):
        count[0] += 1
        return f"{prefix}{count[0]}"

    def open_sandbox():
        sandboxes[0] += 1
        calls.append(("create_sandbox", {}))
        return f"sb{sandboxes[0]}"

    sb = open_sandbox()
    for _ in range(n):
        r = rng.random()
        if r < 0.22:  # new employees (empty), one or a few, under a team
            names = [fresh("N") for _ in range(rng.choice([1, 1, 2]))]
            calls.append(("add_elements", {"sandbox": sb, "dimension": "Employee", "elements": names, "under": rng.choice(totals)}))
            leaves.extend(names)
        elif r < 0.27:  # a new month (last under FY27: prev, lastleaf)
            m = fresh("M")
            calls.append(("add_elements", {"sandbox": sb, "dimension": "Month", "elements": [m], "under": "FY27"}))
            months.append(m)
        elif r < 0.33:  # a grow: an employee becomes a team
            under = rng.choice(leaves)
            kids = [fresh("K") for _ in range(rng.randint(1, 2))]
            args = {"sandbox": sb, "dimension": "Employee", "elements": kids, "under": under}
            k = rng.random()
            if k < 0.3:
                args["move_to"] = kids[0]
            elif k < 0.6:
                args["clear"] = True
            calls.append(("add_elements", args))
            leaves.remove(under)
            totals.append(under)
            leaves.extend(kids)
        elif r < 0.50:  # an input on an old or new employee or month
            e, m = rng.choice(leaves), rng.choice(months)
            meas = rng.choice(["FTE", "FTE", "FTE", "Adj"])
            calls.append(("write_cells", {"sandbox": sb, "cube": "Payroll", "cells": [
                {"cell": {"Version": rng.choice(["Actual", "Budget"]), "Month": m, "Employee": e, "Cost Centre": rng.choice(["CC1", "CC2"]),
                          "Measure": meas}, "value": str(rng.choice([0, 1, 2, 5]))}]}))
        elif r < 0.53:  # a rate
            calls.append(("write_cells", {"sandbox": sb, "cube": "Rates", "cells": [
                {"cell": {"Version": rng.choice(["Actual", "Budget"]), "Month": rng.choice(months), "Rates Measure": "Rate"}, "value": str(rng.randint(1, 4))}]}))
        elif r < 0.59:  # a delete
            pool = [x for x in leaves if x not in ("E1", "E2", "E3")] + [t for t in totals if t not in ("All Employees", "Team A", "Team B")]
            if pool:
                e = rng.choice(pool)
                calls.append(("delete_element", {"sandbox": sb, "dimension": "Employee", "element": e}))
                for lst in (leaves, totals):
                    if e in lst:
                        lst.remove(e)
        elif r < 0.64:  # a move to another team
            e = rng.choice(leaves)
            calls.append(("move_element", {"sandbox": sb, "dimension": "Employee", "element": e, "to": rng.choice(totals)}))
        elif r < 0.71:
            calls.append(("validate_sandbox", {"sandbox": sb}))
        elif r < 0.75:
            calls.append(("undo_structure", {"sandbox": sb}))
        elif r < 0.87:
            calls.append(("commit_sandbox", {"sandbox": sb}))
            calls.extend(reads(None))
            sb = open_sandbox()
            continue
        else:
            calls.append(("diff_sandbox", {"sandbox": sb}))
        calls.extend(reads(sb))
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


@pytest.mark.parametrize("seed", range(1, int(os.environ.get("NIISA_SEEDS", "61"))))
def test_new_elements_keep_rule_cells_as_the_rebuild_answers(binary, tmp_path, seed):
    lines = run_both(binary, tmp_path, random_calls(random.Random(seed), 80))
    kept = [x for x in lines if x.startswith("derive: new elements get no rule cells")]
    again = [x for x in lines if x.startswith("derive: rule ") and "gives new elements cells" in x]
    # not vacuous: rules were kept for new elements (and, across the seeds, given up on)
    assert kept or again, [x for x in lines if x.startswith("derive")]


def test_both_ways_are_taken(binary, tmp_path):
    """An employee added to Team A keeps every rule's cells; one added to Team B gets the
    constant bonus, so every rule is worked out again; a month added last changes lastleaf."""
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["NA"], "under": "Team A"}),
             *reads("sb1"),
             ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["NB"], "under": "Team B"}),
             *reads("sb1"),
             ("add_elements", {"sandbox": "sb1", "dimension": "Month", "elements": ["Nov-26"], "under": "FY27"}),
             *reads("sb1"),
             ("commit_sandbox", {"sandbox": "sb1"}), *reads(None)]
    lines = run_both(binary, tmp_path, calls)
    derive = [x for x in lines if x.startswith("derive: new elements") or (x.startswith("derive: rule ") and "gives" in x)]
    assert derive[0].startswith("derive: new elements get no rule cells"), derive
    assert "rule bonus gives new elements cells" in derive[1], derive


def test_deletes_that_hold_nothing_keep_the_rules(binary, tmp_path):
    """Step 3: deleting an empty employee keeps every rule's cells (it keeps its number, only
    marked deleted); one with an input, a total, or one the bonus gives a cell takes the rebuild.
    Each answers as the rebuild does (run_both)."""
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["DA", "DB", "DC"], "under": "Team A"}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Employee", "elements": ["DT"], "under": "Team B"}),
             ("write_cells", {"sandbox": "sb1", "cube": "Payroll", "cells": [
                 {"cell": {"Version": "Budget", "Month": "Jul-26", "Employee": "DB", "Cost Centre": "CC1", "Measure": "FTE"}, "value": "2"}]}),
             ("commit_sandbox", {"sandbox": "sb1"}), *reads(None),
             ("create_sandbox", {}),
             ("delete_element", {"sandbox": "sb2", "dimension": "Employee", "element": "DA"}),  # empty: kept
             *reads("sb2"),
             ("delete_element", {"sandbox": "sb2", "dimension": "Employee", "element": "DB"}),  # an input: rebuild
             *reads("sb2"),
             ("delete_element", {"sandbox": "sb2", "dimension": "Employee", "element": "DT"}),  # the bonus's cells: rebuild
             *reads("sb2"),
             ("delete_element", {"sandbox": "sb2", "dimension": "Employee", "element": "Team A"}),  # a total: rebuild
             *reads("sb2"),
             ("validate_sandbox", {"sandbox": "sb2"}),
             ("commit_sandbox", {"sandbox": "sb2"}), *reads(None)]
    lines = run_both(binary, tmp_path, calls)
    # the empty delete: only `last` (lastleaf: the last leaf can change) worked out again
    at = next(i for i, x in enumerate(lines) if x.startswith("derive: elements grown") and '"Employee:DA"' in x)
    end = next(i for i in range(at, len(lines)) if lines[i].startswith("derive: ") and "rules dirty" in lines[i])
    assert lines[end].startswith("derive: 1/"), lines[at:end + 1]
