# SPDX-License-Identifier: AGPL-3.0-only
"""save_rule and set_metadata in the reference (stage plan 8a.3): rules and labels changed in a
sandbox, through the rebuild path (the sandbox's own model and engine), committed, refreshed and
reverted. After every commit the base must equal a full recompute (the Evaluator) of its inputs."""

from __future__ import annotations

import itertools
import random

import pytest

from conftest import FINANCE_INPUTS, FX_INPUTS, model_doc_1
from niisa_ref import Model
from niisa_ref.api import Api, ApiError
from niisa_ref.errors import ModelError, RuleError, StructureError
from niisa_ref.evaluator import Evaluator

FX_LEAVES = {"hierarchy": {"below": "FX Translated", "leaves": True}}
F = {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD"}
DOUBLE = "rule double for leaves: [Reporting Amt, Account:Services] = [Local Amt] * 2"


@pytest.fixture
def api():
    doc = model_doc_1()
    doc["dimensions"][1]["subsets"] = {"FX Accounts": FX_LEAVES}
    rules = doc["cubes"][0]["rules"]
    rules[1] = {"rule": rules[1]["rule"].replace("Account:FX Translated", "Account:{FX Accounts}"), "description": "At the month's rate."}
    model = Model.from_dict(doc)
    a = Api(model, {c: {} for c in model.cubes})
    a.write_cells(None, "Finance", [{"cell": {"Entity": e, "Account": acc, "Department": d, "Time": t, "Scenario": "Actual",
                                              "Currency": c, "Measure": "Local Amt"}, "value": v} for e, acc, d, t, c, v in FINANCE_INPUTS])
    a.write_cells(None, "FX", [{"cell": {"Currency": c, "Time": t, "FX Measure": "Rate"}, "value": v} for c, t, v in FX_INPUTS])
    return a


def value(api, account, measure="Reporting Amt", sandbox=None, **at):
    return api.read_cells("Finance", [{**F, **at, "Account": account, "Measure": measure}], sandbox=sandbox)["cells"][0]["value"]


def rule_names(api, sandbox=None):
    return [r.split()[1] for r in next(c for c in api.describe_model(sandbox)["cubes"] if c["name"] == "Finance")["rules"]]


def check_oracle(api, engine=None, model=None, seed=0):
    """The engine against a full recompute of its inputs: every leaf cell, and random cells at every level."""
    engine, model = engine or api.base, model or api.model
    ev = Evaluator(model, {n: {k: engine.leaf[n][k] for k in engine.inputs[n]} for n in model.cubes})
    for cname, c in model.cubes.items():
        assert dict(ev.leaf_cells(cname)) == {k: v for k, v in engine.leaf_cells(cname).items() if v is not None}, cname
        rng = random.Random(seed)
        coords = list(itertools.product(*[range(len(d.elements)) for d in c.dims]))
        for coord in rng.sample(coords, min(400, len(coords))):
            assert engine.value(cname, coord) == ev.value(cname, coord), (cname, c.names(coord))


def test_a_rule_changes_only_its_sandbox_until_commit(api):
    sb = api.create_sandbox()["sandbox"]
    out = api.save_rule("Finance", sb, DOUBLE, before="fx_reporting")
    assert out["changes"][0]["op"] == "save_rule" and out["changes"][0]["was"] is None
    assert value(api, "Services", sandbox=sb) == "1000.00" and value(api, "Services") == "500.00"
    assert rule_names(api, sb) == ["alloc_overhead", "double", "fx_reporting", "margin_pct"]
    assert rule_names(api) == ["alloc_overhead", "fx_reporting", "margin_pct"]
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    assert api.explain_cell("Finance", {**F, "Account": "Services", "Measure": "Reporting Amt"}, sb)["rule"] == "double"
    done = api.commit_sandbox(sb)
    assert done["structure_changes"] == 1 and value(api, "Services") == "1000.00"
    assert rule_names(api) == ["alloc_overhead", "double", "fx_reporting", "margin_pct"]
    check_oracle(api)
    # The document carries the rule, so a model written out from it compiles to the same rules.
    assert [r if isinstance(r, str) else r["rule"] for r in api.document["cubes"][0]["rules"]][1] == DOUBLE


def test_replace_move_and_delete(api):
    sb = api.create_sandbox()["sandbox"]
    api.save_rule("Finance", sb, DOUBLE)
    assert rule_names(api, sb)[-1] == "double"
    assert value(api, "Services", sandbox=sb) == "500.00"  # the first rule whose target holds a cell wins: fx_reporting
    api.save_rule("Finance", sb, DOUBLE.replace("* 2", "* 3"), before="fx_reporting")  # replaced and moved
    assert rule_names(api, sb) == ["alloc_overhead", "double", "fx_reporting", "margin_pct"] and value(api, "Services", sandbox=sb) == "1500.00"
    api.save_rule("Finance", sb, DOUBLE)  # replaced in place
    assert rule_names(api, sb)[1] == "double" and value(api, "Services", sandbox=sb) == "1000.00"
    out = api.save_rule("Finance", sb, name="DOUBLE", delete=True)
    assert out["changes"][0] == {"op": "delete_rule", "cube": "Finance", "rule": "double", "was": {"definition": DOUBLE, "before": "fx_reporting"}}
    assert rule_names(api, sb) == rule_names(api) and value(api, "Services", sandbox=sb) == "500.00"
    api.save_rule("Finance", sb, name="margin_pct", delete=True)
    assert value(api, "Margin %", sandbox=sb) is None and value(api, "Margin %") is not None
    api.commit_sandbox(sb)
    check_oracle(api)


def test_a_rule_over_inputs_is_refused_until_they_are_cleared(api):
    sb = api.create_sandbox()["sandbox"]
    bad = "rule fixed for leaves: [Local Amt, Account:Salaries] = [Local Amt, Account:Sales] / 10"
    with pytest.raises(StructureError) as e:
        api.save_rule("Finance", sb, bad)
    assert e.value.problem == "The rules would calculate 2 cells that hold inputs."
    assert e.value.valid_options == ["Finance: AU01, Salaries, Sales Dept, Jan, Actual, AUD, Local Amt (rule 'fixed')",
                                     "Finance: AU01, Salaries, Ops, Jan, Actual, AUD, Local Amt (rule 'fixed')"]
    assert api.sandboxes[sb].structure == [] and api.sandboxes[sb].model is None  # nothing changed
    api.write_cells(sb, "Finance", [{"cell": {**F, "Department": d, "Account": "Salaries", "Measure": "Local Amt"}, "value": ""}
                                    for d in ("Sales Dept", "Ops")])
    api.save_rule("Finance", sb, bad)
    assert value(api, "Salaries", "Local Amt", sandbox=sb, Department="Sales Dept") == "100.00"
    with pytest.raises(Exception) as e:  # the rule's cells take no input now
        api.write_cells(sb, "Finance", [{"cell": {**F, "Account": "Salaries", "Measure": "Local Amt"}, "value": "1"}])
    assert "calculated by rule 'fixed'" in str(e.value)
    api.commit_sandbox(sb)
    assert value(api, "Salaries", "Local Amt", Department="Sales Dept") == "100.00"
    check_oracle(api)


@pytest.mark.parametrize("call,error,words", [
    (lambda a, sb: a.save_rule("Finance", None, DOUBLE), StructureError, "Structure changes go in a sandbox"),
    (lambda a, sb: a.save_rule("Finance", "sb99", DOUBLE), ApiError, "no open sandbox 'sb99'"),
    (lambda a, sb: a.save_rule("Finanse", sb, DOUBLE), ModelError, "Finanse"),
    (lambda a, sb: a.save_rule("#_Account", sb, DOUBLE), Exception, ""),
    (lambda a, sb: a.save_rule("Finance", sb), ApiError, "Give the rule"),
    (lambda a, sb: a.save_rule("Finance", sb, DOUBLE, delete=True), ApiError, "not both"),
    (lambda a, sb: a.save_rule("Finance", sb, name="nope", delete=True), ApiError, "has no rule 'nope'"),
    (lambda a, sb: a.save_rule("Finance", sb, delete=True), ApiError, "has no rule 'None'"),
    (lambda a, sb: a.save_rule("Finance", sb, DOUBLE, name="triple"), ApiError, "named 'double' in its text"),
    (lambda a, sb: a.save_rule("Finance", sb, DOUBLE, before="nope"), ApiError, "no other rule 'nope'"),
    (lambda a, sb: a.save_rule("Finance", sb, "rule fx_reporting for leaves: [Local Amt] = 1", before="FX_reporting"), ApiError, "no other rule"),
    (lambda a, sb: a.save_rule("Finance", sb, 5), ApiError, "string or an object"),
    (lambda a, sb: a.save_rule("Finance", sb, {"text": DOUBLE}), ApiError, "string or an object"),
    (lambda a, sb: a.save_rule("Finance", sb, "rule x at leaf_only: [Sales] = 1"), RuleError, "written in format 0"),
    (lambda a, sb: a.save_rule("Finance", sb, "double = [Sales]"), Exception, ""),
    (lambda a, sb: a.save_rule("Finance", sb, "rule y for leaves: [Nowhere] = 1"), RuleError, "Nowhere"),
    (lambda a, sb: a.save_rule("Finance", sb, "rule y for leaves: [Sales, Reporting Amt] = foo(1)"), RuleError, "unknown function 'foo'"),
])
def test_save_rule_refusals(api, call, error, words):
    sb = api.create_sandbox()["sandbox"]
    try:
        call(api, sb)
    except error as e:
        assert words in str(e.to_dict() if hasattr(e, "to_dict") else e)
    else:
        if error is not Exception:
            raise AssertionError("not refused")
    assert api.sandboxes[sb].structure == []


def test_metadata(api):
    sb = api.create_sandbox()["sandbox"]
    api.set_metadata(sb, description="Group plan")
    api.set_metadata(sb, settings={"max_new_spread_cells": 5})
    api.set_metadata(sb, dimension="Account", description="P&L accounts")
    api.set_metadata(sb, cube="finance", description="The P&L")
    out = api.set_metadata(sb, dimension="Account", element="services", unit="AUD", aliases=["Svc", "svc", "4100"], description="Consulting")
    assert out["changes"][0]["target"] == {"dimension": "Account", "element": "Services"}
    assert out["changes"][0]["set"] == {"description": "Consulting", "unit": "AUD", "aliases": ["Svc", "4100"]}
    m = api.describe_model(sb)
    assert (m["description"], m["settings"]["max_new_spread_cells"]) == ("Group plan", 5)
    assert next(d for d in m["dimensions"] if d["name"] == "Account")["description"] == "P&L accounts"
    assert next(c for c in m["cubes"] if c["name"] == "Finance")["description"] == "The P&L"
    cell = api.read_cells("Finance", [{**F, "Account": "4100", "Measure": "Local Amt"}], sandbox=sb)["cells"][0]
    assert cell["unit"] == "AUD" and cell["cell"]["Account"] == "Services"
    with pytest.raises(ModelError):
        api.read_cells("Finance", [{**F, "Account": "4100", "Measure": "Local Amt"}])  # not in the base yet
    api.set_metadata(sb, dimension="Account", element="Services", unit="")
    assert "unit" not in api.read_cells("Finance", [{**F, "Account": "Svc", "Measure": "Local Amt"}], sandbox=sb)["cells"][0]
    api.commit_sandbox(sb)
    assert api.describe_model()["description"] == "Group plan"
    assert api.read_cells("Finance", [{**F, "Account": "Svc", "Measure": "Local Amt"}])["cells"][0]["value"] == "500.00"
    check_oracle(api)


@pytest.mark.parametrize("kwargs,error,words", [
    ({}, ApiError, "Give something to set on the model"),
    ({"element": "Sales"}, ApiError, "named with its dimension"),
    ({"cube": "Finance", "dimension": "Account", "description": "x"}, ApiError, "not both"),
    ({"unit": "AUD"}, ApiError, "unit cannot be set on the model"),
    ({"cube": "Finance", "aliases": ["F"]}, ApiError, "aliases cannot be set on the cube"),
    ({"dimension": "Account", "settings": {}}, ApiError, "settings cannot be set on the dimension"),
    ({"dimension": "Account", "element": "Nope", "unit": "x"}, ModelError, "'Nope' is not an element"),
    ({"dimension": "Acount", "description": "x"}, ApiError, "There is no dimension 'Acount'"),
    ({"description": 5}, ApiError, "description must be text"),
    ({"dimension": "Account", "element": "Sales", "aliases": "S"}, ApiError, "aliases must be a list"),
    ({"dimension": "Account", "element": "Sales", "aliases": ["Services"]}, ModelError, "collides with 'Services'"),
    ({"settings": {"max_spread": 3}}, ModelError, "Unknown setting 'max_spread'"),
    ({"settings": []}, ApiError, "settings must be an object"),
])
def test_metadata_refusals(api, kwargs, error, words):
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(error) as e:
        api.set_metadata(sb, **kwargs)
    assert words in str(e.value.to_dict())
    assert api.sandboxes[sb].structure == []


def test_a_subset_a_rule_targets_changes_its_region(api):
    sb = api.create_sandbox()["sandbox"]
    assert value(api, "Services", sandbox=sb) == "500.00"
    api.save_subset("Account", "FX Accounts", sb, {"picklist": {"elements": ["Sales"], "mode": "only"}})
    assert value(api, "Services", sandbox=sb) is None
    assert value(api, "Sales", Department="Sales Dept") == value(api, "Sales", sandbox=sb, Department="Sales Dept") == "1000.00"
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    api.commit_sandbox(sb)
    assert value(api, "Services") is None
    check_oracle(api)


def test_refresh_rebuilds_and_rechecks(api):
    a, b = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    api.save_rule("Finance", a, "rule fixed for leaves: [Local Amt, Account:Services, Entity:NZ01] = [Local Amt, Account:Sales] / 10")
    # The base gains an input the sandbox's rule would calculate.
    api.write_cells(b, "Finance", [{"cell": {**F, "Entity": "NZ01", "Account": "Services", "Measure": "Local Amt", "Currency": "NZD"},
                                    "value": "3"}])
    api.commit_sandbox(b)
    cell = {**F, "Entity": "NZ01", "Account": "Services", "Measure": "Local Amt", "Currency": "NZD"}
    out = api.refresh_sandbox(a)  # the sandbox wins: that input is cleared in it, and listed
    assert out["inputs_cleared"] == [{"cube": "Finance", "cell": cell, "base_now": "3.00"}] and "1 base input now falls" not in out["note"]
    assert "1 base input now fall in this sandbox's rules" in out["note"]
    assert api.diff_sandbox(a)["changes"] == [{"cube": "Finance", "cell": cell, "sandbox": None, "against": "3.00", "op_id": None}]
    api.commit_sandbox(a, keep_mine=True)
    assert value(api, "Services", "Local Amt", Entity="NZ01", Currency="NZD") is None
    assert value(api, "Services", "Local Amt", Entity="NZ01", Currency="NZD", Department="Sales Dept") == "100.03"
    check_oracle(api)


def test_rule_conflicts_and_stale_sandboxes_keep_their_model(api):
    a, b = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    api.save_rule("Finance", a, DOUBLE, before="fx_reporting")
    api.save_rule("Finance", b, DOUBLE.replace("* 2", "* 5"), before="fx_reporting")
    c = api.create_sandbox()["sandbox"]  # no structure: keeps the base's model when a commits
    api.commit_sandbox(a)
    assert value(api, "Services", sandbox=c) == "500.00" and value(api, "Services") == "1000.00"
    diff = api.diff_sandbox(b)
    assert diff["base_structure_since_branch"] == [{"version": 3, "op": "save_rule", "cube": "Finance", "rule": "double"}]
    assert {"cube": "Finance", "rule": "double"} in diff["conflicts"]
    out = api.refresh_sandbox(b)
    assert {"cube": "Finance", "rule": "double", "base_now": DOUBLE, "sandbox_keeps": DOUBLE.replace("* 2", "* 5")} in out["conflicts"]
    api.refresh_sandbox(c)
    assert value(api, "Services", sandbox=c) == "1000.00"
    api.commit_sandbox(b, keep_mine=True)
    assert value(api, "Services") == "2500.00"
    check_oracle(api)


def test_revert_puts_rules_and_labels_back(api):
    sb = api.create_sandbox()["sandbox"]
    api.save_rule("Finance", sb, DOUBLE, before="fx_reporting")
    api.save_rule("Finance", sb, "rule margin_pct for all: [Margin %] = [Gross Margin, Reporting Amt] / [Revenue, Local Amt]")
    api.save_rule("Finance", sb, name="alloc_overhead", delete=True)
    api.set_metadata(sb, dimension="Account", element="Services", unit="AUD", aliases=["Svc"])
    before = {k: value(api, k) for k in ("Services", "Margin %", "Allocated Overhead")}
    v = api.commit_sandbox(sb)["version"]
    assert {k: value(api, k) for k in before} != before
    out = api.create_sandbox(revert_version=v)
    assert out["structure_changes"] == 4 and "Puts back 4 definitions" in out["note"]
    api.commit_sandbox(out["sandbox"])
    assert {k: value(api, k) for k in before} == before
    assert rule_names(api) == ["alloc_overhead", "fx_reporting", "margin_pct"]
    assert "unit" not in api.read_cells("Finance", [{**F, "Account": "Services", "Measure": "Local Amt"}])["cells"][0]
    check_oracle(api)
    # Changed again later: skipped.
    s2 = api.create_sandbox()["sandbox"]
    api.save_rule("Finance", s2, DOUBLE)
    v = api.commit_sandbox(s2)["version"]
    s3 = api.create_sandbox()["sandbox"]
    api.save_rule("Finance", s3, DOUBLE.replace("* 2", "* 4"))
    api.commit_sandbox(s3)
    out = api.create_sandbox(revert_version=v)
    assert out["structure_skipped"] == [{"cube": "Finance", "rule": "double"}] and "1 definitions changed again later" in out["note"]


def test_op_id_and_from_sandbox(api):
    sb = api.create_sandbox()["sandbox"]
    first = api.save_rule("Finance", sb, DOUBLE, op_id="r1", before="fx_reporting")
    assert api.save_rule("Finance", sb, DOUBLE.replace("2", "9"), op_id="r1") == {**first, "replayed": True}
    child = api.create_sandbox(from_sandbox=sb)["sandbox"]
    assert value(api, "Services", sandbox=child) == "1000.00"
    api.discard_sandbox(sb)
    api.commit_sandbox(child)
    assert value(api, "Services") == "1000.00"
