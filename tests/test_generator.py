# SPDX-License-Identifier: AGPL-3.0-only
"""Generator checks, plus a differential test of the evaluator against DuckDB SQL."""

import json
import random

import duckdb
import pyarrow.parquet as pq
import pytest

from niisa_ref import Model, load_evaluator
from niisa_ref.generator import generate


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    out = tmp_path_factory.mktemp("tiny")
    manifest = generate("tiny", out, seed=11)
    return out, manifest


def test_tiny_manifest_and_shape(tiny):
    out, manifest = tiny
    assert manifest["finance_input_cells"] == 1500
    model = Model.load(out)
    assert len(model.cube("Finance").dims) == 7


def test_no_duplicate_coordinates(tiny):
    out, _ = tiny
    path = str(out / "data" / "Finance.parquet")
    total, distinct = duckdb.sql(
        f"select count(*), count(distinct (Entity, Account, Department, Time, Scenario, Currency, Measure)) from '{path}'"
    ).fetchall()[0]
    assert total == distinct


def test_generation_is_deterministic(tmp_path):
    generate("tiny", tmp_path / "a", seed=3)
    generate("tiny", tmp_path / "b", seed=3)
    a = pq.read_table(tmp_path / "a" / "data" / "Finance.parquet")
    b = pq.read_table(tmp_path / "b" / "data" / "Finance.parquet")
    assert a.equals(b)
    assert (tmp_path / "a" / "model.json").read_text() == (tmp_path / "b" / "model.json").read_text()


@pytest.mark.parametrize("preset,dims,depth", [("standard", 8, 8), ("deep_wide", 12, 12)])
def test_large_presets_build_with_small_cell_counts(tmp_path, preset, dims, depth):
    manifest = generate(preset, tmp_path, cells=30_000, seed=5)
    model = Model.load(tmp_path)
    finance = model.cube("Finance")
    assert len(finance.dims) == dims
    assert max(d.depth() for d in finance.dims) == depth
    assert manifest["finance_input_cells"] == 30_000


def test_deep_wide_has_ragged_and_alternate_hierarchies(tmp_path):
    generate("deep_wide", tmp_path, cells=30_000, seed=5)
    model = Model.load(tmp_path)
    product = model.dimensions["Product"]
    assert "Brand" in product.hierarchies
    leaf_depths, stack = set(), [(product.hierarchies["Main"], 1)]
    while stack:  # walk the Main hierarchy from its root
        eid, depth = stack.pop()
        children = product.elements[eid].children
        if not children:
            leaf_depths.add(depth)
        stack.extend((c, depth + 1) for c, _ in children)
    assert len(leaf_depths) > 3  # ragged: leaves at many depths
    reorganised = sum(1 for d in ("Entity", "Department", "Product") if len(model.dimensions[d].hierarchies) > 1)
    assert reorganised == 3


def test_evaluator_matches_duckdb_on_input_consolidations(tiny):
    """Weighted totals of Local Amt from the evaluator equal a SQL join over closure tables."""
    out, _ = tiny
    ev = load_evaluator(out)
    finance = ev.model.cube("Finance")
    con = duckdb.connect()
    con.execute(f"create view f as select * from '{out / 'data' / 'Finance.parquet'}'")
    for dim in finance.dims:
        rows = [(dim.elements[a].name, dim.elements[l].name, w)
                for a in range(len(dim.elements)) for l, w in dim.leaves_under(a).items()]
        con.execute(f'create table "c_{dim.name}" (anc varchar, leaf varchar, w integer)')
        con.executemany(f'insert into "c_{dim.name}" values (?, ?, ?)', rows)
    joins = " ".join(f'join "c_{d.name}" on "c_{d.name}".leaf = f."{d.name}"' for d in finance.dims)
    weight = " * ".join(f'"c_{d.name}".w' for d in finance.dims)
    where = " and ".join(f'"c_{d.name}".anc = ?' for d in finance.dims)
    sql = f"select sum(f.value * {weight}) from f {joins} where {where}"

    rng = random.Random(1)
    measure = finance.dims[finance.dim_index("Measure")]
    checked = 0
    for _ in range(40):
        names = {}
        for dim in finance.dims:
            if dim is measure:
                names[dim.name] = "Local Amt"
            else:
                pool = [e.name for e in dim.elements if e.name not in ("Margin %",)]
                names[dim.name] = rng.choice(pool)
        coord = finance.coord(names)
        rule = any(r.matches(coord, finance.is_leaf_coord(coord)) for r in finance.rules)
        if rule:
            continue
        expected = con.execute(sql, [names[d.name] for d in finance.dims]).fetchone()[0]
        got = ev.value("Finance", coord)
        assert (got or 0) == (expected or 0), names
        checked += 1
    assert checked >= 20


def test_rule_driven_totals_equal_sum_of_rule_leaves(tiny):
    out, _ = tiny
    ev = load_evaluator(out)
    finance = ev.model.cube("Finance")
    top = {d.name: d.elements[next(iter(d.hierarchies.values()))].name if d.hierarchies else d.elements[0].name
           for d in finance.dims}
    top.update(Account="EBITDA", Measure="Reporting Amt", Scenario="Actual")
    account = finance.dims[finance.dim_index("Account")]
    weights = account.leaves_under(account.resolve("EBITDA").id)
    measure_pos, account_pos, scenario_pos = (finance.dim_index(n) for n in ("Measure", "Account", "Scenario"))
    expected = sum(
        v * weights[c[account_pos]]
        for c, v in ev.leaf_cells("Finance")
        if c[account_pos] in weights
        and finance.dims[measure_pos].elements[c[measure_pos]].name == "Reporting Amt"
        and finance.dims[scenario_pos].elements[c[scenario_pos]].name == "Actual"
    )
    assert ev.read("Finance", top) == expected
    assert expected > 0


def test_too_few_cells_is_explained(tmp_path):
    with pytest.raises(ValueError, match="at least 27,648 cells"):
        generate("standard", tmp_path, cells=1_000)
