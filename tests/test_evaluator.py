# SPDX-License-Identifier: AGPL-3.0-only
"""Hand-calculated expectations for the reference evaluator on the hand-built model.

AU01 January, reporting currency AUD (rate 1):
  Revenue 1500.00 (Sales 1000 + Services 500), COGS 300.00, Gross Margin 1200.00
  Pool 100.00 allocated by headcount 3:1:2 -> Sales Dept 50.00, Ops 16.67, Corporate 33.33
  Opex = Salaries 300.00 + Allocated 100.00 = 400.00, EBITDA 800.00
NZ01 January, NZD rate 0.5:
  Sales 1000.33 * 0.5 = 500.165 -> 500.16 (half-even), Materials 200.00, EBITDA 300.16
"""

from decimal import Decimal

import pytest

from conftest import RULES, cell, model_doc
from niisa_ref import Evaluator, Model

D = Decimal


def test_input_cell_reads_back(ev):
    assert ev.read("Finance", cell("AU01", "Sales", "Sales Dept", ccy="AUD", measure="Local Amt")) == D("1000.00")


def test_fx_rule_materialises_reporting_amount(ev):
    assert ev.read("Finance", cell("AU01", "Sales", "Sales Dept", ccy="AUD")) == D("1000.00")
    assert ev.read("Finance", cell("NZ01", "Materials", "Ops", ccy="NZD")) == D("200.00")


def test_fx_rule_rounds_half_even(ev):
    # 1000.33 * 0.5 = 500.165; half-even gives 500.16 where half-up would give 500.17.
    assert ev.read("Finance", cell("NZ01", "Sales", "Sales Dept", ccy="NZD")) == D("500.16")


def test_rule_chain_allocation_reads_translated_pool(ev):
    def alloc(dept):
        return ev.read("Finance", cell("AU01", "Allocated Overhead", dept, ccy="AUD"))

    assert (alloc("Sales Dept"), alloc("Ops"), alloc("Corporate")) == (D("50.00"), D("16.67"), D("33.33"))
    assert ev.read("Finance", cell("AU01", "Allocated Overhead", ccy="AUD")) == D("100.00")


def test_allocation_without_pool_is_empty(ev):
    # NZ01 has headcount but no pool, so nothing is allocated.
    assert ev.read("Finance", cell("NZ01", "Allocated Overhead", "Ops", ccy="NZD")) is None


def test_consolidation_with_negative_weights(ev):
    assert ev.read("Finance", cell("AU01", "Gross Margin")) == D("1200.00")
    assert ev.read("Finance", cell("AU01", "Opex")) == D("400.00")
    assert ev.read("Finance", cell("AU01", "EBITDA")) == D("800.00")
    assert ev.read("Finance", cell("NZ01", "EBITDA")) == D("300.16")
    assert ev.read("Finance", cell("Group", "EBITDA")) == D("1100.16")


def test_consolidation_over_time_and_alternate_hierarchy(ev):
    assert ev.read("Finance", cell("AU01", "Revenue", month="FY")) == D("3500.00")
    # Back Office = Ops + Corporate: Salaries 100 + allocated 16.67 + 33.33.
    assert ev.read("Finance", cell("AU01", "Opex", "Back Office")) == D("150.00")
    assert ev.read("Finance", cell("AU01", "Opex", "Front Office")) == D("250.00")


def test_local_amounts_consolidate_without_allocation(ev):
    # Allocation exists only in Reporting Amt, so local EBITDA is 1500 - 300 - 300.
    assert ev.read("Finance", cell("AU01", "EBITDA", measure="Local Amt")) == D("900.00")


def test_ratio_is_computed_from_totals_not_summed(ev):
    expected = float(D("1500.16") / D("2000.16"))
    assert ev.read("Finance", cell("Group", "Margin %")) == pytest.approx(expected, rel=1e-12)
    assert ev.read("Finance", cell("AU01", "Margin %")) == pytest.approx(0.8)


def test_ratio_at_leaf_level(ev):
    assert ev.read("Finance", cell("AU01", "Margin %", "Ops", ccy="AUD")) == pytest.approx(200 / 500)


def test_headcount_uses_its_own_type(ev):
    assert ev.read("Finance", cell("AU01", "Headcount", ccy="All Currencies", measure="Local Amt")) == D("6.0")


def test_float_cells_do_not_consolidate_without_rule():
    # Drop the margin rule and confirm totals of a float measure are empty rather than summed.
    doc = model_doc()
    doc["cubes"][0]["rules"] = RULES[:2]
    model = Model.from_dict(doc)
    finance = model.cube("Finance")
    coord = finance.coord(cell("AU01", "Margin %", "Ops", ccy="AUD"))
    total = finance.coord(cell("AU01", "Margin %"))
    evaluator = Evaluator(model, {"Finance": {coord: D("0.5")}, "FX": {}})
    assert evaluator.value("Finance", coord) == 0.5
    assert evaluator.value("Finance", total) is None


def test_empty_cells_and_unknown_combinations(ev):
    assert ev.read("Finance", cell("NZ01", "Services", "Corporate", ccy="NZD")) is None


def test_explain_rule_cell(ev):
    result = ev.explain("Finance", cell("NZ01", "Sales", "Sales Dept", ccy="NZD"))
    assert result["source"] == "rule" and result["rule"] == "fx_reporting"
    assert [i["value"] for i in result["inputs"]] == [D("1000.33"), D("0.5")]
    assert result["value"] == D("500.16")


def test_explain_consolidation(ev):
    result = ev.explain("Finance", cell("AU01", "Opex"))
    assert result["source"] == "consolidation"
    assert result["contributing_leaf_cells"] == 5
    assert result["top_contributors"][0]["value"] == D("200.00")


def test_leaf_cells_lists_inputs_and_rule_results(ev):
    cells = dict(ev.leaf_cells("Finance"))
    finance = ev.model.cube("Finance")
    assert cells[finance.coord(cell("AU01", "Allocated Overhead", "Ops", ccy="AUD"))] == D("16.67")
    assert all(v is not None for v in cells.values())


def test_aliases_resolve(ev):
    assert ev.read("Finance", cell("AU01", "fte", "Ops", ccy="AUD", measure="Local Amt")) == D("1.0")
