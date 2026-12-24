# SPDX-License-Identifier: AGPL-3.0-only
"""Targeted invalidation cases for the incremental engine, one per known hazard.

Each test warms the caches by reading, writes, and then checks hand-worked values and that every
leaf cell and every watched total matches the reference evaluator recomputed from scratch.
"""

from decimal import Decimal

import pytest

from conftest import build, cell
from niisa_ref.incremental import IncrementalEngine

D = Decimal
WATCH = [
    cell(entity, account, dept, month)
    for entity in ("Group", "AU01", "NZ01")
    for account in ("EBITDA", "Gross Margin", "Opex", "Allocated Overhead", "Margin %")
    for dept in ("All Departments", "Back Office", "Ops")
    for month in ("Jan", "FY")
] + [cell("Group", "Headcount", month="Jan", measure="Local Amt"), cell("AU01", "Revenue", ccy="AUD", measure="Local Amt")]


def setup(**options):
    model, oracle = build()
    data = {name: dict(state.inputs) for name, state in oracle.states.items()}
    engine = IncrementalEngine(model, data, **options)
    for names in WATCH:
        engine.read("Finance", names)  # warm stored totals and cached rule results
    return model, oracle, engine


def write(model, oracle, engine, cube, names, value):
    coord = model.cube(cube).coord(names)
    oracle.write(cube, coord, value)
    engine.write(cube, coord, value)


def assert_agree(oracle, engine):
    for cube in ("Finance", "FX"):
        assert engine.leaf_cells(cube) == dict(oracle.leaf_cells(cube)), cube
    for names in WATCH:
        assert engine.read("Finance", names) == oracle.read("Finance", names), names


def fx(ccy, month, measure="Rate"):
    return {"Currency": ccy, "Time": month, "FX Measure": measure}


def local(entity, account, dept, month="Jan", ccy="AUD"):
    return cell(entity, account, dept, month, ccy, "Local Amt")


@pytest.fixture(params=["cheapest", "first", "last"])
def env(request):
    return setup(driver_choice=request.param)


def test_initial_state_matches(env):
    _, oracle, engine = env
    assert_agree(oracle, engine)


def test_fx_rate_change_reaches_translated_cells_and_totals(env):
    model, oracle, engine = env
    write(model, oracle, engine, "FX", fx("NZD", "Jan"), "0.6")
    assert engine.read("Finance", cell("NZ01", "Sales", "Sales Dept", ccy="NZD")) == D("600.20")  # 1000.33 * 0.6 = 600.198
    assert engine.read("Finance", cell("NZ01", "EBITDA")) == D("360.20")  # 600.20 - 240.00
    assert_agree(oracle, engine)


def test_headcount_change_reallocates_every_department(env):
    model, oracle, engine = env
    write(model, oracle, engine, "Finance", local("AU01", "Headcount", "Ops"), "3")
    # Headcount 3:3:2 of 8 -> 37.50, 37.50, 25.00
    for dept, expected in (("Sales Dept", "37.50"), ("Ops", "37.50"), ("Corporate", "25.00")):
        assert engine.read("Finance", cell("AU01", "Allocated Overhead", dept, ccy="AUD")) == D(expected)
    assert_agree(oracle, engine)


def test_first_pool_value_creates_allocation_cells(env):
    model, oracle, engine = env
    write(model, oracle, engine, "Finance", local("NZ01", "Shared Services Pool", "Corporate", ccy="NZD"), "50.00")
    # Translated pool 25.00, all NZ01 headcount is in Ops.
    assert engine.read("Finance", cell("NZ01", "Allocated Overhead", "Ops", ccy="NZD")) == D("25.00")
    assert engine.read("Finance", cell("NZ01", "EBITDA")) == D("275.16")
    assert_agree(oracle, engine)


def test_zeroing_the_pool_removes_allocation_cells(env):
    model, oracle, engine = env
    write(model, oracle, engine, "Finance", local("AU01", "Shared Services Pool", "Corporate"), "0")
    finance = model.cube("Finance")
    account = finance.dim_index("Account")
    alloc = finance.dims[account].resolve("Allocated Overhead").id
    assert not [c for c in engine.leaf_cells("Finance") if c[account] == alloc]
    assert engine.read("Finance", cell("AU01", "Opex")) == D("300.00")
    assert_agree(oracle, engine)


def test_allocation_reappears_after_its_input_returns(env):
    """The comeback case: a rule cell that went empty must come back when its input does."""
    model, oracle, engine = env
    write(model, oracle, engine, "Finance", local("AU01", "Headcount", "Ops"), "0")
    assert engine.read("Finance", cell("AU01", "Allocated Overhead", "Ops", ccy="AUD")) is None
    assert_agree(oracle, engine)
    write(model, oracle, engine, "Finance", local("AU01", "Headcount", "Ops"), "5")
    assert engine.read("Finance", cell("AU01", "Allocated Overhead", "Ops", ccy="AUD")) == D("50.00")
    assert_agree(oracle, engine)
    write(model, oracle, engine, "Finance", local("AU01", "Shared Services Pool", "Corporate"), "0")
    write(model, oracle, engine, "Finance", local("AU01", "Shared Services Pool", "Corporate"), "40.00")
    assert engine.read("Finance", cell("AU01", "Allocated Overhead", "Ops", ccy="AUD")) == D("20.00")
    assert_agree(oracle, engine)


def test_rule_chain_from_local_pool_to_ebitda(env):
    model, oracle, engine = env
    write(model, oracle, engine, "Finance", local("AU01", "Shared Services Pool", "Corporate"), "200.00")
    assert engine.read("Finance", cell("AU01", "Allocated Overhead")) == D("200.00")
    assert engine.read("Finance", cell("AU01", "EBITDA")) == D("700.00")
    assert_agree(oracle, engine)


def test_cached_ratio_is_invalidated(env):
    model, oracle, engine = env
    before = engine.read("Finance", cell("Group", "Margin %"))
    write(model, oracle, engine, "Finance", local("NZ01", "Sales", "Sales Dept", ccy="NZD"), "3000.00")
    after = engine.read("Finance", cell("Group", "Margin %"))
    assert after != before
    # NZ01 Sales becomes 1500.00 reported: Revenue 1500 + 1500, Gross Margin 1200 + (1500 - 200).
    assert after == pytest.approx(float(D("2500.00") / D("3000.00")))
    assert_agree(oracle, engine)


def test_rounding_survives_many_deltas(env):
    model, oracle, engine = env
    for value in ("0.01", "1000.33", "333.33", "0.05", "999.99", "12.34"):
        write(model, oracle, engine, "Finance", local("NZ01", "Services", "Ops", ccy="NZD"), value)
        write(model, oracle, engine, "Finance", local("AU01", "Headcount", "Sales Dept"), "7")
        assert_agree(oracle, engine)


def test_alternate_hierarchy_totals_update(env):
    model, oracle, engine = env
    write(model, oracle, engine, "Finance", local("AU01", "Salaries", "Corporate"), "75.00")
    assert engine.read("Finance", cell("AU01", "Opex", "Back Office")) == D("225.00")
    assert_agree(oracle, engine)


def test_unrelated_chunks_keep_cached_results():
    """With chunks keyed by Time, a January write must not invalidate a February ratio."""
    model, oracle, engine = setup(chunk_dims={"Finance": ["Time"], "FX": ["Time"]})
    engine.read("Finance", cell("Group", "Margin %", month="Feb"))
    engine.stats.clear()
    write(model, oracle, engine, "Finance", local("AU01", "Sales", "Ops"), "10.00")
    engine.read("Finance", cell("Group", "Margin %", month="Feb"))
    assert engine.stats["cache_hit"] == 1 and engine.stats["cache_invalidated"] == 0
    engine.read("Finance", cell("Group", "Margin %", month="Jan"))
    assert engine.stats["cache_invalidated"] == 1
    assert_agree(oracle, engine)


def test_totals_are_updated_by_deltas_not_recomputed(env):
    model, oracle, engine = env
    engine.stats.clear()
    write(model, oracle, engine, "Finance", local("AU01", "Salaries", "Ops"), "150.00")
    engine.read("Finance", cell("AU01", "EBITDA"))
    assert engine.stats["delta_push"] > 0 and engine.stats["total_computed"] == 0
    assert_agree(oracle, engine)


def test_nested_cached_ratio_is_invalidated():
    """A cached ratio that reads another cached ratio must inherit its footprint."""
    from conftest import RULES, model_doc

    doc = model_doc()
    doc["dimensions"][1]["elements"]["Margin bps"] = {"type": "float"}
    doc["cubes"][0]["rules"] = RULES + ["rule margin_bps at all_levels: [Margin bps] = [Margin %] * 10000"]
    model, oracle = build(doc)
    data = {name: dict(state.inputs) for name, state in oracle.states.items()}
    engine = IncrementalEngine(model, data)
    bps = cell("Group", "Margin bps")
    assert engine.read("Finance", bps) == pytest.approx(10000 * float(D("1500.16") / D("2000.16")))
    write(model, oracle, engine, "Finance", local("NZ01", "Sales", "Sales Dept", ccy="NZD"), "3000.00")
    assert engine.read("Finance", bps) == pytest.approx(10000 * 2500 / 3000)
    assert engine.read("Finance", bps) == oracle.read("Finance", bps)
