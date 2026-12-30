# SPDX-License-Identifier: AGPL-3.0-only
"""A small hand-built finance model whose expected values are worked out by hand in the tests."""

from __future__ import annotations

import copy
import os
from decimal import Decimal

import pytest

from niisa_ref import Evaluator, Model

# Checkpoints right after the answer, as before Dec 29, so tests know when files are written; the
# ones that test checkpoints giving way to writes set it themselves (test_checkpoints_give_way.py).
os.environ.setdefault("NIISA_CHECKPOINT_QUIET_MS", "0")

RULES = [
    "rule alloc_overhead at leaf_only: [Allocated Overhead, Reporting Amt] = "
    "[Shared Services Pool, Department:Corporate] * safe_div([Headcount, Local Amt, Currency:All Currencies], "
    "[Headcount, Local Amt, Currency:All Currencies, Department:All Departments])",
    "rule fx_reporting at leaf_only: [Reporting Amt, Account:FX Translated] = [Local Amt] * FX![Rate]",
    "rule margin_pct at all_levels: [Margin %] = safe_div([Gross Margin, Reporting Amt], [Revenue, Reporting Amt])",
]

# Rules with constant terms, placed before RULES so they win on their targets. Constants and
# cross-cube references do not drive a rule cell; the same-cube references do. pool_flat and
# margin_flat have no same-cube reference, so they calculate no leaf cells.
CONSTANT_RULES = [
    "rule services_fee at leaf_only: [Services, Reporting Amt] = [Local Amt] * FX![Rate] - 1",
    "rule materials_cap at leaf_only: [Materials, Reporting Amt] = min([Local Amt] * FX![Rate], 350) + 3 * 2",
    "rule sales_plus at leaf_only: [Sales, Reporting Amt] = [Local Amt] + safe_div(2, [Local Amt]) + FX![Rate]",
    "rule salaries_by_head at leaf_only: [Salaries, Reporting Amt] = ([Local Amt] - 1) * [Headcount, Local Amt]",
    # Two references and a constant, on cells no other rule targets: either reference drives it.
    "rule heads_plus at leaf_only: [Headcount, Reporting Amt] = [Local Amt] + [Salaries, Local Amt] - 1",
    "rule margin_leaf at leaf_only: [Margin %, Reporting Amt] = safe_div([Gross Margin], [Revenue]) + 1",
    "rule margin_flat at leaf_only: [Margin %, Local Amt] = 0.25",
    "rule pool_flat at leaf_only: [Shared Services Pool, Local Amt, Department:Ops] = FX![Rate] * 2 + 1",
]

MODEL = {
    "name": "hand_built",
    "dimensions": [
        {"name": "Entity", "hierarchies": {"Legal": ["Group", "  AU01", "  NZ01"]}},
        {
            "name": "Account",
            "hierarchies": {
                "P&L": [
                    "EBITDA",
                    "  Gross Margin",
                    "    Revenue",
                    "      Sales",
                    "      Services",
                    "    -COGS",
                    "      Materials",
                    "  -Opex",
                    "    Salaries",
                    "    Allocated Overhead",
                ],
                "FX Translated": ["FX Translated", "  Sales", "  Services", "  Materials", "  Salaries", "  Shared Services Pool"],
                "Statistics": ["Statistics", "  Headcount"],
            },
            "elements": {
                "Headcount": {"type": "fixed(1)", "aliases": ["FTE"]},
                "Margin %": {"type": "float"},
            },
        },
        {
            "name": "Department",
            "hierarchies": {
                "Organisation": ["All Departments", "  Sales Dept", "  Ops", "  Corporate"],
                "Function": ["All Functions", "  Front Office", "    Sales Dept", "  Back Office", "    Ops", "    Corporate"],
            },
        },
        {"name": "Time", "hierarchies": {"Calendar": ["FY", "  Jan", "  Feb"]}},
        {"name": "Scenario", "elements": ["Actual"]},
        {"name": "Currency", "hierarchies": {"Currencies": ["All Currencies", "  AUD", "  NZD"]}},
        {"name": "Measure", "elements": {"Local Amt": {}, "Reporting Amt": {}}},
        {"name": "FX Measure", "elements": {"Rate": {"type": "fixed(6)"}, "Closing Rate": {"type": "fixed(6)"}}},
    ],
    "cubes": [
        {"name": "Finance", "dimensions": ["Entity", "Account", "Department", "Time", "Scenario", "Currency", "Measure"],
         "type_dimensions": ["Account", "Measure"], "rules": RULES},
        {"name": "FX", "dimensions": ["Currency", "Time", "FX Measure"], "type_dimensions": ["FX Measure"]},
    ],
}

# RULES in format 1: levels in words, '/' for safe_div, rules as objects with a description or
# as strings. They compile to the same rules as RULES.
RULES_1 = [
    {"rule": "rule alloc_overhead for leaves: [Allocated Overhead, Reporting Amt] = "
             "[Shared Services Pool, Department:Corporate] * ([Headcount, Local Amt, Currency:All Currencies] / "
             "[Headcount, Local Amt, Currency:All Currencies, Department:All Departments])",
     "description": "Shared services pool allocated to departments by headcount."},
    {"rule": "rule fx_reporting for leaves: [Reporting Amt, Account:FX Translated] = [Local Amt] * FX![Rate]",
     "description": "Local amounts translated at the month's rate."},
    "rule margin_pct for all: [Margin %] = [Gross Margin, Reporting Amt] / [Revenue, Reporting Amt]",
]


def model_doc_1(**changes) -> dict:
    """MODEL in format 1."""
    doc = {"format": 1, **copy.deepcopy(MODEL)}
    doc["cubes"][0]["rules"] = copy.deepcopy(RULES_1)
    for key, value in changes.items():
        doc[key] = value
    return doc


# (Entity, Account, Department, Time, Currency, value); Scenario Actual, Measure Local Amt.
FINANCE_INPUTS = [
    ("AU01", "Sales", "Sales Dept", "Jan", "AUD", "1000.00"),
    ("AU01", "Services", "Ops", "Jan", "AUD", "500.00"),
    ("AU01", "Materials", "Ops", "Jan", "AUD", "300.00"),
    ("AU01", "Salaries", "Sales Dept", "Jan", "AUD", "200.00"),
    ("AU01", "Salaries", "Ops", "Jan", "AUD", "100.00"),
    ("AU01", "Shared Services Pool", "Corporate", "Jan", "AUD", "100.00"),
    ("AU01", "Headcount", "Sales Dept", "Jan", "AUD", "3"),
    ("AU01", "Headcount", "Ops", "Jan", "AUD", "1"),
    ("AU01", "Headcount", "Corporate", "Jan", "AUD", "2"),
    ("AU01", "Sales", "Sales Dept", "Feb", "AUD", "2000.00"),
    ("NZ01", "Sales", "Sales Dept", "Jan", "NZD", "1000.33"),
    ("NZ01", "Materials", "Ops", "Jan", "NZD", "400.00"),
    ("NZ01", "Headcount", "Ops", "Jan", "NZD", "2"),
]

FX_INPUTS = [("AUD", "Jan", "1"), ("AUD", "Feb", "1"), ("NZD", "Jan", "0.5"), ("NZD", "Feb", "0.8")]


def model_doc(**changes) -> dict:
    doc = copy.deepcopy(MODEL)
    for key, value in changes.items():
        doc[key] = value
    return doc


def build(doc=None, finance_inputs=FINANCE_INPUTS):
    model = Model.from_dict(doc or MODEL)
    finance, fx = model.cube("Finance"), model.cube("FX")
    data = {"Finance": {}, "FX": {}}
    for entity, account, dept, month, ccy, value in finance_inputs:
        coord = finance.coord({"Entity": entity, "Account": account, "Department": dept, "Time": month,
                               "Scenario": "Actual", "Currency": ccy, "Measure": "Local Amt"})
        data["Finance"][coord] = Decimal(value)
    for ccy, month, value in FX_INPUTS:
        data["FX"][fx.coord({"Currency": ccy, "Time": month, "FX Measure": "Rate"})] = Decimal(value)
    return model, Evaluator(model, data)


@pytest.fixture
def ev():
    return build()[1]


def cell(entity="Group", account="EBITDA", dept="All Departments", month="Jan", ccy="All Currencies",
         measure="Reporting Amt"):
    return {"Entity": entity, "Account": account, "Department": dept, "Time": month, "Scenario": "Actual",
            "Currency": ccy, "Measure": measure}


# Test files that assert how long calls take, or wait on deadlines for a server to start or
# restart: other tests running beside them on the same machine would make them fail at random.
# scripts/test-parallel.sh runs everything else side by side (pytest-xdist), then these alone.
SERIAL_FILES = {
    "test_control_page.py", "test_engine_view.py", "test_explorer_trash.py", "test_rule_list_compile_time.py",
    "test_rust_create_sandbox_shared.py", "test_rust_logging.py", "test_rust_persist.py", "test_rust_restart.py",
    "test_rust_sandbox_concurrency.py", "test_rust_socket.py", "test_rust_step_b.py",
}
# Single timing tests in files whose other tests run side by side.
SERIAL_TESTS = {
    "test_a_load_under_many_parents_is_quick",  # test_batched_adds.py
    "test_inserting_a_level_over_many_elements_is_quick",  # test_bulk_moves.py
    "test_a_large_load_takes_few_steps_and_little_time",  # test_rust_load_dimension_8b.py
}


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.path.name in SERIAL_FILES or item.originalname in SERIAL_TESTS:
            item.add_marker(pytest.mark.serial)
