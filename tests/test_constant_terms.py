# SPDX-License-Identifier: AGPL-3.0-only
"""Leaf rules with constant terms: which cells exist, and leaves and totals agreeing.

A rule cell exists where its rule's condition holds: the same-cube references drive it, and
constants and cross-cube references neither drive it nor stop it. So `[Local Amt] - 1` exists
where Local Amt is non-empty (499.00 beside 500.00, and empty, not -1, beside an empty Local
Amt), and a rule with no same-cube reference calculates no leaf cells. Totals sum exactly the
cells that exist, so a direct read, explain_cell and the totals above agree.

Hand-worked values with CONSTANT_RULES ahead of the usual rules (AUD rate 1, NZD Jan 0.5):
  AU01 Jan AUD
    Services   Ops         500 * 1 - 1                       =  499.00
    Materials  Ops         min(300, 350) + 6                 =  306.00
    Sales      Sales Dept  1000 + 2/1000 + 1 = 1001.002      = 1001.00
    Salaries   Sales Dept  (200 - 1) * 3                     =  597.00
    Salaries   Ops         (100 - 1) * 1                     =   99.00
    Salaries   Corporate   no salaries: empty (not (0 - 1) * 2)
    Headcount  Reporting   headcount + salaries - 1: Sales Dept 202.0, Ops 100.0, Corporate 1.0
    Revenue 1500.00, COGS 306.00, Gross Margin 1194.00, Opex 696.00 + 100.00 allocated, EBITDA 398.00
  NZ01 Jan NZD
    Sales      Sales Dept  1000.33 + 2/1000.33 + 0.5          = 1000.83
    Materials  Ops         min(400 * 0.5, 350) + 6           =  206.00
    EBITDA 1000.83 - 206.00 = 794.83; Group EBITDA 1192.83
"""

import copy
from decimal import Decimal

import pytest

from conftest import CONSTANT_RULES, MODEL, build, cell
from niisa_ref.evaluator import Evaluator
from niisa_ref.incremental import IncrementalEngine

D = Decimal


def constant_doc(rules=CONSTANT_RULES):
    doc = copy.deepcopy(MODEL)
    doc["cubes"][0]["rules"] = list(rules) + doc["cubes"][0]["rules"]
    return doc


def engines(rules=CONSTANT_RULES, driver_choice="cheapest"):
    model, oracle = build(constant_doc(rules))
    data = {name: dict(state.inputs) for name, state in oracle.states.items()}
    return model, oracle, IncrementalEngine(model, data, driver_choice=driver_choice)


def rep(entity, account, dept="All Departments", month="Jan", ccy="All Currencies"):
    return cell(entity, account, dept, month, ccy)


def local(entity, account, dept, month="Jan", ccy="AUD"):
    return cell(entity, account, dept, month, ccy, "Local Amt")


EXPECTED = [  # (cell, value) in both engines
    (rep("AU01", "Services", "Ops", ccy="AUD"), D("499.00")),
    (rep("AU01", "Services", "Sales Dept", ccy="AUD"), None),  # Local Amt empty: the cell does not exist
    (rep("AU01", "Materials", "Ops", ccy="AUD"), D("306.00")),
    (rep("NZ01", "Materials", "Ops", ccy="NZD"), D("206.00")),
    (rep("AU01", "Sales", "Sales Dept", ccy="AUD"), D("1001.00")),
    (rep("NZ01", "Sales", "Sales Dept", ccy="NZD"), D("1000.83")),
    (rep("AU01", "Salaries", "Sales Dept", ccy="AUD"), D("597.00")),
    (rep("AU01", "Salaries", "Ops", ccy="AUD"), D("99.00")),
    (rep("AU01", "Salaries", "Corporate", ccy="AUD"), None),  # headcount 2 but no salaries
    (rep("AU01", "Allocated Overhead", "Ops", ccy="AUD"), D("16.67")),
    # pool_flat reads only FX, so FX's rates drive it (4b.0; it made no cells before): rate 1 * 2 + 1
    (local("AU01", "Shared Services Pool", "Ops"), D("3.00")),
    # heads_plus: headcount + salaries - 1, where either is non-empty
    (rep("AU01", "Headcount", "Sales Dept", ccy="AUD"), D("202.0")),
    (rep("AU01", "Headcount", "Corporate", ccy="AUD"), D("1.0")),  # headcount 2, no salaries
    (rep("NZ01", "Headcount", "Ops", ccy="NZD"), D("1.0")),
    (rep("NZ01", "Headcount", "Sales Dept", ccy="NZD"), None),  # neither: empty, not -1.0
    (rep("Group", "Headcount"), D("304.0")),  # 202.0 + 100.0 + 1.0 + 1.0
    (rep("AU01", "Services"), D("499.00")),
    (rep("Group", "Services"), D("499.00")),
    (rep("Group", "Revenue"), D("2500.83")),
    (rep("AU01", "Revenue"), D("1500.00")),
    (rep("AU01", "COGS"), D("306.00")),
    (rep("AU01", "Gross Margin"), D("1194.00")),
    (rep("AU01", "Opex"), D("796.00")),
    (rep("AU01", "EBITDA"), D("398.00")),
    (rep("NZ01", "EBITDA"), D("794.83")),
    (rep("Group", "EBITDA"), D("1192.83")),
    # Ops and Corporate: Services 499.00 - Materials (306.00 + 206.00) - Salaries 99.00 - allocated (16.67 + 33.33)
    (rep("Group", "EBITDA", "Back Office"), D("-162.00")),
    (rep("Group", "Salaries", month="FY"), D("696.00")),
    # The 100.00 input plus pool_flat's cells: 2 entities x (AUD 1 * 2 + 1 = 3.00, NZD 0.5 * 2 + 1 = 2.00)
    (local("Group", "Shared Services Pool", "All Departments", ccy="All Currencies"), D("110.00")),
]


@pytest.mark.parametrize("driver_choice", ["cheapest", "first", "last"])
def test_constant_terms_exact_values(driver_choice):
    _, oracle, engine = engines(driver_choice=driver_choice)
    for names, value in EXPECTED:
        assert oracle.read("Finance", names) == value, names
        assert engine.read("Finance", names) == value, names


def test_float_leaf_rule_with_a_constant_exists_where_its_reference_does():
    _, oracle, engine = engines()
    for ev in (oracle, engine):
        # Gross Margin at AU01 Sales Dept is Sales alone, so the ratio is 1, plus 1.
        assert ev.read("Finance", rep("AU01", "Margin %", "Sales Dept", ccy="AUD")) == 2.0
        assert ev.read("Finance", rep("AU01", "Margin %", "Ops", ccy="AUD")) == float(D("193.00") / D("499.00") + 1)
        # No gross margin at Corporate: empty, not 0 + 1.
        assert ev.read("Finance", rep("AU01", "Margin %", "Corporate", ccy="AUD")) is None
        # A rule of constants alone covers its target since 4b.0 (it calculated no leaf cells
        # before); float totals still come from margin_pct.
        assert ev.read("Finance", local("AU01", "Margin %", "Sales Dept")) == 0.25
        assert ev.read("Finance", rep("AU01", "Margin %")) == float(D("1194.00") / D("1500.00"))


def test_leaf_cells_and_totals_agree():
    """Every total is the weighted sum of the leaf cells that exist (leaf_cells lists them)."""
    model, oracle, engine = engines()
    finance = model.cube("Finance")
    leaves = dict(oracle.leaf_cells("Finance"))
    assert engine.leaf_cells("Finance") == leaves
    for names, _ in EXPECTED:
        coord = finance.coord(names)
        if finance.is_leaf_coord(coord) or finance.cell_type(coord).kind != "fixed":
            continue
        weights = [d.leaves_under(e) for d, e in zip(finance.dims, coord)]
        total = D(0)
        for leaf, value in leaves.items():
            factor = 1
            for p, w in enumerate(weights):
                factor *= w.get(leaf[p], 0)
            total += value * factor if factor else 0
        assert oracle.read("Finance", names) == (total or None), names


def test_explain_matches_the_read():
    _, oracle, _ = engines()
    explained = oracle.explain("Finance", rep("AU01", "Services", "Ops", ccy="AUD"))
    assert explained["value"] == D("499.00") and explained["formula"].endswith("= 499.00")
    explained = oracle.explain("Finance", rep("AU01", "Services", "Sales Dept", ccy="AUD"))
    assert explained["value"] is None and explained["formula"] == "Services, Reporting Amt = [Local Amt] empty * [FX: Rate] 1 - 1 = empty"
    explained = oracle.explain("Finance", rep("Group", "Services"))
    assert explained["value"] == D("499.00") and explained["contributing_leaf_cells"] == 1


@pytest.mark.parametrize("driver_choice", ["cheapest", "first", "last"])
def test_writes_create_and_remove_constant_term_cells(driver_choice):
    model, oracle, engine = engines(driver_choice=driver_choice)
    finance = model.cube("Finance")

    def write(names, value):
        coord = finance.coord(names)
        oracle.write("Finance", coord, value)
        engine.write("Finance", coord, value)

    def both(names):
        a, b = oracle.read("Finance", names), engine.read("Finance", names)
        assert a == b, names
        return a

    for names, _ in EXPECTED:  # warm stored totals and cached results
        engine.read("Finance", names)
    # A first value creates the cell; the total above includes it at once.
    write(local("AU01", "Services", "Sales Dept"), D("50.00"))
    assert both(rep("AU01", "Services", "Sales Dept", ccy="AUD")) == D("49.00")
    assert both(rep("Group", "Services")) == D("548.00")
    assert both(rep("Group", "EBITDA")) == D("1241.83")
    # Salaries at Corporate needs both factors: salaries alone are not enough until headcount is there.
    write(local("AU01", "Salaries", "Corporate"), D("10.00"))
    assert both(rep("AU01", "Salaries", "Corporate", ccy="AUD")) == D("18.00")
    write(local("AU01", "Headcount", "Corporate"), None)
    assert both(rep("AU01", "Salaries", "Corporate", ccy="AUD")) is None
    assert both(rep("AU01", "Salaries")) == D("696.00")
    write(local("AU01", "Headcount", "Corporate"), D("4"))
    assert both(rep("AU01", "Salaries", "Corporate", ccy="AUD")) == D("36.00")
    # Clearing the reference removes the cell, so the -1 does not linger in the totals.
    write(local("AU01", "Services", "Ops"), None)
    write(local("AU01", "Services", "Sales Dept"), None)
    assert both(rep("AU01", "Services", "Ops", ccy="AUD")) is None
    assert both(rep("Group", "Services")) is None
    # A cross-cube rate change reaches cells that exist and creates none.
    oracle.write("FX", model.cube("FX").coord({"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}), D("0.8"))
    engine.write("FX", model.cube("FX").coord({"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}), D("0.8"))
    assert both(rep("NZ01", "Materials", "Ops", ccy="NZD")) == D("326.00")
    assert both(rep("NZ01", "Sales", "Sales Dept", ccy="NZD")) == D("1001.13")
    assert both(rep("NZ01", "Services", "Ops", ccy="NZD")) is None
    assert engine.leaf_cells("Finance") == dict(oracle.leaf_cells("Finance"))


def test_documented_example():
    """The rule from the bug report: 499.00 read directly, in explain_cell and in the total."""
    doc = constant_doc(["rule nested at leaf_only: [Services, Reporting Amt] = [Local Amt] - 1"])
    model, oracle = build(doc)
    engine = IncrementalEngine(model, {n: dict(s.inputs) for n, s in oracle.states.items()})
    for ev in (oracle, engine):
        assert ev.read("Finance", rep("AU01", "Services", "Ops", ccy="AUD")) == D("499.00")
        assert ev.read("Finance", rep("AU01", "Services", "Corporate", ccy="AUD")) is None
        assert ev.read("Finance", rep("Group", "Revenue")) == D("1999.16")  # 1000.00 + 499.00 + 500.16
    assert Evaluator(model, {n: dict(s.inputs) for n, s in oracle.states.items()}).explain(
        "Finance", rep("AU01", "Services", "Ops", ccy="AUD"))["value"] == D("499.00")
