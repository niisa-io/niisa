# SPDX-License-Identifier: AGPL-3.0-only
"""Definition-time checks: every error says what was wrong, the valid options and a fix."""

import pytest

from conftest import MODEL, RULES, model_doc
from niisa_ref import Model, ModelError, RuleError


def with_rules(*extra, replace=False):
    doc = model_doc()
    doc["cubes"][0]["rules"] = list(extra) if replace else RULES + list(extra)
    return doc


def test_hand_built_model_loads():
    model = Model.from_dict(MODEL)
    assert [r.name for r in model.cube("Finance").rules] == ["alloc_overhead", "fx_reporting", "margin_pct"]
    account = model.dimensions["Account"]
    assert account.leaves_under(account.resolve("EBITDA").id)[account.resolve("Materials").id] == -1
    assert account.leaves_under(account.resolve("EBITDA").id)[account.resolve("Allocated Overhead").id] == -1


def test_unknown_element_suggests_closest():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule bad at leaf_only: [Revenu, Reporting Amt] = [Local Amt] * 2"))
    assert "Account:Revenue" in info.value.valid_options


def test_ambiguous_name_asks_for_dimension():
    doc = with_rules("rule bad at leaf_only: [Ops2, Reporting Amt] = [Local Amt] * 2", replace=True)
    doc["dimensions"][1]["hierarchies"]["P&L"].append("    Ops2")
    doc["dimensions"][2]["hierarchies"]["Organisation"].append("  Ops2")
    with pytest.raises(RuleError) as info:
        Model.from_dict(doc)
    assert set(info.value.valid_options) == {"Account:Ops2", "Department:Ops2"}


def test_plain_division_is_rejected():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule bad at all_levels: [Margin %] = [Gross Margin] / [Revenue]", replace=True))
    assert "safe_div" in info.value.suggestion


def test_cycle_is_rejected_with_rule_names():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule loop at leaf_only: [Sales, Reporting Amt] = [Revenue, Reporting Amt] * 2", replace=True))
    assert "loop -> loop" in info.value.problem


def test_two_rule_cycle():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules(
            "rule a at leaf_only: [Sales, Reporting Amt] = [Services, Reporting Amt]",
            "rule b at leaf_only: [Services, Reporting Amt] = [Sales, Reporting Amt]",
            replace=True,
        ))
    assert "a -> b -> a" in info.value.problem


def test_cross_cube_reference_must_pin_unshared_dimensions():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule bad at leaf_only: [Reporting Amt, Account:Sales] = [Local Amt] * FX![Currency:AUD]", replace=True))
    assert "FX Measure:Rate" in info.value.valid_options


def test_unknown_function_and_level():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule bad at leaf_only: [Reporting Amt, Account:Sales] = avg([Local Amt])", replace=True))
    assert "safe_div" in info.value.valid_options
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule bad at everywhere: [Margin %] = 1", replace=True))
    assert "all_levels" in info.value.valid_options


def test_duplicate_rule_names():
    with pytest.raises(RuleError):
        Model.from_dict(with_rules("rule fx_reporting at all_levels: [Margin %] = 1"))


def test_float_under_weighted_consolidation_is_rejected():
    doc = model_doc()
    doc["dimensions"][1]["hierarchies"]["Statistics"].append("  Margin %")
    with pytest.raises(ModelError) as info:
        Model.from_dict(doc)
    assert "weight 0" in info.value.suggestion


def test_float_with_zero_weight_is_allowed():
    doc = model_doc()
    doc["dimensions"][1]["hierarchies"]["Statistics"].append("  ~Margin %")
    Model.from_dict(doc)


def test_hierarchy_shape_errors():
    for outline, fragment in [
        (["Top", "   Odd"], "odd number"),
        (["Top", "    TooDeep"], "too deeply"),
        (["Top", "Other"], "more than one root"),
        (["Top", "  A", "  A"], "listed twice"),
    ]:
        doc = model_doc()
        doc["dimensions"][4] = {"name": "Scenario", "hierarchies": {"H": outline}}
        with pytest.raises(ModelError) as info:
            Model.from_dict(doc)
        assert fragment in info.value.problem


def test_consolidated_element_can_be_shared_across_hierarchies():
    doc = model_doc()
    doc["dimensions"][2]["hierarchies"]["Other"] = ["Everything", "  Back Office"]
    dept = Model.from_dict(doc).dimensions["Department"]
    assert len(dept.resolve("Back Office").parents) == 2


def test_coordinate_errors_list_missing_dimensions():
    model = Model.from_dict(MODEL)
    with pytest.raises(ModelError) as info:
        model.cube("Finance").coord({"Entity": "AU01"})
    assert "Account" in info.value.problem


def test_error_payload_is_structured():
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules("rule bad at leaf_only: [Revenu, Reporting Amt] = [Local Amt] * 2"))
    payload = info.value.to_dict()
    assert set(payload) == {"error", "problem", "valid_options", "suggestion"}


def test_rule_order_shadows_cells():
    """The first matching rule wins, so a later rule's cells exclude an earlier rule's. Here
    copy_nzd fills Sales and Services in NZD from AUD, and services_to_sales (later) fills Sales
    from Services in every other currency. Taken as whole targets they would read each other;
    after the earlier rule claims its cells they do not."""
    rules = [
        "rule copy_nzd at leaf_only: [Account:Revenue, Currency:NZD, Measure:Reporting Amt] = [Currency:AUD]",
        "rule services_to_sales at leaf_only: [Account:Sales, Measure:Reporting Amt] = [Account:Services]",
    ]
    model = Model.from_dict(with_rules(*rules, replace=True))
    from niisa_ref.rules import rule_dependencies
    deps = rule_dependencies(model.cube("Finance"), model.cube("Finance").rules)
    assert deps == {"copy_nzd": ["services_to_sales"], "services_to_sales": []}
    # In the other order the later rule no longer shadows anything, and the cycle is real.
    with pytest.raises(RuleError) as info:
        Model.from_dict(with_rules(*reversed(rules + ["rule nzd_back at leaf_only: [Account:Services, Currency:AUD, Measure:Reporting Amt] = [Account:Sales, Currency:NZD]"]), replace=True))
    assert "cycle" in info.value.problem
