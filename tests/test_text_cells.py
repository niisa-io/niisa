# SPDX-License-Identifier: AGPL-3.0-only
"""Text cells (milestone 7a, reference first): a `text` type on type-dimension elements, input
only. Text never consolidates, rules neither read nor calculate it, modes add and scale and
spreads refuse it, and the empty string clears it. Values are JSON strings, kept exactly as
written, up to 64 KB of UTF-8."""

from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from conftest import RULES, build, cell, model_doc
from niisa_ref import DataError, Model, ModelError, RuleError
from niisa_ref.api import Api, ApiError
from niisa_ref.data import load_model_dir
from niisa_ref.evaluator import Evaluator
from niisa_ref.incremental import IncrementalEngine
from niisa_ref.model import MAX_TEXT_BYTES, NumericType


def text_doc(rules=None, notes_weight=0):
    """The hand-built model plus a text account, Comment, under a Notes total with the given weight."""
    doc = model_doc()
    account = doc["dimensions"][1]
    account["hierarchies"]["Notes"] = ["Notes", ("  ~Comment" if notes_weight == 0 else "  Comment")]
    account["elements"]["Comment"] = {"type": "text"}
    if rules is not None:
        doc["cubes"][0]["rules"] = rules
    return doc


def api_for(doc=None):
    model, ev = build(doc or text_doc())
    return Api(model, {c: dict(ev.states[c].inputs) for c in model.cubes})


def note(entity="AU01", dept="Sales Dept", month="Jan", ccy="AUD", measure="Local Amt"):
    return cell(entity, "Comment", dept, month, ccy, measure)


def value(api, c, sandbox=None):
    return api.read_cells("Finance", [c], sandbox=sandbox)["cells"][0]["value"]


# ----- model --------------------------------------------------------------------------------
def test_type_parses_and_prints():
    assert NumericType.parse("text") == NumericType("text", 0) and str(NumericType.parse(" Text ")) == "text"
    with pytest.raises(ModelError) as exc:
        NumericType.parse("string")
    assert "text" in exc.value.valid_options


def test_text_under_a_total_needs_weight_zero():
    Model.from_dict(text_doc())  # weight 0 is fine
    with pytest.raises(ModelError, match="Text element 'Comment' sits under 'Notes' in 'Account' with weight 1"):
        Model.from_dict(text_doc(notes_weight=1))


def test_a_total_cannot_be_text():
    doc = text_doc()
    doc["dimensions"][1]["elements"]["Notes"] = {"type": "text"}
    with pytest.raises(ModelError, match="Consolidated element 'Notes' in 'Account' has type text"):
        Model.from_dict(doc)


def test_cube_default_type_cannot_be_text():
    doc = text_doc()
    doc["cubes"][1]["default_type"] = "text"
    with pytest.raises(ModelError, match="default type must be fixed"):
        Model.from_dict(doc)


# ----- rules --------------------------------------------------------------------------------
def test_existing_rules_compile_beside_text():
    Model.from_dict(text_doc())


def test_rule_cannot_target_text():
    rules = RULES + ["rule copy at leaf_only: [Reporting Amt, Currency:AUD] = [Local Amt]"]  # Account left open: reaches Comment
    with pytest.raises(RuleError, match=r"Rule 'copy' targets text cells \(Account:Comment\)"):
        Model.from_dict(text_doc(rules))


def test_rule_cannot_read_text():
    rules = RULES + ["rule echo at all_levels: [Margin %, Currency:AUD] = [Comment]"]
    with pytest.raises(RuleError, match=r"Rule 'echo' reads text cells \(Account:Comment\) in cube 'Finance'"):
        Model.from_dict(text_doc(rules))


def test_rule_cannot_read_text_in_another_cube():
    doc = text_doc()
    doc["dimensions"][7]["elements"]["Source"] = {"type": "text"}
    doc["cubes"][0]["rules"] = RULES + ["rule src at all_levels: [Margin %, Currency:AUD] = FX![Source]"]
    with pytest.raises(RuleError, match=r"Rule 'src' reads text cells \(FX Measure:Source\) in cube 'FX'"):
        Model.from_dict(doc)


def test_a_typed_earlier_type_dimension_shields_text():
    """The first typed element across the type dimensions decides a cell's type, so a rule on
    Headcount (typed in Account, the first type dimension) cannot reach a text Measure."""
    doc = text_doc()
    doc["dimensions"][6]["elements"]["Remark"] = {"type": "text"}
    doc["cubes"][0]["rules"] = RULES + ["rule hc at leaf_only: [Headcount, Currency:NZD] = [Currency:AUD]"]
    Model.from_dict(doc)  # Account:Headcount (fixed(1)) wins over Measure:Remark
    doc["cubes"][0]["rules"] = RULES + ["rule acct at leaf_only: [Sales, Currency:NZD] = [Currency:AUD]"]
    with pytest.raises(RuleError, match=r"targets text cells \(Measure:Remark\)"):
        Model.from_dict(doc)  # Sales is untyped, so Measure decides, and Remark is text


# ----- engines ------------------------------------------------------------------------------
def engines():
    model, ev = build(text_doc())
    finance = model.cube("Finance")
    k1 = finance.coord(note())
    k2 = finance.coord(note(entity="NZ01", ccy="NZD"))
    data = {n: dict(s.inputs) for n, s in ev.states.items()}
    data["Finance"][k1] = "Price review due"
    data["Finance"][k2] = "  spaces kept  "
    return model, Evaluator(model, data), IncrementalEngine(model, data), k1, k2


def test_engines_read_text_and_keep_it_out_of_totals():
    model, ev, inc, k1, k2 = engines()
    finance = model.cube("Finance")
    for engine in (ev, inc):
        assert engine.value("Finance", k1) == "Price review due"
        assert engine.value("Finance", k2) == "  spaces kept  "
        # Totals over text are empty, at any level.
        assert engine.read("Finance", note(entity="Group")) is None
        assert engine.read("Finance", note(dept="All Departments", ccy="All Currencies", entity="Group")) is None
        # A numeric total whose leaves include text with weight 0 (Notes) sums nothing and does not fail.
        assert engine.read("Finance", cell("AU01", "Notes", "Sales Dept", "Jan", "AUD", "Local Amt")) is None
        # Numbers are unchanged.
        assert engine.read("Finance", cell()) == build()[1].read("Finance", cell())
    assert inc.leaf_cells("Finance") == dict(ev.leaf_cells("Finance"))
    assert inc.leaf_cells("Finance")[k1] == "Price review due"
    assert finance.cell_type(k1) == NumericType("text", 0)


def test_incremental_writes_text_without_touching_totals():
    model, ev, inc, k1, _ = engines()
    before = inc.read("Finance", cell())
    seq = inc.seq
    inc.write("Finance", k1, "Updated")
    ev.write("Finance", k1, "Updated")
    assert inc.value("Finance", k1) == ev.value("Finance", k1) == "Updated"
    assert inc.seq == seq + 1  # recorded for rule caches: rules read text through lookups (4b.3a)
    inc.write("Finance", k1, "")
    ev.write("Finance", k1, "")
    assert inc.value("Finance", k1) is None and ev.value("Finance", k1) is None
    assert inc.read("Finance", cell()) == before
    assert inc.leaf_cells("Finance") == dict(ev.leaf_cells("Finance"))


def test_explain_a_text_cell_and_a_text_total():
    model, ev, _, k1, _ = engines()
    leaf = ev.explain("Finance", model.cube("Finance").names(k1))
    assert leaf["value"] == "Price review due" and leaf["type"] == "text" and leaf["source"] == "input"
    total = ev.explain("Finance", note(entity="Group"))
    assert total["value"] is None and total["source"] == "empty" and "Text cells do not consolidate" in total["note"]


# ----- input checks -------------------------------------------------------------------------
def test_check_input():
    finance = Model.from_dict(text_doc()).cube("Finance")
    k = finance.coord(note())
    assert finance.check_input(k, "ok") == "ok"
    assert finance.check_input(k, "") is None and finance.check_input(k, None) is None
    assert finance.check_input(k, " ") == " "  # only the empty string clears
    assert finance.check_input(k, "é" * (MAX_TEXT_BYTES // 2)) == "é" * (MAX_TEXT_BYTES // 2)
    with pytest.raises(DataError, match=f"over the limit of {MAX_TEXT_BYTES}"):
        finance.check_input(k, "é" * (MAX_TEXT_BYTES // 2) + "x")
    with pytest.raises(DataError, match="is a text cell, but the value 5 is not text") as exc:
        finance.check_input(k, 5)
    assert '"5"' in exc.value.suggestion


# ----- API ----------------------------------------------------------------------------------
def test_write_read_diff_commit_and_history():
    api = api_for()
    sb = api.create_sandbox()["sandbox"]
    out = api.write_cells(sb, "Finance", [{"cell": note(), "value": "Check Q3 pricing"}])
    assert out["cells"][0] == {"cell": api.model.cube("Finance").names(api.model.cube("Finance").coord(note())),
                               "value": "Check Q3 pricing", "type": "text", "was": None}
    assert value(api, note(), sb) == "Check Q3 pricing" and value(api, note()) is None
    diff = api.diff_sandbox(sb, cells=[note()], cube="Finance")
    assert diff["changes"][0]["sandbox"] == "Check Q3 pricing" and diff["changes"][0]["against"] is None
    assert "difference" not in diff["cells"][0]
    v1 = api.commit_sandbox(sb)["version"]
    assert value(api, note()) == "Check Q3 pricing"
    v2 = api.write_cells(None, "Finance", [{"cell": note(), "value": "Done"}])["committed_version"]
    history = api.explain_cell("Finance", note())["history"]
    assert [(h["version"], h["old"], h["new"]) for h in history] == [(v1, None, "Check Q3 pricing"), (v2, "Check Q3 pricing", "Done")]
    # Revert the last commit: the earlier text comes back.
    rb = api.create_sandbox(revert_version=v2)["sandbox"]
    api.commit_sandbox(rb)
    assert value(api, note()) == "Check Q3 pricing"
    # The empty string clears.
    api.write_cells(None, "Finance", [{"cell": note(), "value": ""}])
    assert value(api, note()) is None


def test_text_and_numbers_in_one_write():
    api = api_for()
    total = value(api, cell())
    api.write_cells(None, "Finance", [{"cell": note(), "value": "Sales up"},
                                      {"cell": cell("AU01", "Sales", "Sales Dept", "Jan", "AUD", "Local Amt"), "value": "1100.00"}])
    assert value(api, note()) == "Sales up"
    assert Decimal(value(api, cell())) == Decimal(total) + 100


@pytest.mark.parametrize("mode", ["add", "scale"])
def test_add_and_scale_refuse_text(mode):
    api = api_for()
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(ApiError, match=f"holds text, which cannot take mode '{mode}'") as exc:
        api.write_cells(sb, "Finance", [{"cell": note(), "value": "x" if mode == "add" else "2"}], mode=mode)
    assert exc.value.valid_options == ["set"]


@pytest.mark.parametrize("spread", [None, "equal", "proportional"])
def test_text_totals_cannot_be_written(spread):
    api = api_for()
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(ApiError, match="is a text total; text does not consolidate"):
        api.write_cells(sb, "Finance", [{"cell": note(entity="Group"), "value": "x"}], spread=spread)


def test_wrong_types_are_refused_and_nothing_is_written():
    api = api_for()
    with pytest.raises(DataError, match="is a text cell, but the value 12 is not text"):
        api.write_cells(None, "Finance", [{"cell": note(dept="Ops"), "value": "fine"}, {"cell": note(), "value": 12}])
    assert value(api, note(dept="Ops")) is None and api.version == 0


def test_spreads_ignore_text_beside_a_numeric_total():
    """Proportional spreads follow numeric inputs only, even with text in the same cube."""
    api = api_for()
    api.write_cells(None, "Finance", [{"cell": note(), "value": "keep me"}])
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": cell("AU01", "Salaries", "All Departments", "Jan", "AUD", "Local Amt"), "value": "600.00"}],
                    spread="proportional")
    assert value(api, cell("AU01", "Salaries", "Ops", "Jan", "AUD", "Local Amt"), sb) == "200.00"
    assert value(api, note(), sb) == "keep me"


def test_shape_from_text_is_refused():
    api = api_for()
    api.write_cells(None, "Finance", [{"cell": note(), "value": "x"}, {"cell": note(dept="Ops"), "value": "y"}])
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(ApiError, match="holds text, which has no amounts to follow"):
        api.write_cells(sb, "Finance", [{"cell": cell("AU01", "Salaries", "All Departments", "Jan", "AUD", "Local Amt"), "value": "600.00"}],
                        spread="proportional", shape_from={"Account": "Comment"})


def test_read_slice_with_text_rows_and_compare():
    api = api_for()
    api.write_cells(None, "Finance", [{"cell": note(dept="Ops"), "value": "Ops note"}, {"cell": note(), "value": "Sales note"}])
    base = {"Entity": "AU01", "Time": "Jan", "Currency": "AUD", "Measure": "Local Amt", "Scenario": "Actual"}
    out = api.read_slice("Finance", rows={"dimension": "Department", "parent": "All Departments"},
                         filter={**base, "Account": "Comment"}, top=5)
    assert {r["row"]: r["value"] for r in out["rows"]} == {"Ops": "Ops note", "Sales Dept": "Sales note"}
    cols = api.read_slice("Finance", rows={"dimension": "Account", "parent": "Notes"},
                          columns={"dimension": "Department", "parent": "All Departments"}, filter=base)
    assert cols["rows"] == [{"row": "Comment", "weight_in_parent": 0, "values": ["Sales note", "Ops note", None]}]
    # Text beside numbers in one row (compare_with), sorted with top: no variance for text.
    cmp = api.read_slice("Finance", rows={"dimension": "Department", "parent": "All Departments"},
                         filter={**base, "Account": "Comment"}, compare_with={"Account": "Sales"}, top=3)
    sales = next(r for r in cmp["rows"] if r["row"] == "Sales Dept")
    assert sales["value"] == "Sales note" and sales["compare"] == "1000.00" and "variance" not in sales


def test_drill_through_lists_text_inputs():
    api = api_for()
    api.write_cells(None, "Finance", [{"cell": note(), "value": "a"}, {"cell": note(dept="Ops"), "value": "b"}])
    out = api.drill_through("Finance", note(dept="All Departments"))
    assert sorted(r["value"] for r in out["rows"]) == ["a", "b"]


def test_describe_model_shows_the_text_type():
    api = api_for()
    typed = api.describe_model()["cubes"][0]["typed_elements"]
    assert {"element": "Comment", "dimension": "Account", "type": "text"} in typed


# ----- data files ---------------------------------------------------------------------------
@pytest.mark.parametrize("fmt", ["csv", "parquet"])
def test_data_files_load_text(tmp_path, fmt):
    import json

    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(text_doc()))
    dims = ["Entity", "Account", "Department", "Time", "Scenario", "Currency", "Measure"]
    rows = [["AU01", "Sales", "Sales Dept", "Jan", "Actual", "AUD", "Local Amt", "10.00"],
            ["AU01", "Comment", "Sales Dept", "Jan", "Actual", "AUD", "Local Amt", 'He said "go", then left'],
            ["AU01", "Comment", "Ops", "Jan", "Actual", "AUD", "Local Amt", ""]]
    if fmt == "csv":
        import csv

        with open(tmp_path / "data" / "Finance.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(dims + ["value"])
            w.writerows(rows)
    else:
        pq.write_table(pa.table({n: [r[i] for r in rows] for i, n in enumerate(dims + ["value"])}),
                       tmp_path / "data" / "Finance.parquet")
    model, data = load_model_dir(tmp_path)
    finance = model.cube("Finance")
    got = {finance.names(k)["Account"] + "/" + finance.names(k)["Department"]: v for k, v in data["Finance"].items()}
    assert got == {"Sales/Sales Dept": Decimal("10.00"), "Comment/Sales Dept": 'He said "go", then left'}
