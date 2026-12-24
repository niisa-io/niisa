# SPDX-License-Identifier: AGPL-3.0-only
"""Rule cells driven from other cubes and rules of constants alone (stage plan 4b.0), in the
reference: a rule with no same-cube reference exists where the cells it reads in other cubes
are non-empty (fanned out over the dimensions they do not share), a rule of constants alone
covers its target, and max_rule_fan_cells refuses either past a limit. Found through Claude
Desktop: FTE = Default FTE attribute * Assignment flag made no cells on an empty Payroll cube."""

from __future__ import annotations

import copy
import itertools
import random
from decimal import Decimal

import pytest

from niisa_ref import Model
from niisa_ref.errors import RuleError
from niisa_ref.evaluator import Evaluator
from niisa_ref.incremental import IncrementalEngine
from test_rust_engine import binary  # noqa: F401 (a fixture)

MODEL = {
    "format": 1, "name": "payroll",
    "dimensions": [
        {"name": "Employee", "hierarchies": {"All": ["All Employees", "  E1", "  E2", "  E3"]},
         "attributes": {"Default FTE": {"kind": "numeric", "type": "fixed(2)"}},
         "elements": {"E1": {"attributes": {"Default FTE": 1}}, "E2": {"attributes": {"Default FTE": 0.5}},
                      "E3": {"attributes": {"Default FTE": 0.8}},
                      # A value at a total: it drives no leaf rule cell (attribute cubes hold totals too).
                      "All Employees": {"attributes": {"Default FTE": 9}}}},
        {"name": "Cost Centre", "hierarchies": {"All": ["All Cost Centres", "  CC1", "  CC2"]}},
        {"name": "Version", "elements": ["Budget", "Forecast"]},
        {"name": "Month", "hierarchies": {"Year": ["FY", "  Jul", "  Aug", "  Sep"]}},
        {"name": "Payroll Measure", "elements": ["FTE", "Gross Salary", "Bonus", "Cost"]},
        {"name": "Assignment Measure", "elements": ["Flag"]},
    ],
    "cubes": [
        {"name": "Payroll", "dimensions": ["Employee", "Cost Centre", "Version", "Month", "Payroll Measure"], "default_type": "fixed(2)",
         "rules": [
             # Two other cubes, multiplied: Assignment (the cheaper fan) drives.
             "rule fte for leaves: [FTE] = #_Employee![#_Employee_:Default FTE] * Assignment![Flag]",
             # Constants alone: every Budget leaf of its target.
             "rule bonus for leaves: [Bonus, Version:Budget] = 100",
             # A same-cube reference beside another cube: as before 4b.0, Gross Salary drives.
             "rule cost for leaves: [Cost] = [Gross Salary] * 1.1 + Assignment![Flag]",
         ]},
        {"name": "Assignment", "dimensions": ["Employee", "Cost Centre", "Assignment Measure"], "default_type": "fixed(0)"},
    ],
}


def model(doc=None) -> Model:
    return Model.from_dict(copy.deepcopy(doc or MODEL))


def cid(cube, *names):
    return tuple(next(i for i, e in enumerate(d.elements) if e.name == n) for d, n in zip(cube.dims, names))


def data(m, assignments=(("E1", "CC1"), ("E2", "CC2")), salaries=()):
    a, p = m.cube("Assignment"), m.cube("Payroll")
    out = {"Assignment": {cid(a, e, c, "Flag"): Decimal(1) for e, c in assignments}, "Payroll": {}}
    for e, c, v, mo, amount in salaries:
        out["Payroll"][cid(p, e, c, v, mo, "Gross Salary")] = Decimal(amount)
    return out


def payroll_cells(engine, measure):
    p = engine.model.cube("Payroll")
    return {k: v for k, v in engine.leaf_cells("Payroll").items() if p.dims[4].elements[k[4]].name == measure}


def test_other_cubes_drive_the_rule():
    m = model()
    inc = IncrementalEngine(m, data(m))
    p = m.cube("Payroll")
    fte = payroll_cells(inc, "FTE")
    assert len(fte) == 2 * 2 * 3  # 2 assignments x 2 versions x 3 months
    assert inc.value("Payroll", cid(p, "E1", "CC1", "Budget", "Jul", "FTE")) == Decimal("1.00")
    assert inc.value("Payroll", cid(p, "E2", "CC2", "Forecast", "Sep", "FTE")) == Decimal("0.50")
    assert inc.value("Payroll", cid(p, "E1", "CC2", "Budget", "Jul", "FTE")) is None  # not assigned there
    assert inc.value("Payroll", cid(p, "All Employees", "All Cost Centres", "Budget", "FY", "FTE")) == Decimal("4.50")


def test_writes_to_the_other_cube_add_and_remove_rule_cells():
    m = model()
    inc = IncrementalEngine(m, data(m))
    a, p = m.cube("Assignment"), m.cube("Payroll")
    inc.write("Assignment", cid(a, "E3", "CC1", "Flag"), Decimal(1))
    assert len(payroll_cells(inc, "FTE")) == 18
    assert inc.value("Payroll", cid(p, "All Employees", "All Cost Centres", "Budget", "FY", "FTE")) == Decimal("6.90")
    inc.write("Assignment", cid(a, "E1", "CC1", "Flag"), None)
    assert len(payroll_cells(inc, "FTE")) == 12
    assert inc.value("Payroll", cid(p, "E1", "CC1", "Budget", "Jul", "FTE")) is None


def test_constants_alone_cover_the_target():
    m = model()
    inc = IncrementalEngine(m, data(m))
    p = m.cube("Payroll")
    assert len(payroll_cells(inc, "Bonus")) == 3 * 2 * 3  # Budget only: employees x cost centres x months
    assert inc.value("Payroll", cid(p, "E3", "CC2", "Budget", "Aug", "Bonus")) == Decimal("100.00")
    assert inc.value("Payroll", cid(p, "E3", "CC2", "Forecast", "Aug", "Bonus")) is None


def test_a_same_cube_reference_still_decides():
    m = model()
    inc = IncrementalEngine(m, data(m, salaries=[("E1", "CC1", "Budget", "Jul", "1000")]))
    p = m.cube("Payroll")
    cost = payroll_cells(inc, "Cost")
    assert list(cost) == [cid(p, "E1", "CC1", "Budget", "Jul", "Cost")]  # Assignment does not drive Cost
    assert inc.value("Payroll", cid(p, "E1", "CC1", "Budget", "Jul", "Cost")) == Decimal("1101.00")


@pytest.mark.parametrize("seed", range(4))
def test_writes_match_a_fresh_evaluation(seed):
    """Random writes to both cubes; every Payroll cell equals the from-scratch evaluator's."""
    rng = random.Random(seed)
    m = model()
    a, p = m.cube("Assignment"), m.cube("Payroll")
    current = data(m)
    inc = IncrementalEngine(m, current)
    leaves = lambda cube: [[e.id for e in d.elements if not e.children] for d in cube.dims]  # noqa: E731
    for _ in range(30):
        if rng.random() < 0.6:
            coord = tuple(rng.choice(ids) for ids in leaves(a))
            value = rng.choice([Decimal(1), Decimal(2), None])
            cube = "Assignment"
        else:
            coord = tuple(rng.choice(ids) for ids in leaves(p))
            if p.dims[4].elements[coord[4]].name != "Gross Salary":
                continue
            value = rng.choice([Decimal(rng.randint(1, 900)), None])
            cube = "Payroll"
        inc.write(cube, coord, value)
        if value is None:
            current[cube].pop(coord, None)
        else:
            current[cube][coord] = value
    oracle = Evaluator(m, current)
    every = itertools.product(*[range(len(d.elements)) for d in p.dims])
    assert all(inc.value("Payroll", c) == oracle.value("Payroll", c) for c in every)
    assert inc.leaf_cells("Payroll") == dict(oracle.leaf_cells("Payroll"))


def test_the_fan_limit_refuses_a_wide_fan():
    doc = copy.deepcopy(MODEL)
    doc["settings"] = {"max_rule_fan_cells": 5}
    with pytest.raises(RuleError) as exc:
        model(doc)
    assert exc.value.problem == ("In rule 'fte', each cell of cube 'Assignment' would make up to 6 cells (Version x Month), "
                                 "over this model's limit of 5 (its max_rule_fan_cells setting).")


def test_the_fan_limit_refuses_constants_over_a_large_target():
    doc = copy.deepcopy(MODEL)
    doc["settings"] = {"max_rule_fan_cells": 17}
    doc["cubes"][0]["rules"] = ["rule bonus for leaves: [Bonus, Version:Budget] = 100"]
    with pytest.raises(RuleError) as exc:
        model(doc)
    assert exc.value.problem == ("Rule 'bonus' reads no cells, so it would calculate every cell of its target: 18 cells "
                                 "(Employee x Cost Centre x Month), over this model's limit of 17 (its max_rule_fan_cells setting).")
    doc["settings"] = {"max_rule_fan_cells": 18}
    model(doc)  # at the limit: allowed


# ----- the Rust server against the reference ------------------------------------------------------

def model_dir(path):
    import json
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(MODEL))
    (path / "data" / "Assignment.csv").write_text("Employee,Cost Centre,Assignment Measure,value\nE1,CC1,Flag,1\nE2,CC2,Flag,1\n")
    return path


def fte(e, cc, v, m, measure="FTE"):
    return {"Employee": e, "Cost Centre": cc, "Version": v, "Month": m, "Payroll Measure": measure}


@pytest.mark.parametrize("enum_limit", [None, "1"])
def test_rust_matches_the_reference(binary, tmp_path, monkeypatch, enum_limit):
    """NIISA_ENUM_LIMIT=1 makes the Rust server scan for the rule cells a write can reach,
    instead of listing them, wherever a reference is not a driver."""
    from test_rust_server import check_parity
    if enum_limit:
        monkeypatch.setenv("NIISA_ENUM_LIMIT", enum_limit)
    reads = [("read_cells", {"cube": "Payroll", "cells": [fte("E1", "CC1", "Budget", "Jul"), fte("E2", "CC2", "Forecast", "Sep"),
                                                         fte("E1", "CC2", "Budget", "Jul"), fte("All Employees", "All Cost Centres", "Budget", "FY"),
                                                         fte("E3", "CC2", "Budget", "Aug", "Bonus"), fte("E3", "CC2", "Forecast", "Aug", "Bonus"),
                                                         fte("All Employees", "All Cost Centres", "Budget", "FY", "Bonus"),
                                                         fte("E1", "CC1", "Budget", "Aug", "Cost"), fte("All Employees", "All Cost Centres", "Budget", "FY", "Cost"),
                                                         fte("All Employees", "All Cost Centres", "Budget", "FY", "Gross Salary")]}),
             ("read_slice", {"cube": "Payroll", "rows": {"dimension": "Employee", "parent": "All Employees"},
                             "columns": {"dimension": "Month", "parent": "FY"},
                             "filter": {"Cost Centre": "All Cost Centres", "Version": "Budget", "Payroll Measure": "FTE"}})]
    sb = lambda name, calls: [(t, {**a, "sandbox": name}) for t, a in calls]  # noqa: E731
    flag = lambda e, cc, v: ("write_cells", {"cube": "Assignment", "cells": [{"cell": {"Employee": e, "Cost Centre": cc, "Assignment Measure": "Flag"}, "value": v}]})  # noqa: E731
    calls = [("describe_model", {}), *reads,
             ("explain_cell", {"cube": "Payroll", "cell": fte("E1", "CC1", "Budget", "Jul")}),
             ("explain_cell", {"cube": "Payroll", "cell": fte("E1", "CC2", "Budget", "Jul")}),
             flag("E3", "CC1", "1"), *reads,
             ("write_cells", {"cube": "Payroll", "cells": [{"cell": fte("E1", "CC1", "Budget", "Jul", "Gross Salary"), "value": "1000"}]}), *reads,
             ("create_sandbox", {"name": "a"}), *sb("a", [flag("E1", "CC1", ""), *reads]), ("diff_sandbox", {"sandbox": "a"}),
             ("discard_sandbox", {"sandbox": "a"}), *reads,
             ("create_sandbox", {"name": "b"}),
             ("save_rule", {"sandbox": "b", "cube": "Payroll", "rule": "rule gross for leaves: [Gross Salary] = Assignment![Flag] * 5000"}),
             *sb("b", reads), ("read_cells", {"sandbox": "b", "cube": "Payroll", "cells": [fte("E3", "CC1", "Forecast", "Sep", "Gross Salary")]}),
             ("validate_sandbox", {"sandbox": "b"}), ("commit_sandbox", {"sandbox": "b"}),
             ("read_cells", {"cube": "Payroll", "cells": [fte("All Employees", "All Cost Centres", "Budget", "FY", "Gross Salary")]}),
             ("create_sandbox", {"name": "c"}),
             # 5 is refused: the committed fte rule fans 6 cells. 18 is what bonus needs.
             ("set_metadata", {"sandbox": "c", "settings": {"max_rule_fan_cells": 5}}),
             ("set_metadata", {"sandbox": "c", "settings": {"max_rule_fan_cells": 18}}),
             ("save_rule", {"sandbox": "c", "cube": "Payroll", "rule": "rule flat for leaves: [Gross Salary] = 7"}),  # 36: refused
             ("save_rule", {"sandbox": "c", "cube": "Payroll", "rule": "rule by_attr for leaves: [Gross Salary] = #_Employee![#_Employee_:Default FTE] * 1000"}),
             ("read_cells", {"sandbox": "c", "cube": "Payroll", "cells": [fte("E2", "CC1", "Forecast", "Aug", "Gross Salary"),
                                                                       fte("All Employees", "All Cost Centres", "Budget", "FY", "Gross Salary")]}),
             # A for totals target means exactly the element named, so the year can show its last month.
             ("save_rule", {"sandbox": "c", "cube": "Payroll", "rule": "rule fte_year for totals: [FTE, Month:FY] = [Month:Sep]"}),
             ("read_cells", {"sandbox": "c", "cube": "Payroll", "cells": [fte("All Employees", "All Cost Centres", "Budget", "FY"), fte("E1", "CC1", "Budget", "FY"),
                                                                       fte("All Employees", "All Cost Centres", "Budget", "Sep")]}),
             ("save_rule", {"sandbox": "c", "cube": "Payroll", "rule": "C: [FTE, Month:FY] = [Month:Sep]"}),
             ("discard_sandbox", {"sandbox": "c"}), flag("E1", "CC1", ""), *reads]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)


def test_a_new_element_gets_cells_from_constant_and_other_cube_rules(binary, tmp_path):
    """A month added in a sandbox gets the FTE cells another cube drives and the Bonus cells a
    constant rule covers (found with 4b.2b: Rust's structure path kept the old leaves)."""
    from test_rust_server import check_parity
    path = model_dir(tmp_path / "m")
    cells = [fte("E1", "CC1", "Budget", "Oct"), fte("E2", "CC2", "Forecast", "Oct"), fte("E3", "CC1", "Budget", "Oct", "Bonus"),
             fte("All Employees", "All Cost Centres", "Budget", "FY"), fte("All Employees", "All Cost Centres", "Budget", "FY", "Bonus")]
    calls = [("create_sandbox", {"name": "s"}),
             ("add_elements", {"sandbox": "s", "dimension": "Month", "elements": ["Oct"], "under": "FY"}),
             ("read_cells", {"sandbox": "s", "cube": "Payroll", "cells": cells}),
             ("commit_sandbox", {"sandbox": "s"}), ("read_cells", {"cube": "Payroll", "cells": cells})]
    check_parity(binary, path, calls, guard=False)
