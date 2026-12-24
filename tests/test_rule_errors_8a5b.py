# SPDX-License-Identifier: AGPL-3.0-only
"""Finding rule errors (stage plan 8a.5b), in the reference and on the Rust server at parity:

- explain_cell with trace follows a chain of calculated cells back and says where it stops: a
  division by empty, an empty lookup in another cube, or a rule reading no calculated cell.
- validate_sandbox and commit_sandbox list rule_warnings: cells a rule leaves empty although a
  driver has a value, because a divisor or a lookup (a blank attribute among them) is empty.
- A write that would make a rule result too large to store names the rule, the cell and the
  values it reads."""

from __future__ import annotations

import csv
import json
import random
from decimal import Decimal

import pytest

from niisa_ref import load_model_dir
from niisa_ref.api import Api
from niisa_ref.errors import DataError
from test_recursion_smoke import MONTHS, ENTITIES, roll_forward_doc
from test_recursion_smoke import model_dir as balances_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity

PRODUCTS = ["P1", "P2", "P3", "P4", "P5"]
PERIODS = ["Q1", "Q2", "Q3", "Q4"]
PRICES = {"P1": 10, "P2": 12.5, "P3": 8, "P5": 3}  # P4 has no price


def sales_doc():
    return {
        "format": 1, "name": "rule_errors",
        "dimensions": [
            {"name": "Product", "hierarchies": {"Products": ["All Products"] + [f"  {p}" for p in PRODUCTS]},
             "attributes": {"Price": {"kind": "numeric", "type": "fixed(2)"}},
             "elements": {p: {"attributes": {"Price": v}} for p, v in PRICES.items()}},
            {"name": "Period", "hierarchies": {"Year": ["Year"] + [f"  {q}" for q in PERIODS]}},
            {"name": "Measure", "elements": {"Units": {}, "Revenue": {}, "Cost": {}, "Margin": {}, "Margin Pct": {"type": "float"},
                                             "Cost Share": {"type": "float"}, "Markup": {}, "Check": {}}},
            {"name": "Cost Measure", "elements": ["Unit Cost"]},
        ],
        "cubes": [
            {"name": "Costs", "dimensions": ["Product", "Period", "Cost Measure"]},
            {"name": "Sales", "dimensions": ["Product", "Period", "Measure"], "type_dimensions": ["Measure"],
             "rules": [
                 "rule revenue for leaves: [Revenue] = [Units] * #_Product![#_Product_:Price]",
                 "rule cost for leaves: [Cost] = [Units] * Costs![Unit Cost]",
                 "rule margin for leaves: [Margin] = [Revenue] - [Cost]",
                 "rule pct for all: [Margin Pct] = [Margin] / [Revenue]",
                 "rule share for leaves: [Cost Share] = [Cost] / ([Units] - 100)",
                 "rule markup for leaves: [Markup] = [Revenue] / Costs![Unit Cost]",
                 # An empty lookup on the left and an empty divisor on the right: the left is found first.
                 "rule check for leaves: [Check] = Costs![Unit Cost] * [Units] + [Units] / ([Units] - 100)",
             ]},
        ],
    }


def sales_dir(tmp_path):
    d = tmp_path / "sales"
    (d / "data").mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(sales_doc()))
    with open(d / "data" / "Sales.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Product", "Period", "Measure", "value"])
        for p in PRODUCTS:
            if p != "P3":  # P3 sells nothing yet
                for q in PERIODS:
                    w.writerow([p, q, "Units", "100"])
    with open(d / "data" / "Costs.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Product", "Period", "Cost Measure", "value"])
        for p in PRODUCTS:
            for q in PERIODS:
                if (p, q) != ("P2", "Q3"):  # a missing unit cost
                    w.writerow([p, q, "Unit Cost", "5.00"])
    return d


def broken_balances_dir(tmp_path, month="M06"):
    """The roll-forward with one month's opening rule missing: Opening of that month is empty."""
    d = balances_dir(tmp_path)
    doc = roll_forward_doc()
    doc["cubes"][0]["rules"] = [r for r in doc["cubes"][0]["rules"] if not r.startswith(f"rule open_{month} ")]
    (d / "model.json").write_text(json.dumps(doc))
    return d


def sales(p, q, m):
    return {"Product": p, "Period": q, "Measure": m}


# ----- the reference ---------------------------------------------------------------------------
def test_a_broken_roll_forward_is_found_in_one_trace_call(tmp_path):
    api = Api(*load_model_dir(broken_balances_dir(tmp_path)))
    r = api.explain_cell("Bal", {"Entity": "E1", "Time": "M12", "Account": "Closing"}, trace=True)
    end = r["trace_end"]
    assert end["cell"] == {"Entity": "E1", "Time": "M06", "Account": "Closing"} and end["reason"] == "reads no calculated cell"
    assert end["empty_reads"] == [{"cube": "Bal", "cell": {"Entity": "E1", "Time": "M06", "Account": "Opening"}}]
    assert [s["rule"] for s in r["trace"]][:3] == ["open_M12", "close_M11", "open_M11"] and len(r["trace"]) == 12
    # Healthy: the trace runs back to time zero, where Opening is an input.
    healthy = Api(*load_model_dir(balances_dir(tmp_path / "ok")))
    r = healthy.explain_cell("Bal", {"Entity": "E1", "Time": "M12", "Account": "Closing"}, trace=True)
    assert r["trace_end"] == {"cube": "Bal", "cell": {"Entity": "E1", "Time": "M00", "Account": "Closing"},
                              "reason": "reads no calculated cell",
                              "empty_reads": [{"cube": "Bal", "cell": {"Entity": "E1", "Time": "M00", "Account": "Movement"}}]}
    assert len(r["trace"]) == 2 * len(MONTHS) - 2


def test_trace_stops_at_an_empty_divisor_or_lookup(tmp_path):
    api = Api(*load_model_dir(sales_dir(tmp_path)))
    r = api.explain_cell("Sales", sales("P4", "Q1", "Margin Pct"), trace=True)
    assert r["trace"] == [] and r["trace_end"] == {"cube": "Sales", "cell": sales("P4", "Q1", "Margin Pct"), "reason": "division by empty",
                                                   "reads": {"cube": "Sales", "cell": sales("P4", "Q1", "Revenue")}}
    # Margin reads Revenue (calculated, with a value) and Cost (calculated, empty): the trace follows Cost.
    r = api.explain_cell("Sales", sales("P2", "Q3", "Margin"), trace=True)
    assert [s["cell"]["Measure"] for s in r["trace"]] == ["Cost"]
    assert r["trace_end"]["reason"] == "empty lookup"
    assert r["trace_end"]["reads"] == {"cube": "Costs", "cell": {"Product": "P2", "Period": "Q3", "Cost Measure": "Unit Cost"}}
    r = api.explain_cell("Sales", sales("P4", "Q1", "Revenue"), trace=True)
    assert r["trace_end"]["reads"] == {"cube": "#_Product", "cell": {"Product": "P4", "#_Product_": "Price"}}
    # A divisor that is an expression: no cell to name.
    r = api.explain_cell("Sales", sales("P1", "Q1", "Cost Share"), trace=True)
    assert r["trace_end"] == {"cube": "Sales", "cell": sales("P1", "Q1", "Cost Share"), "reason": "division by empty"}
    r = api.explain_cell("Sales", sales("P2", "Q3", "Check"), trace=True)
    assert r["trace_end"]["reason"] == "empty lookup"
    r = api.explain_cell("Sales", sales("P1", "Q3", "Check"), trace=True)
    assert r["trace_end"] == {"cube": "Sales", "cell": sales("P1", "Q3", "Check"), "reason": "division by empty"}
    r = api.explain_cell("Sales", sales("P1", "Q1", "Units"), trace=True)
    assert r["trace"] == [] and r["trace_end"]["reason"] == "input"
    assert "trace" not in api.explain_cell("Sales", sales("P1", "Q1", "Units"))


def test_validate_names_blank_attributes_and_empty_lookups(tmp_path):
    api = Api(*load_model_dir(sales_dir(tmp_path)))
    sb = api.create_sandbox()["sandbox"]
    assert "rule_warnings" not in api.validate_sandbox(sb)
    api.write_cells(sb, "Sales", [{"cell": sales("P3", q, "Units"), "value": "50"} for q in PERIODS])
    assert "rule_warnings" not in api.validate_sandbox(sb)  # P3 has a price and costs: nothing left empty
    api.write_cells(sb, "#_Product", [{"cell": {"Product": "P5", "#_Product_": "Price"}, "value": ""}])  # a price blanked
    api.write_cells(sb, "Costs", [{"cell": {"Product": "P1", "Period": "Q1", "Cost Measure": "Unit Cost"}, "value": ""}])
    found = api.validate_sandbox(sb)["rule_warnings"]
    # pct (Margin / Revenue) is a float rule: calculated on read, not checked; revenue feeds it.
    assert [(w["rule"], w["cells_left_empty"]) for w in found] == [("revenue", 4), ("cost", 1), ("markup", 1), ("check", 1)]
    assert found[2]["examples"] == [{"cell": sales("P1", "Q1", "Markup"), "reason": "division by empty",
                                     "reads": {"cube": "Costs", "cell": {"Product": "P1", "Period": "Q1", "Cost Measure": "Unit Cost"}}}]
    assert found[0]["examples"][0] == {"cell": sales("P5", "Q1", "Revenue"), "reason": "empty lookup",
                                       "reads": {"cube": "#_Product", "cell": {"Product": "P5", "#_Product_": "Price"}},
                                       "blank_attribute": {"dimension": "Product", "element": "P5", "attribute": "Price"}}
    assert len(found[0]["examples"]) == 3
    done = api.commit_sandbox(sb)
    assert done["rule_warnings"] == found
    # Already so in the base: not this sandbox's doing, so not listed.
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Sales", [{"cell": sales("P1", "Q2", "Units"), "value": "7"}])
    assert "rule_warnings" not in api.validate_sandbox(sb)


def test_overflow_names_the_first_rule_cell_and_its_reads(tmp_path):
    api = Api(*load_model_dir(sales_dir(tmp_path)))
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(DataError) as e:
        api.write_cells(sb, "Sales", [{"cell": sales(p, "Q2", "Units"), "value": "9999999999999999"} for p in ["P2", "P1"]])
    # Revenue comes first in rule order, then P1 before P2.
    assert e.value.problem == (
        "These values would make rule 'revenue' of cube 'Sales' too large to store at Product=P1, Period=Q2, Measure=Revenue: "
        "more than 18 digits at its type's scale (fixed(2)). It reads Sales Product=P1, Period=Q2, Measure=Units = "
        "9,999,999,999,999,999.00; #_Product Product=P1, #_Product_=Price = 10.00.")


# ----- the Rust server at parity -------------------------------------------------------------
def test_rule_errors_at_parity(binary, tmp_path):
    cells = [sales(p, q, m) for p in PRODUCTS + ["All Products"] for q in ["Q1", "Q3", "Year"]
             for m in ["Revenue", "Margin", "Margin Pct", "Cost Share", "Markup", "Check", "Units"]]
    calls = [("explain_cell", {"cube": "Sales", "cell": c, "trace": True}) for c in cells]
    calls += [("create_sandbox", {}),
              ("write_cells", {"sandbox": "sb1", "cube": "Sales", "cells": [{"cell": sales("P3", q, "Units"), "value": "50"} for q in PERIODS]}),
              ("validate_sandbox", {"sandbox": "sb1"}),
              ("write_cells", {"sandbox": "sb1", "cube": "#_Product", "cells": [{"cell": {"Product": "P5", "#_Product_": "Price"}, "value": ""}]}),
              ("write_cells", {"sandbox": "sb1", "cube": "Costs",
                               "cells": [{"cell": {"Product": "P1", "Period": "Q1", "Cost Measure": "Unit Cost"}, "value": ""}]}),
              ("validate_sandbox", {"sandbox": "sb1"})]
    calls += [("explain_cell", {"cube": "Sales", "cell": c, "trace": True, "sandbox": "sb1"}) for c in cells]
    calls += [("write_cells", {"sandbox": "sb1", "cube": "Sales",
                               "cells": [{"cell": sales(p, "Q2", "Units"), "value": "9999999999999999"} for p in ["P2", "P1"]]}),
              ("commit_sandbox", {"sandbox": "sb1"}),
              ("create_sandbox", {}),
              ("write_cells", {"sandbox": "sb2", "cube": "Sales", "cells": [{"cell": sales("P1", "Q2", "Units"), "value": "7"}]}),
              ("validate_sandbox", {"sandbox": "sb2"}),
              # A rule saved in the sandbox (after clearing the inputs it will calculate): the
              # sandbox gets its own model. Warnings still list only what the sandbox changed.
              ("write_cells", {"sandbox": "sb2", "cube": "Sales", "cells": [{"cell": sales("P3", q, "Units"), "value": ""} for q in PERIODS]}),
              ("save_rule", {"sandbox": "sb2", "cube": "Sales", "rule": "rule units for leaves: [Units, Product:P3] = [Units, Product:P1] / Costs![Unit Cost, Product:P2]"}),
              ("validate_sandbox", {"sandbox": "sb2"}),
              ("describe_model", {"sandbox": "sb2"}),
              ("explain_cell", {"cube": "Sales", "cell": sales("P3", "Q3", "Margin"), "trace": True, "sandbox": "sb2"}),
              ("commit_sandbox", {"sandbox": "sb2"})]
    check_parity(binary, sales_dir(tmp_path), calls, guard=False)


def test_broken_roll_forward_traces_at_parity(binary, tmp_path):
    calls = [("explain_cell", {"cube": "Bal", "cell": {"Entity": e, "Time": t, "Account": a}, "trace": True})
             for e in ENTITIES + ["All Entities"] for t in ["M00", "M05", "M06", "M12", "Year"] for a in ["Opening", "Closing"]]
    calls += [("create_sandbox", {}),
              ("write_cells", {"sandbox": "sb1", "cube": "Bal", "cells": [{"cell": {"Entity": "E2", "Time": "M06", "Account": "Opening"},
                                                                          "value": "4000"}]}),
              ("explain_cell", {"cube": "Bal", "cell": {"Entity": "E2", "Time": "M12", "Account": "Closing"}, "trace": True, "sandbox": "sb1"}),
              ("validate_sandbox", {"sandbox": "sb1"})]
    check_parity(binary, broken_balances_dir(tmp_path), calls, guard=False)


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_random_rule_warnings_at_parity(binary, tmp_path, seed):
    """Random sandboxes over the sales model: units set and cleared, prices and unit costs blanked
    and restored, validated, traced and committed or discarded."""
    rng = random.Random(seed)
    calls = []
    n = 0
    for round_ in range(8):
        n += 1
        sb = f"sb{n}"
        calls.append(("create_sandbox", {}))
        for _ in range(rng.randint(1, 4)):
            kind = rng.random()
            p, q = rng.choice(PRODUCTS), rng.choice(PERIODS)
            if kind < 0.4:
                calls.append(("write_cells", {"sandbox": sb, "cube": "Sales",
                                              "cells": [{"cell": sales(p, q, "Units"), "value": rng.choice(["", "0", "3", "100", "120"])}]}))
            elif kind < 0.7:
                calls.append(("write_cells", {"sandbox": sb, "cube": "Costs",
                                              "cells": [{"cell": {"Product": p, "Period": q, "Cost Measure": "Unit Cost"},
                                                         "value": rng.choice(["", "4.50"])}]}))
            else:
                calls.append(("write_cells", {"sandbox": sb, "cube": "#_Product",
                                              "cells": [{"cell": {"Product": p, "#_Product_": "Price"}, "value": rng.choice(["", "9.99"])}]}))
            calls.append(("validate_sandbox", {"sandbox": sb}))
        for _ in range(3):
            calls.append(("explain_cell", {"cube": "Sales", "trace": True, "sandbox": sb,
                                           "cell": sales(rng.choice(PRODUCTS + ["All Products"]), rng.choice(PERIODS + ["Year"]),
                                                         rng.choice(["Revenue", "Margin", "Margin Pct", "Cost Share", "Markup", "Check"]))}))
        calls.append(("commit_sandbox" if rng.random() < 0.6 else "discard_sandbox", {"sandbox": sb}))
    check_parity(binary, sales_dir(tmp_path), calls, guard=False)
