# SPDX-License-Identifier: AGPL-3.0-only
"""apply_model_document in the reference (stage plan 8a.4b): a whole model document made a
sandbox's structure, as the structure operations that make it, all or nothing."""

from __future__ import annotations

import copy

import pytest

from niisa_ref.api import ApiError
from niisa_ref.errors import StructureError
from test_rules_8a3 import F, api, check_oracle, value  # noqa: F401  (api is a fixture)

DOUBLE = "rule double for leaves: [Reporting Amt, Account:Services] = [Local Amt] * 2"


def document(api, sb):
    return api.describe_model(sb, document=True)["document"]


def account(doc):
    return next(d for d in doc["dimensions"] if d["name"] == "Account")


def finance(doc):
    return next(c for c in doc["cubes"] if c["name"] == "Finance")


def changed(doc):
    """A document with one of each change apply_model_document makes."""
    d = copy.deepcopy(doc)
    acc = account(d)
    pl = acc["hierarchies"]["P&L"]
    pl[4:4] = ["      Consulting", "      Training", "        Courses", "        -Refunds"]
    pl.append("    Rent")
    acc["hierarchies"]["Cash"] = ["Cash View", "  Sales", "  ~Materials", "  Bank Fees"]
    acc["elements"]["Seats"] = {"type": "fixed(0)", "unit": "seats"}
    acc["elements"]["Headcount"]["aliases"] = ["FTE", "Heads"]
    acc["elements"]["Sales"] = {"description": "Product sales"}
    acc["attributes"] = {"Code": {"kind": "text"}}
    acc["subsets"]["Rev"] = {"hierarchy": {"below": "Revenue", "leaves": True}}
    d["description"] = "Changed"
    d["settings"] = {"max_new_spread_cells": 50}
    d["dimensions"].append({"name": "Product", "hierarchies": {"Products": ["All Products", "  Widgets"]}})
    finance(d)["rules"].insert(0, DOUBLE)
    finance(d)["description"] = "The ledger"
    d["cubes"].append({"name": "Sales", "dimensions": ["Product", "Time"]})
    return d


def kinds(out):
    return [(c["op"], c["target"] if c["op"] == "set_metadata" else c.get("dimension") or c.get("cube")) for c in out["changes"]]


def test_the_same_document_changes_nothing(api):
    sb = api.create_sandbox()["sandbox"]
    out = api.apply_model_document(document(api, sb), sb)
    assert out["changes"] == [] and "nothing changed" in out["note"]
    assert api.sandboxes[sb].structure == []


def test_a_document_becomes_structure_changes(api):
    sb = api.create_sandbox()["sandbox"]
    d = changed(document(api, sb))
    out = api.apply_model_document(d, sb)
    assert kinds(out) == [
        ("set_metadata", {}), ("add_attribute", "Account"), ("add_elements", "Account"), ("add_elements", "Account"),
        ("add_elements", "Account"), ("add_elements", "Account"), ("set_metadata", {"dimension": "Account", "element": "Sales"}),
        ("set_metadata", {"dimension": "Account", "element": "Headcount"}), ("save_subset", "Account"), ("add_dimension", "Product"),
        ("set_metadata", {"cube": "Finance"}), ("save_rule", "Finance"),
        ("add_cube", "Sales")]
    assert out["changes"][2] == {"op": "add_elements", "dimension": "Account", "under": "Revenue", "hierarchy": None,
                                 "elements": ["Consulting", "Training", "  Courses", "  -Refunds"], "metadata": None,
                                 "after": "Sales", "was": None}
    assert out["changes"][3]["under"] == "Opex" and out["changes"][3]["after"] is None
    assert out["changes"][5]["metadata"] == {"Seats": {"type": "fixed(0)", "unit": "seats"}}
    assert out["changes"][7]["set"] == {"aliases": ["FTE", "Heads"]} and out["changes"][7]["was"] == {"aliases": ["FTE"]}
    assert out["changes"][11]["before"] == "alloc_overhead"
    assert "13 structure changes" in out["note"]
    assert document(api, sb) == d
    assert api.apply_model_document(d, sb)["changes"] == []  # applied: now the same
    api.write_cells(sb, "Finance", [{"cell": {**F, "Account": "Consulting", "Measure": "Local Amt"}, "value": "250.00"}])
    assert value(api, "Revenue", "Local Amt", sandbox=sb) == "750.00"
    local = value(api, "Services", "Local Amt", sandbox=sb)
    assert value(api, "Services", sandbox=sb) == f"{float(local) * 2:.2f}"  # the new first rule
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    api.commit_sandbox(sb)
    check_oracle(api)
    assert value(api, "Revenue", "Local Amt") == "750.00"
    assert document(api, None) == d


def test_undo_takes_the_changes_back_one_at_a_time(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Bonus"], sb, under="Opex")
    before = document(api, sb)
    out = api.apply_model_document(changed(before), sb)
    n = len(out["changes"])
    assert len(api.sandboxes[sb].structure) == n + 1
    api.undo_structure(sb, 1)
    assert [c["op"] for c in api.sandboxes[sb].structure[-1:]] == ["save_rule"]
    api.undo_structure(sb, n - 1)
    assert document(api, sb) == before
    assert len(api.apply_model_document(changed(before), sb)["changes"]) == n


def test_rules_reordered_replaced_and_deleted(api):
    sb = api.create_sandbox()["sandbox"]
    d = document(api, sb)
    rules = finance(d)["rules"]
    margin = rules.pop()
    rules.insert(0, margin.replace("/ [Revenue, Reporting Amt]", "/ [Revenue, Local Amt]") if isinstance(margin, str)
                 else {**margin, "rule": margin["rule"].replace("/ [Revenue, Reporting Amt]", "/ [Revenue, Local Amt]")})
    del rules[1]  # alloc_overhead
    out = api.apply_model_document(d, sb)
    assert [c["op"] for c in out["changes"]] == ["delete_rule", "save_rule"]
    assert out["changes"][0]["rule"] == "alloc_overhead"
    assert out["changes"][1]["rule"] == "margin_pct" and out["changes"][1]["before"] == "fx_reporting"
    assert finance(document(api, sb))["rules"] == rules


def test_subsets_saved_and_deleted(api):
    sb = api.create_sandbox()["sandbox"]
    api.save_subset("Account", "Old", sb, {"picklist": {"elements": ["Sales"]}})
    d = document(api, sb)
    subsets = account(d)["subsets"]
    del subsets["Old"]
    subsets["New"] = {"picklist": {"elements": ["Services"]}}
    out = api.apply_model_document(d, sb)
    assert [(c["op"], c["subset"]) for c in out["changes"]] == [("delete_subset", "Old"), ("save_subset", "New")]
    assert document(api, sb) == d


def test_a_new_dimension_anywhere_in_the_list(api):
    sb = api.create_sandbox()["sandbox"]
    d = document(api, sb)
    d["dimensions"].insert(0, {"name": "Product", "elements": ["Widgets"]})
    out = api.apply_model_document(d, sb)
    assert kinds(out) == [("add_dimension", "Product")]
    assert [x["name"] for x in api.describe_model(sb)["dimensions"]][-1:] == ["Product"] or \
        "Product" in [x["name"] for x in api.describe_model(sb)["dimensions"]]


def refused(api, sb, d, error=StructureError):
    before = copy.deepcopy(api.sandboxes[sb].structure)
    with pytest.raises(error) as exc:
        api.apply_model_document(d, sb)
    assert api.sandboxes[sb].structure == before  # all or nothing
    return exc.value


def test_refusals(api):
    sb = api.create_sandbox()["sandbox"]
    base = document(api, sb)
    d = copy.deepcopy(base)
    account(d)["hierarchies"]["P&L"].remove("      Services")
    e = refused(api, sb, d)
    assert "only additions are allowed" in e.problem and e.valid_options == ["'Services' is no longer under 'Revenue' in 'Account'."]
    d = copy.deepcopy(base)
    account(d)["hierarchies"]["P&L"].insert(3, "      Zeta")  # before Revenue's first child
    e = refused(api, sb, d)
    assert e.valid_options == ["element 'Revenue' of 'Account'"]
    assert "cannot be made as additions" in e.problem
    d = copy.deepcopy(base)
    account(d)["elements"]["Headcount"]["aliases"] = ["Heads"]  # FTE removed
    assert refused(api, sb, d).valid_options == ["element 'Headcount' of 'Account'"]
    d = copy.deepcopy(base)
    account(d)["default"] = "Sales"
    assert refused(api, sb, d).valid_options == ["dimension 'Account': default"]
    d = copy.deepcopy(base)
    d["settings"] = {}
    api.set_metadata(sb, settings={"max_new_spread_cells": 50})
    out = api.apply_model_document(d, sb)  # a setting removed goes back to its default
    assert out["changes"][0]["set"] == {"settings": {}} and out["changes"][0]["was"] == {"settings": {"max_new_spread_cells": 50}}
    d = copy.deepcopy(base)
    finance(d)["rules"].insert(0, "rule clash for leaves: [Local Amt, Account:Sales] = 1")
    assert "hold inputs" in refused(api, sb, d).problem
    d = copy.deepcopy(base)
    d["format"] = 2
    assert "format is 2" in refused(api, sb, d, ApiError).problem
    assert "object" in refused(api, sb, ["not", "a", "document"], ApiError).problem


def test_a_sandboxs_own_additions_are_undone_not_dropped(api):
    sb = api.create_sandbox()["sandbox"]
    base = document(api, sb)
    api.add_elements("Account", ["Bonus"], sb, under="Opex")
    e = refused(api, sb, base)
    assert e.valid_options == ["element 'Opex' of 'Account'", "element 'Bonus' of 'Account'"]
    assert "undo_structure" in e.suggestion


def test_needs_a_sandbox_and_replays(api):
    with pytest.raises(StructureError, match="go in a sandbox"):
        api.apply_model_document(document(api, None))
    sb = api.create_sandbox()["sandbox"]
    d = changed(document(api, sb))
    first = api.apply_model_document(d, sb, op_id="a1")
    again = api.apply_model_document(d, sb, op_id="a1")
    assert again == {**first, "replayed": True}
