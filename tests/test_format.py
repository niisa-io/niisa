# SPDX-License-Identifier: AGPL-3.0-only
"""The model document's format (step 3 of the stage plan): format 0 without "format", format 1
with it. Format 1 writes the same rules in words and with '/', takes rules as objects with a
description, and refuses unknown keys and undeclared attributes."""

from __future__ import annotations

import copy

import pytest

from conftest import MODEL, model_doc_1
from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.errors import ModelError, RuleError
from niisa_ref.export import export_api, export_model
from niisa_ref.model import FORMAT_0_WARNING


def compiled_rules(doc):
    """The compiled rules, without the text they were written in."""
    out = export_model(Model.from_dict(copy.deepcopy(doc)))
    for cube in out["cubes"]:
        for rule in cube["rules"]:
            rule.pop("text")
    return out


def test_format_1_compiles_to_the_same_rules_as_format_0():
    assert compiled_rules(model_doc_1()) == compiled_rules(MODEL)


def test_format_is_read_and_format_0_warns():
    assert Model.from_dict(copy.deepcopy(MODEL)).format == 0
    assert Model.from_dict(copy.deepcopy(MODEL)).warnings == [FORMAT_0_WARNING]
    model = Model.from_dict(model_doc_1())
    assert (model.format, model.warnings) == (1, [])


def test_descriptions_are_shown():
    model = Model.from_dict(model_doc_1())
    api = export_api(model)["cubes"][0]
    assert api["rule_descriptions"] == ["Shared services pool allocated to departments by headcount.",
                                        "Local amounts translated at the month's rate.", None]
    assert "rule_descriptions" not in export_api(Model.from_dict(copy.deepcopy(MODEL)))["cubes"][0]
    described = Api(model, {c: {} for c in model.cubes}).describe_model()["cubes"][0]
    assert described["rule_descriptions"] == {"alloc_overhead": "Shared services pool allocated to departments by headcount.",
                                              "fx_reporting": "Local amounts translated at the month's rate."}


def test_explain_shows_the_description():
    model = Model.from_dict(model_doc_1())
    api = Api(model, {c: {} for c in model.cubes})
    sandbox = api.create_sandbox()["sandbox"]
    api.write_cells(sandbox, "Finance", [{"cell": {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Time": "Jan",
                                          "Currency": "AUD", "Measure": "Local Amt"}, "value": "100"}])
    api.write_cells(sandbox, "FX", [{"cell": {"Currency": "AUD", "Time": "Jan", "FX Measure": "Rate"}, "value": "1"}])
    out = api.explain_cell("Finance", {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Time": "Jan",
                                       "Currency": "AUD", "Measure": "Reporting Amt"}, sandbox=sandbox)
    assert out["rule"] == "fx_reporting"
    assert out["rule_description"] == "Local amounts translated at the month's rate."


def with_rule(rule):
    doc = model_doc_1()
    doc["cubes"][0]["rules"] = [rule]
    return doc


def edited_1(fn):
    doc = model_doc_1()
    fn(doc)
    return doc


# Every format 1 refusal, with the words that must appear in its problem.
INVALID_1 = {
    "unknown format": ({**model_doc_1(), "format": 2}, "format 2"),
    "format as text": ({**model_doc_1(), "format": "1"}, "format '1'"),
    "format as a bool": ({**model_doc_1(), "format": True}, "format True"),
    "unknown document key": ({**model_doc_1(), "dimension": []}, "unknown key 'dimension'"),
    "unknown dimension key": (edited_1(lambda d: d["dimensions"][0].update(heirarchies={})), "Dimension 'Entity' has an unknown key"),
    "dimension not an object": (edited_1(lambda d: d["dimensions"].append("Product")), "A dimension is 'Product'"),
    "unknown element key": (edited_1(lambda d: d["dimensions"][1]["elements"]["Headcount"].update(typ="x")), "Element 'Headcount' of 'Account'"),
    "element meta not an object": (edited_1(lambda d: d["dimensions"][1]["elements"].update(Headcount="fixed(1)")), "not an object"),
    "unknown cube key": (edited_1(lambda d: d["cubes"][1].update(rule=[])), "Cube 'FX' has an unknown key 'rule'"),
    "undeclared attribute": (edited_1(lambda d: d["dimensions"][0].update(elements={"AU01": {"attributes": {"Region": "APAC"}}})),
                             "which 'Entity' does not declare"),
    "rule object without text": (with_rule({"description": "x"}), "has no rule text"),
    "rule object, unknown key": (with_rule({"rule": "x", "owner": "me"}), "unknown key 'owner'"),
    "rule description not text": (with_rule({"rule": "rule m for all: [Margin %] = 1", "description": 5}), "not text"),
    "rule a number": (with_rule(5), "Rule 1 of cube 'Finance' is 5"),
    "format 0 header": (with_rule("rule m at all_levels: [Margin %] = 1"), "written in format 0"),
    "unknown level word": (with_rule("rule m for every: [Margin %] = 1"), "unknown level 'every'"),
    "unreadable": (with_rule("rule m: [Margin %] = 1"), "Could not read rule"),
    "safe_div": (with_rule("rule m for all: [Margin %] = safe_div([Gross Margin], [Revenue])"), "safe_div, which format 1 writes as '/'"),
    "unknown function": (with_rule("rule m for all: [Margin %] = sqrt([Revenue])"), "unknown function 'sqrt'"),
    "unexpected character": (with_rule("rule m for all: [Margin %] = [Revenue] % 2"), "unexpected character '%'"),
}


@pytest.mark.parametrize("name", list(INVALID_1))
def test_format_1_refusals(name):
    doc, words = INVALID_1[name]
    with pytest.raises((ModelError, RuleError)) as exc:
        Model.from_dict(copy.deepcopy(doc))
    assert words in exc.value.problem, exc.value.problem


def test_format_0_stays_lenient():
    doc = copy.deepcopy(MODEL)
    doc["dimensions"][0]["elements"] = {"AU01": {"attributes": {"Region": "APAC"}, "colour": "red"}}
    doc["extra"] = True
    Model.from_dict(doc)  # free-form attributes and unknown keys, as before formats


def test_level_words_ignore_case():
    doc = with_rule("rule m for ALL: [Margin %] = [Gross Margin, Reporting Amt] / [Revenue, Reporting Amt]")
    assert Model.from_dict(doc).cubes["Finance"].rules[0].level == "all_levels"


def with_fx_subset(target, subsets=None):
    """model_doc_1 with Account subsets and fx_reporting's target replaced."""
    doc = model_doc_1()
    doc["dimensions"][1]["subsets"] = subsets if subsets is not None else {
        "FX Accounts": {"hierarchy": {"below": "FX Translated", "leaves": True}},
        "FX Picks": {"picklist": {"elements": ["Sales", "Services", "Materials", "Salaries", "Shared Services Pool"], "mode": "only"},
                     "sort": {"by": "name"}},
        "S Names": {"text": {"regex": "^S"}, "hierarchy": {"below": "FX Translated", "leaves": True}},
    }
    rules = doc["cubes"][0]["rules"]
    rules[1] = {"rule": f"rule fx_reporting for leaves: {target} = [Local Amt] * FX![Rate]"}
    return doc


@pytest.mark.parametrize("target", ["[Reporting Amt, Account:{FX Accounts}]", "[Reporting Amt, {FX Picks}]",
                                    "[{ fx accounts }, Reporting Amt]"])
def test_subset_target_covers_its_members(target):
    """A subset target covers what naming each member would: here the leaves of FX Translated."""
    assert compiled_rules(with_fx_subset(target)) == compiled_rules(MODEL)


def test_subset_target_unions_its_members():
    model = Model.from_dict(with_fx_subset("[Reporting Amt, Account:{S Names}]"))
    account = model.dimensions["Account"]
    rule = model.cubes["Finance"].rules[1]
    assert sorted(account.elements[e].name for e in rule.target_sets[1]) == ["Salaries", "Sales", "Services", "Shared Services Pool"]


@pytest.mark.parametrize("target,words", [
    ("[Reporting Amt, Account:{Nope}]", "has no subset 'Nope'"),
    ("[Reporting Amt, {Nope}]", "'{Nope}' is not a subset of any dimension"),
    ("[Reporting Amt, {#_Leaves}]", "subset '{#_Leaves}' is ambiguous"),
    ("[Reporting Amt, Entity:{By Region}]", "has no subset 'By Region'"),
    ("[Reporting Amt, Account:{FX Accounts}, Account:Sales]", "names dimension 'Account' twice"),
])
def test_subset_target_refusals(target, words):
    with pytest.raises(RuleError) as exc:
        Model.from_dict(with_fx_subset(target))
    assert words in exc.value.problem, exc.value.problem


def test_subset_target_must_not_change_with_data():
    doc = with_fx_subset("[Reporting Amt, Entity:{APAC}]")
    doc["dimensions"][0]["attributes"] = {"Region": {"kind": "text"}}
    doc["dimensions"][0]["elements"] = {"AU01": {"attributes": {"Region": "APAC"}}}
    doc["dimensions"][0]["subsets"] = {"APAC": {"where": {"Region": "APAC"}}, "Top": {"data": {"cube": "Finance", "top": 1,
        "cell": {"Account": "Sales", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}}}}
    with pytest.raises(RuleError) as exc:
        Model.from_dict(copy.deepcopy(doc))
    assert "changes with attribute values" in exc.value.problem
    doc["cubes"][0]["rules"][1]["rule"] = doc["cubes"][0]["rules"][1]["rule"].replace("{APAC}", "{Top}")
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc)
    assert "changes with cell values" in exc.value.problem


def test_subset_in_a_reference_is_refused():
    doc = model_doc_1()
    doc["cubes"][0]["rules"] = ["rule m for all: [Margin %] = [Gross Margin, Account:{#_Leaves}]"]
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc)
    assert "only a rule's target can name a subset" in exc.value.problem


def test_format_0_reads_braces_as_names():
    doc = copy.deepcopy(MODEL)
    doc["cubes"][0]["rules"] = ["rule m at all_levels: [Margin %, Account:{FX Accounts}] = 1"]
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc)
    assert "'{FX Accounts}' is not an element" in exc.value.problem


def test_explain_gives_the_rule_in_plain_words():
    from conftest import FINANCE_INPUTS
    model = Model.from_dict(model_doc_1())
    api = Api(model, {c: {} for c in model.cubes})
    api.write_cells(None, "Finance", [{"cell": {"Entity": e, "Account": a, "Department": d, "Time": t, "Scenario": "Actual",
                                                "Currency": c, "Measure": "Local Amt"}, "value": v} for e, a, d, t, c, v in FINANCE_INPUTS]
                    + [{"cell": {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Time": "Feb", "Scenario": "Actual",
                                 "Currency": "AUD", "Measure": "Local Amt"}, "value": "1234567.5"}])
    api.write_cells(None, "FX", [{"cell": {"Currency": "AUD", "Time": t, "FX Measure": "Rate"}, "value": "1"} for t in ("Jan", "Feb")])
    cell = {"Entity": "AU01", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Reporting Amt"}

    def formula(**changes):
        return api.explain_cell("Finance", {**cell, **changes})["formula"]

    assert formula(Account="Sales", Department="Ops", Time="Feb") == \
        "Sales, Reporting Amt = [Local Amt] 1,234,567.50 * [FX: Rate] 1.000000 = 1,234,567.50"
    assert formula(Account="Allocated Overhead", Department="Sales Dept") == (
        "Allocated Overhead, Reporting Amt = [Shared Services Pool, Corporate] 100.00 * [Headcount, All Currencies, Local Amt] 3.0 / "
        "[Headcount, All Departments, All Currencies, Local Amt] 6.0 = 50.00")
    assert formula(Account="Margin %", Department="All Departments") == \
        "Margin % = [Gross Margin, Reporting Amt] 1,200.00 / [Revenue, Reporting Amt] 1,500.00 = 0.8"
    assert formula(Account="Margin %", Department="Corporate", Time="Feb") == \
        "Margin % = [Gross Margin, Reporting Amt] empty / [Revenue, Reporting Amt] empty = empty"


def named_doc(*rules):
    """model_doc_1 with elements whose names hold ',' ':' brackets and an apostrophe, plus
    'Sales, Services' (whose parts are elements too), and the given rules first."""
    doc = model_doc_1()
    doc["dimensions"][1]["hierarchies"]["Statistics"] += ["  Ratio (x, y)", "  Rate: Plan", "  Mix [a]", "  Owner's Share",
                                                          "  Sales, Services"]
    doc["cubes"][0]["rules"] = list(rules) + doc["cubes"][0]["rules"]
    return doc


NAMED_RULES = [
    "rule q1 for leaves: [Ratio (x, y), Reporting Amt] = [Rate: Plan, Local Amt] * 2",
    "rule q2 for leaves: [Account:Mix [a], Measure:Reporting Amt] = [Account:Owner's Share, Local Amt] + [Account:Rate: Plan, Local Amt]",
    "rule q3 for leaves: [Owner's Share , Reporting Amt] = FX![Rate, Currency:AUD] * [ Mix [a] , Local Amt]",
    "rule q4 for leaves: [Sales, Services, Reporting Amt] = [Sales, Local Amt] + [Services, Local Amt]",
]


def test_names_are_written_as_they_are():
    model = Model.from_dict(named_doc(*NAMED_RULES))
    account = model.dimensions["Account"]
    rules = model.cubes["Finance"].rules
    targets = {r.name: sorted(account.elements[e].name for e in r.target_sets[1]) for r in rules[:4]}
    assert targets == {"q1": ["Ratio (x, y)"], "q2": ["Mix [a]"], "q3": ["Owner's Share"], "q4": ["Sales, Services"]}
    assert [account.elements[ref.overrides[1]].name for ref in rules[1].refs] == ["Owner's Share", "Rate: Plan"]


@pytest.mark.parametrize("rule,words", [
    ("rule q for leaves: [Ratio (x, Reporting Amt] = [Local Amt]", "'Ratio (x' is not an element"),
    ("rule q for leaves: [Mix [a, Reporting Amt] = [Local Amt]", "has a '[' with no closing ']'"),
    ("rule q for leaves: [Acount:Sales, Reporting Amt] = [Local Amt]", "Acount"),
    # Qualified, two names stay two items: Account given twice.
    ("rule q for leaves: [Account:Sales, Account:Services, Reporting Amt] = [Local Amt]", "names dimension 'Account' twice"),
])
def test_name_refusals(rule, words):
    with pytest.raises(RuleError) as exc:
        Model.from_dict(named_doc(rule))
    assert words in exc.value.problem, exc.value.problem


def test_format_0_splits_at_every_comma():
    doc = copy.deepcopy(MODEL)
    doc["dimensions"][1]["hierarchies"]["Statistics"] += ["  Owner's Share", "  Ratio (x, y)"]
    doc["cubes"][0]["rules"] = ["rule q at leaf_only: [Owner's Share, Reporting Amt] = [Local Amt]"]
    Model.from_dict(copy.deepcopy(doc))  # an apostrophe was always fine
    doc["cubes"][0]["rules"] = ["rule q at leaf_only: [Ratio (x, y), Reporting Amt] = [Local Amt]"]
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc)
    assert "'Ratio (x' is not an element" in exc.value.problem
