# SPDX-License-Identifier: AGPL-3.0-only
"""Differential tests: the Rust engine against the Python reference, op for op.

Each test builds a script of random writes (Finance inputs and FX rates), reads of arbitrary cells
(totals at any level, ratios, leaves) and full dumps of the leaf store. The Rust engine replays the
script; the Python reference replays the same script; every read and every dump must match.

Skipped if the Rust toolchain is not installed.
"""

import json
import os
import random
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import FINANCE_INPUTS, FX_INPUTS, MODEL
from niisa_ref.data import load_model_dir
from niisa_ref.errors import DataError
from niisa_ref.evaluator import Evaluator
from niisa_ref.export import export_dir
from niisa_ref.generator import generate
from niisa_ref.incremental import IncrementalEngine

ROOT = Path(__file__).resolve().parent.parent
CRATE = ROOT / "engine"
BINARY = CRATE / "target" / "release" / "niisa"
CARGO = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")


@pytest.fixture(scope="module")
def binary():
    if os.environ.get("NIISA_BIN"):  # a binary built elsewhere (for example outside engine/target)
        return Path(os.environ["NIISA_BIN"])
    if not Path(CARGO).exists():
        pytest.skip("Rust toolchain not installed")
    subprocess.run([CARGO, "build", "--release", "-q"], cwd=CRATE, check=True)
    return BINARY


def top(dim, leaf):
    """The ancestor of a leaf covering the most leaves."""
    return max(dim.ancestor_weights(leaf), key=lambda e: (len(dim.leaf_set_under(e)), -e))


def make_ops(model, data, rng, steps, dump_every=25, hot=0):
    """With hot > 0, that many summary totals (every dimension at its top but one or two) are
    also read again and again, as report reads are: the reads a view is worth building for.
    Without them every read shape is new, and sizing views correctly builds none."""
    finance, fx = model.cube("Finance"), model.cube("FX")
    existing = sorted(data["Finance"])
    fx_cells = sorted(data["FX"])
    every_element = [list(range(len(d.elements))) for d in finance.dims]
    hot_totals = []
    for _ in range(hot):
        base = rng.choice(existing)
        keep = set(rng.sample(range(len(base)), rng.randint(1, 2)))
        hot_totals.append(tuple(e if p in keep else top(d, e) for p, (d, e) in enumerate(zip(finance.dims, base))))
    ops = []
    for step in range(steps):
        if hot_totals and rng.random() < 0.25:
            ops.append(("r", "Finance", rng.choice(hot_totals), None))
            continue
        roll = rng.random()
        if roll < 0.12 and fx_cells:
            coord = rng.choice(fx_cells)
            ops.append(("w", "FX", coord, Decimal(rng.randint(0, 2_000_000)).scaleb(-6)))
        elif roll < 0.6:
            if rng.random() < 0.7:
                coord = rng.choice(existing)
            else:
                coord = tuple(rng.choice(d.leaf_ids) for d in finance.dims)
            try:
                finance.check_input(coord, None)
            except DataError:
                continue
            scale = finance.cell_type(coord).scale
            value = 0 if rng.random() < 0.1 else rng.randint(-10**7, 10**7)
            ops.append(("w", "Finance", coord, Decimal(value).scaleb(-scale)))
        elif rng.random() < 0.5:
            coord = tuple(rng.choice(e) for e in every_element)
            ops.append(("r", "Finance", coord, None))
        else:
            # A total above a cell that holds data, with each dimension rolled up to a random ancestor.
            base = rng.choice(existing)
            coord = tuple(
                rng.choice(sorted(d.ancestor_weights(e))) if rng.random() < 0.6 else e
                for d, e in zip(finance.dims, base)
            )
            ops.append(("r", "Finance", coord, None))
        if step % dump_every == dump_every - 1:
            ops.append(("dump", "Finance", None, None))
            ops.append(("dump", "FX", None, None))
    ops.append(("dump", "Finance", None, None))
    return ops


def run_rust(binary, engine_dir, model, ops, tmp_path, adapt_every=0, budget=None, prefer_views=False):
    """Replay ops through the Rust engine. With adapt_every, views are re-chosen every that
    many ops and built in the background, and the replay must have built and dropped views
    for the run to count. A budget (a percentage of the configured report views' bytes)
    must never be exceeded, and must have changed some decisions; under a tight budget
    nothing may fit, so views need not have been added."""
    index = {name: i for i, name in enumerate(model.cubes)}
    path = tmp_path / "ops.jsonl"
    with open(path, "w") as handle:
        for kind, cube, coord, value in ops:
            if kind == "w":
                handle.write(json.dumps({"w": [[index[cube], list(coord), format(value, "f")]]}) + "\n")
            elif kind == "r":
                handle.write(json.dumps({"r": [index[cube], list(coord)]}) + "\n")
            else:
                handle.write(json.dumps({"dump": index[cube]}) + "\n")
    env = {**os.environ, "NIISA_ADAPT_EVERY": str(adapt_every)}
    if prefer_views:
        env["NIISA_PREFER_VIEWS"] = "1"
    if budget is not None:
        env["NIISA_VIEW_BUDGET_PCT"] = str(budget)
    out = subprocess.run([str(binary), "verify", str(engine_dir), str(path)],
                         capture_output=True, text=True, check=True, env=env)
    if adapt_every:
        counts = [line.split() for line in out.stderr.splitlines() if line.startswith("adapt:")]
        assert sum(int(c[1]) for c in counts) > 0, out.stderr[-500:]
        if budget is None:
            assert sum(int(c[3]) for c in counts) > 0, out.stderr[-500:]
        else:
            # Views never outgrow the budget, and the budget changed some decisions.
            limit = int(next(line for line in out.stderr.splitlines() if line.startswith("budget:")).split()[1])
            assert max(int(c[8]) for c in counts) <= limit, out.stderr[-500:]
            assert sum(int(c[10]) for c in counts) > 0, out.stderr[-500:]
    return [json.loads(line) for line in out.stdout.splitlines()]


def same(rust_value, py_value):
    if py_value is None or rust_value is None:
        return py_value is None and rust_value is None
    if isinstance(py_value, float) or isinstance(rust_value, float):
        return rust_value == pytest.approx(float(py_value), rel=1e-12, abs=1e-15)
    return Decimal(rust_value) == py_value


def compare(model, oracle, ops, results):
    non_empty_reads = dumped = 0
    for (kind, cube, coord, value), result in zip(ops, results):
        if kind == "w":
            assert result.get("ok"), result
            oracle.write(cube, coord, value)
        elif kind == "r":
            expected = oracle.value(cube, coord)
            assert same(result["v"], expected), (model.cube(cube).names(coord), result["v"], expected)
            non_empty_reads += expected is not None
        else:
            c = model.cube(cube)
            leaf = oracle.leaf_cells(cube)
            expected = {k: v for k, v in (leaf.items() if isinstance(leaf, dict) else leaf)
                        if v is not None and c.cell_type(k).kind == "fixed"}
            got = {tuple(k): v for k, v in result["cells"]}
            assert set(got) == set(expected), (cube, len(got), len(expected), list(set(got) ^ set(expected))[:3])
            for k, v in expected.items():
                assert same(got[k], v), (c.names(k), got[k], v)
            dumped += len(expected)
    # Guard against a vacuous pass: the script must have compared real values.
    assert non_empty_reads >= 10 and dumped > 0, (non_empty_reads, dumped)


# A tenth of the configured views' bytes, tight enough to bind on every model.
ADAPT = pytest.mark.parametrize("adapt_every,budget", [(0, None), (7, None), (7, 10)],
                                ids=["fixed-views", "adaptive-views", "adaptive-budget"])


@ADAPT
def test_hand_built_model_matches_full_recompute(binary, tmp_path, adapt_every, budget):
    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(MODEL))
    rows = ["Entity,Account,Department,Time,Scenario,Currency,Measure,value"]
    rows += [f"{e},{a},{d},{t},Actual,{c},Local Amt,{v}" for e, a, d, t, c, v in FINANCE_INPUTS]
    (tmp_path / "data" / "Finance.csv").write_text("\n".join(rows) + "\n")
    fx_rows = ["Currency,Time,FX Measure,value"] + [f"{c},{t},Rate,{v}" for c, t, v in FX_INPUTS]
    (tmp_path / "data" / "FX.csv").write_text("\n".join(fx_rows) + "\n")
    engine_dir = export_dir(tmp_path)
    model, data = load_model_dir(tmp_path)
    ops = make_ops(model, data, random.Random(3), 300, dump_every=10)
    results = run_rust(binary, engine_dir, model, ops, tmp_path, adapt_every, budget)
    compare(model, Evaluator(model, data), ops, results)


def mixed_precision_model(units=10, price=12):
    """The hand-built model plus a fixed(units) quantity and a fixed(price) price in the Finance
    cube, next to amounts above a million (fixed(12) stores at most 18 digits, so 999999.99...), a rule
    that multiplies them, and a Statistics total that mixes their scales with Headcount's. With
    scales 4 and 6, the stored views mix scales 2 to 6 and convert values as they go; with 10
    and 12 they mix too widely and are not built."""
    import copy

    doc = copy.deepcopy(MODEL)
    account = next(d for d in doc["dimensions"] if d["name"] == "Account")
    pnl = account["hierarchies"]["P&L"]
    pnl.insert(pnl.index("      Services") + 1, "      Units Value")
    account["hierarchies"]["Statistics"] += ["  Units", "  Unit Price"]
    account["elements"].update({"Units": {"type": f"fixed({units})"}, "Unit Price": {"type": f"fixed({price})"}})
    doc["cubes"][0]["rules"] = doc["cubes"][0]["rules"] + [
        "rule units_value at leaf_only: [Units Value, Local Amt] = [Units, Local Amt] * [Unit Price, Local Amt]"]
    inputs = list(FINANCE_INPUTS) + [
        ("AU01", "Units", "Ops", "Jan", "AUD", "1234." + "567890123456"[:units]),
        ("AU01", "Unit Price", "Ops", "Jan", "AUD", "0." + "0012345678901234"[:price]),
        ("NZ01", "Units", "Ops", "Jan", "NZD", "0." + "0" * (units - 1) + "1"),
        ("NZ01", "Unit Price", "Ops", "Jan", "NZD", "9" * (18 - max(price, 2)) + "." + "9" * price),  # the largest value
    ]
    return doc, inputs


@pytest.mark.parametrize("units,price", [(10, 12), (4, 6)], ids=["wide-precision", "moderate-precision"])
@ADAPT
def test_mixed_precision_measures_in_one_cube(binary, tmp_path, adapt_every, budget, units, price):
    doc, inputs = mixed_precision_model(units, price)
    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(doc))
    rows = ["Entity,Account,Department,Time,Scenario,Currency,Measure,value"]
    rows += [f"{e},{a},{d},{t},Actual,{c},Local Amt,{v}" for e, a, d, t, c, v in inputs]
    (tmp_path / "data" / "Finance.csv").write_text("\n".join(rows) + "\n")
    fx_rows = ["Currency,Time,FX Measure,value"] + [f"{c},{t},Rate,{v}" for c, t, v in FX_INPUTS]
    (tmp_path / "data" / "FX.csv").write_text("\n".join(fx_rows) + "\n")
    engine_dir = export_dir(tmp_path)
    model, data = load_model_dir(tmp_path)
    ops = make_ops(model, data, random.Random(11), 300, dump_every=10)
    # Totals that mix scales, read every so often: Statistics (1, 12 and 16) and Revenue with the rule cells.
    finance = model.cube("Finance")
    stat = finance.coord({"Entity": "Group", "Account": "Statistics", "Department": "All Departments", "Time": "FY",
                          "Scenario": "Actual", "Currency": "All Currencies", "Measure": "Local Amt"})
    rev = finance.coord({"Entity": "Group", "Account": "Revenue", "Department": "All Departments", "Time": "FY",
                         "Scenario": "Actual", "Currency": "All Currencies", "Measure": "Local Amt"})
    ops = [op for i, o in enumerate(ops) for op in ([o, ("r", "Finance", stat, None), ("r", "Finance", rev, None)] if i % 20 == 0 else [o])]
    results = run_rust(binary, engine_dir, model, ops, tmp_path, adapt_every, budget)
    compare(model, Evaluator(model, data), ops, results)


@pytest.mark.parametrize("mixed", [None, (10, 12), (4, 6)], ids=["hand-built", "wide-precision", "moderate-precision"])
def test_totals_read_from_views_match(binary, tmp_path, mixed):
    """Every total a report view can answer is read from the view, including views that mix
    scales (Headcount at fixed(1) with amounts at fixed(2)) and so convert values as they go."""
    doc, inputs = mixed_precision_model(*mixed) if mixed else (MODEL, FINANCE_INPUTS)
    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(doc))
    rows = ["Entity,Account,Department,Time,Scenario,Currency,Measure,value"]
    rows += [f"{e},{a},{d},{t},Actual,{c},Local Amt,{v}" for e, a, d, t, c, v in inputs]
    (tmp_path / "data" / "Finance.csv").write_text("\n".join(rows) + "\n")
    fx_rows = ["Currency,Time,FX Measure,value"] + [f"{c},{t},Rate,{v}" for c, t, v in FX_INPUTS]
    (tmp_path / "data" / "FX.csv").write_text("\n".join(fx_rows) + "\n")
    engine_dir = export_dir(tmp_path)
    model, data = load_model_dir(tmp_path)
    ops = make_ops(model, data, random.Random(7), 300, dump_every=50)
    results = run_rust(binary, engine_dir, model, ops, tmp_path, prefer_views=True)
    compare(model, Evaluator(model, data), ops, results)


SLOW = pytest.mark.skipif(not os.environ.get("NIISA_SLOW"), reason="set NIISA_SLOW=1 (several minutes)")


@pytest.mark.parametrize("preset,cells,steps,seed", [
    ("tiny", None, 400, 1),
    pytest.param("standard", 30_000, 120, 2, marks=SLOW),
    pytest.param("deep_wide", 30_000, 120, 3, marks=SLOW)])
@ADAPT
def test_generated_models_match_reference(binary, tmp_path, preset, cells, steps, seed, adapt_every, budget):
    generate(preset, tmp_path / "m", cells=cells, seed=13)
    engine_dir = export_dir(tmp_path / "m")
    model, data = load_model_dir(tmp_path / "m")
    ops = make_ops(model, data, random.Random(seed), steps, dump_every=100, hot=3 if adapt_every else 0)
    results = run_rust(binary, engine_dir, model, ops, tmp_path, adapt_every, budget)
    compare(model, IncrementalEngine(model, data), ops, results)
