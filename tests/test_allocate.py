# SPDX-License-Identifier: AGPL-3.0-only
"""allocate(pool, driver, driver total) (docs/allocations.md): each pool's parts are rounded
together by largest remainder, so they sum to the pool."""

from __future__ import annotations

import json
import random
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from niisa_ref.data import load_model_dir
from niisa_ref.errors import RuleError
from niisa_ref.evaluator import Evaluator
from test_rust_engine import binary  # noqa: F401 (a fixture)

RULE = "rule share for leaves: [Alloc, Customer:All Customers] = allocate([Pool, Customer:Pool Holder], [Sales], [Sales, Customer:All Customers])"
OLD = "rule share for leaves: [Alloc, Customer:All Customers] = [Pool, Customer:Pool Holder] * [Sales] / [Sales, Customer:All Customers]"


def model_dir(path: Path, rows, rule=RULE, customers=3, region=False, cell_type="fixed(2)") -> Path:
    """Customers C1..Cn under All Customers (and, with region, one more dimension whose every
    element holds its own pool), a Pool Holder outside it, and a rule sharing the pool out."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    dims = [{"name": "Customer", "hierarchies": {"All": ["All Customers"] + [f"  C{i}" for i in range(1, customers + 1)], "Other": ["Pool Holder"]}},
            {"name": "Measure", "elements": ["Pool", "Sales", "Alloc"]}]
    cube_dims = ["Customer", "Measure"]
    if region:
        dims.insert(0, {"name": "Region", "elements": ["North", "South"]})
        cube_dims.insert(0, "Region")
    doc = {"format": 1, "name": "alloc", "dimensions": dims,
           "cubes": [{"name": "Sales", "dimensions": cube_dims, "default_type": cell_type, "rules": [rule]}]}
    (path / "model.json").write_text(json.dumps(doc))
    (path / "data" / "Sales.csv").write_text(",".join(cube_dims) + ",value\n" + "".join(",".join(map(str, r)) + "\n" for r in rows))
    return path


def parts(ev, customers=3, **at):
    out = []
    for i in range(1, customers + 1):
        v = ev.read("Sales", {**at, "Customer": f"C{i}", "Measure": "Alloc"})
        out.append(None if v is None else Decimal(str(v)))
    return out


def test_parts_sum_to_the_pool(tmp_path):
    rows = [["Pool Holder", "Pool", "100"], ["C1", "Sales", "1"], ["C2", "Sales", "1"], ["C3", "Sales", "1"]]
    ev = Evaluator(*load_model_dir(model_dir(tmp_path / "a", rows)))
    assert parts(ev) == [Decimal("33.34"), Decimal("33.33"), Decimal("33.33")]  # the tie goes to the first cell
    old = Evaluator(*load_model_dir(model_dir(tmp_path / "b", rows, OLD)))
    assert sum(parts(old)) == Decimal("99.99")  # rounded cell by cell, as before


def test_largest_remainder_wins(tmp_path):
    # 10 over 3, 3, 1: units at 2 places 428.571.., 428.571.., 142.857..; floors leave 2 units over
    rows = [["Pool Holder", "Pool", "10"], ["C1", "Sales", "3"], ["C2", "Sales", "3"], ["C3", "Sales", "1"]]
    ev = Evaluator(*load_model_dir(model_dir(tmp_path / "a", rows)))
    got = parts(ev)
    assert sum(got) == Decimal("10")
    assert got == [Decimal("4.29"), Decimal("4.28"), Decimal("1.43")]  # .857 first, then the tie at .571 to C1


def test_a_zero_driver_total_allocates_nothing(tmp_path):
    rows = [["Pool Holder", "Pool", "100"], ["C1", "Sales", "5"], ["C2", "Sales", "-5"]]
    ev = Evaluator(*load_model_dir(model_dir(tmp_path / "a", rows)))
    assert parts(ev) == [None, None, None]


def test_each_pool_is_its_own_group(tmp_path):
    rows = [["North", "Pool Holder", "Pool", "1"], ["South", "Pool Holder", "Pool", "2"]]
    rows += [[r, f"C{i}", "Sales", "1"] for r in ("North", "South") for i in (1, 2, 3)]
    ev = Evaluator(*load_model_dir(model_dir(tmp_path / "a", rows, region=True)))
    assert parts(ev, Region="North") == [Decimal("0.34"), Decimal("0.33"), Decimal("0.33")]
    assert parts(ev, Region="South") == [Decimal("0.67"), Decimal("0.67"), Decimal("0.66")]


def test_random_groups_tie_out(tmp_path):
    rng = random.Random(7)
    for n in range(25):
        k = rng.randint(1, 7)
        pool = Decimal(rng.randint(-100000, 100000)) / 100
        sales = {i: rng.choice([None, Decimal(rng.randint(-50, 500)) / rng.choice([1, 10, 100])]) for i in range(1, k + 1)}
        rows = [["Pool Holder", "Pool", pool]] + [[f"C{i}", "Sales", v] for i, v in sales.items() if v is not None]
        ev = Evaluator(*load_model_dir(model_dir(tmp_path / f"r{n}", rows, customers=k)))
        got = parts(ev, customers=k)
        total = sum((v for v in sales.values() if v is not None), Decimal(0))
        if total == 0:
            assert got == [None] * k
            continue
        exact = [Fraction(pool) * Fraction(v) / Fraction(total) if v is not None else None for v in sales.values()]
        assert sum(v or 0 for v in got) == round(sum(Fraction(e) for e in exact if e is not None) * 100) / Decimal(100)
        for g, e in zip(got, exact):
            if e is None:
                assert g is None
            else:
                assert abs(Fraction(g or 0) - e) < Fraction(1, 100)


@pytest.mark.parametrize("rule,words", [
    ("rule share for leaves: [Alloc, Customer:All Customers] = 2 * allocate([Pool, Customer:Pool Holder], [Sales], [Sales, Customer:All Customers])",
     "inside a larger expression"),
    ("rule share for all: [Alloc, Customer:All Customers] = allocate([Pool, Customer:Pool Holder], [Sales], [Sales, Customer:All Customers])",
     "rule for leaves"),
    ("rule share for leaves: [Alloc, Customer:All Customers] = allocate(100, [Sales], [Sales, Customer:All Customers])",
     "pool, driver and driver total are each a reference"),
])
def test_allocate_is_refused_where_parts_cannot_be_rounded_together(tmp_path, rule, words):
    with pytest.raises(RuleError) as e:
        load_model_dir(model_dir(tmp_path / "a", [], rule))
    assert words in e.value.problem


@pytest.mark.parametrize("driver_choice", ["cheapest", "first", "last"])
def test_the_incremental_engine_matches_the_reference(tmp_path, driver_choice):
    """Random writes to pools and drivers, in two regions: cells join and leave groups, totals
    go to zero and back. After each write every part matches a reference built from scratch."""
    from niisa_ref.incremental import IncrementalEngine
    rng = random.Random(11)
    model, data = load_model_dir(model_dir(tmp_path / "m", [], customers=5, region=True))
    inc = IncrementalEngine(model, data, driver_choice=driver_choice)
    cube = model.cube("Sales")
    inputs = {}
    for step in range(150):
        region = rng.choice(["North", "South"])
        if rng.random() < 0.25:
            names = {"Region": region, "Customer": "Pool Holder", "Measure": "Pool"}
            value = rng.choice([None, Decimal(rng.randint(-5000, 90000)) / 100])
        else:
            names = {"Region": region, "Customer": f"C{rng.randint(1, 5)}", "Measure": "Sales"}
            value = rng.choice([None, Decimal(rng.randint(-20, 300)), Decimal(rng.randint(1, 999)) / 10])
        coord = cube.coord(names)
        inc.write("Sales", coord, value)
        inputs[coord] = value
        ref = Evaluator(model, {"Sales": {c: v for c, v in inputs.items() if v is not None}})
        for r in ("North", "South"):
            for i in range(1, 6):
                at = {"Region": r, "Customer": f"C{i}", "Measure": "Alloc"}
                assert inc.read("Sales", at) == ref.read("Sales", at), (step, at)


def test_validation_reports_pools_that_do_not_tie_out(tmp_path):
    from niisa_ref.api import Api
    rows = [["North", "Pool Holder", "Pool", "100"]] + [["North", f"C{i}", "Sales", "1"] for i in (1, 2, 3)]
    api = Api(*load_model_dir(model_dir(tmp_path / "m", rows, region=True)))
    assert not [w for w in api.validate_sandbox(api.create_sandbox()["sandbox"]).get("rule_warnings", []) if "pools_not_allocated" in w]
    sb = api.create_sandbox()["sandbox"]
    # South gets a pool, but no South customer has sales: nothing reads it.
    api.write_cells(sb, "Sales", [{"cell": {"Region": "South", "Customer": "Pool Holder", "Measure": "Pool"}, "value": 50}])
    [w] = [w for w in api.validate_sandbox(sb)["rule_warnings"] if "pools_not_allocated" in w]
    assert w["rule"] == "share" and w["pools_not_allocated"] == 1
    [e] = w["examples"]
    assert (e["pool"]["cell"]["Region"], e["value"], e["allocated"], e["left"]) == ("South", "50.00", "0.00", "50.00")
    assert e["reason"].startswith("no part reads it")


def test_validation_reports_a_driver_total_read_at_the_wrong_place(tmp_path):
    """The driver total is every customer's sales, but the parts are only C1 and C2: a third of the pool is left."""
    from niisa_ref.api import Api
    rule = ("rule share for leaves: [Alloc, Customer:{C1, C2}] = allocate([Pool, Customer:Pool Holder], [Sales], "
            "[Sales, Customer:All Customers])")
    api = Api(*load_model_dir(model_dir(tmp_path / "m", [], rule)))
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Sales", [{"cell": {"Customer": "Pool Holder", "Measure": "Pool"}, "value": 90}]
                    + [{"cell": {"Customer": f"C{i}", "Measure": "Sales"}, "value": 1} for i in (1, 2, 3)])
    [w] = [w for w in api.validate_sandbox(sb)["rule_warnings"] if "pools_not_allocated" in w]
    [e] = w["examples"]
    assert (e["value"], e["allocated"], e["left"]) == ("90.00", "60.00", "30.00")
    assert e["reason"].startswith("the parts fall short")


def _alloc_reads(customers=5):
    cells = [{"Region": r, "Customer": f"C{i}", "Measure": "Alloc"} for r in ("North", "South") for i in range(1, customers + 1)]
    return ("read_cells", {"cube": "Sales", "cells": cells})


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_rust_matches_the_reference(binary, tmp_path, seed):  # noqa: F811
    """Random writes to pools and drivers, in the base and in sandboxes (committed or not), with
    every part read after each: the Rust engine against the Python server."""

    from test_rust_server import check_parity
    rng = random.Random(seed)
    rows = [[r, "Pool Holder", "Pool", "100"] for r in ("North", "South")] + [[r, f"C{i}", "Sales", "1"] for r in ("North", "South") for i in (1, 2, 3)]
    calls = [_alloc_reads(), ("explain_cell", {"cube": "Sales", "cell": {"Region": "North", "Customer": "C1", "Measure": "Alloc"}})]
    sandbox = None
    for step in range(60):
        if sandbox is None and rng.random() < 0.15:
            calls.append(("create_sandbox", {"name": "s"}))
            sandbox = "s"
        elif sandbox and rng.random() < 0.1:
            calls.append(("commit_sandbox" if rng.random() < 0.6 else "discard_sandbox", {"sandbox": sandbox}))
            sandbox = None
        region = rng.choice(["North", "South"])
        if rng.random() < 0.3:
            cell = {"Region": region, "Customer": "Pool Holder", "Measure": "Pool"}
            value = rng.choice([None, rng.randint(-5000, 90000) / 100])
        else:
            cell = {"Region": region, "Customer": f"C{rng.randint(1, 5)}", "Measure": "Sales"}
            value = rng.choice([None, rng.randint(-20, 300), rng.randint(1, 999) / 10])
        calls.append(("write_cells", {"cube": "Sales", "cells": [{"cell": cell, "value": value}], **({"sandbox": sandbox} if sandbox else {})}))
        calls.append(_alloc_reads())
        calls.append(("explain_cell", {"cube": "Sales", "cell": {"Region": region, "Customer": f"C{rng.randint(1, 5)}", "Measure": "Alloc"}}))
        if sandbox:
            calls.append(("read_cells", {**_alloc_reads()[1], "sandbox": sandbox}))
            calls.append(("validate_sandbox", {"sandbox": sandbox}))
    check_parity(binary, model_dir(tmp_path / "m", rows, customers=5, region=True), calls, guard=False)


def test_rust_reports_the_same_untied_pools(binary, tmp_path):  # noqa: F811
    from test_rust_server import check_parity
    rows = [["North", "Pool Holder", "Pool", "100"]] + [["North", f"C{i}", "Sales", "1"] for i in (1, 2, 3)]
    calls = [("create_sandbox", {"name": "s"}),
             ("write_cells", {"sandbox": "s", "cube": "Sales", "cells": [{"cell": {"Region": "South", "Customer": "Pool Holder", "Measure": "Pool"}, "value": 50}]}),
             ("validate_sandbox", {"sandbox": "s"}), ("commit_sandbox", {"sandbox": "s"}),
             ("create_sandbox", {"name": "t"}),  # already so in the base: not reported again
             ("write_cells", {"sandbox": "t", "cube": "Sales", "cells": [{"cell": {"Region": "North", "Customer": "C1", "Measure": "Sales"}, "value": 7}]}),
             ("validate_sandbox", {"sandbox": "t"})]
    check_parity(binary, model_dir(tmp_path / "a", rows, region=True), calls, guard=False)
    rule = ("rule share for leaves: [Alloc, Customer:{C1, C2}] = allocate([Pool, Customer:Pool Holder], [Sales], "
            "[Sales, Customer:All Customers])")
    calls = [("create_sandbox", {"name": "s"}),
             ("write_cells", {"sandbox": "s", "cube": "Sales", "cells": [{"cell": {"Customer": "Pool Holder", "Measure": "Pool"}, "value": 90}]
                              + [{"cell": {"Customer": f"C{i}", "Measure": "Sales"}, "value": 1} for i in (1, 2, 3)]}),
             ("validate_sandbox", {"sandbox": "s"})]
    check_parity(binary, model_dir(tmp_path / "b", [], rule), calls, guard=False)


def test_a_pool_with_more_places_than_its_parts_ties_out_to_their_places(binary, tmp_path):  # noqa: F811
    """niisa-sales, Dec 1: fixed(4) pools shared into fixed(2) parts were all reported, by fractions of a cent."""
    from test_rust_server import check_parity
    from niisa_ref.api import Api
    d = model_dir(tmp_path / "m", [])
    doc = json.loads((d / "model.json").read_text())
    measure = next(x for x in doc["dimensions"] if x["name"] == "Measure")
    measure.pop("elements")
    measure["hierarchies"] = {"Measures": ["All Measures", "  Pool", "  Sales", "  Alloc"]}
    measure["elements"] = {"Pool": {"type": "fixed(4)"}}
    doc["cubes"][0]["type_dimensions"] = ["Measure"]
    (d / "model.json").write_text(json.dumps(doc))
    calls = [("create_sandbox", {"name": "s"}),
             ("write_cells", {"sandbox": "s", "cube": "Sales", "cells": [{"cell": {"Customer": "Pool Holder", "Measure": "Pool"}, "value": "100.0049"}]
                              + [{"cell": {"Customer": f"C{i}", "Measure": "Sales"}, "value": 1} for i in (1, 2, 3)]}),
             ("validate_sandbox", {"sandbox": "s"})]
    api = Api(*load_model_dir(d))
    sb = api.create_sandbox(name="s")["sandbox"]
    api.write_cells(sb, "Sales", calls[1][1]["cells"])
    assert not [w for w in api.validate_sandbox(sb).get("rule_warnings", []) if "pools_not_allocated" in w]
    check_parity(binary, d, calls, guard=False)
