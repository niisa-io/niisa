# SPDX-License-Identifier: AGPL-3.0-only
"""Dates in rules (stage plan 4b.3): date attributes (ISO text, read by rules as day numbers),
date("...") and date(<text read>), days() and overlap(). In the reference and in Rust at parity."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.errors import DataError, RuleError
from test_rust_engine import binary  # noqa: F401 (a fixture)

EMPLOYEES = ["E1", "E2", "E3"]
MONTHS = ["Jan", "Feb", "Mar"]
OPEN_END = 'date("2099-12-31")'
RULES = [
    'rule days for leaves: [Days] = overlap(attr(Employee, "Start Date"), ifempty(attr(Employee, "End Date"), ' + OPEN_END + '), '
    'attr(Month, "Start"), attr(Month, "End")) * [Flag]',  # a rule cell needs a cell it reads to be filled
    'rule tenure for leaves: [Tenure] = days(attr(Employee, "Start Date"), attr(Month, "End"))',
    'rule hired for leaves: [Hired] = date(attr(Employee, "Hired Text")) * [Flag]',
    'rule early for leaves: [Early] = if(attr(Employee, "Start Date") < date("1 Feb 2025"), 1, 0) * [Flag]',
]


def doc(rules=RULES):
    return {
        "format": 1, "name": "pay",
        "dimensions": [
            {"name": "Employee", "elements": {
                "E1": {"attributes": {"Start Date": "2025-01-15", "Hired Text": "13 Nov 2025"}},
                "E2": {"attributes": {"Start Date": "1 June 2024", "End Date": "2025-02-10", "Hired Text": "11/12/2025"}},
                "E3": {"attributes": {"Start Date": "31 Mar 2025"}}},
             "attributes": {"Start Date": {"kind": "date"}, "End Date": {"kind": "date"}, "Hired Text": {"kind": "text"}}},
            {"name": "Month", "elements": {
                "Jan": {"attributes": {"Start": "2025-01-01", "End": "2025-01-31"}},
                "Feb": {"attributes": {"Start": "2025-02-01", "End": "2025-02-28"}},
                "Mar": {"attributes": {"Start": "2025-03-01", "End": "2025-03-31"}}},
             "attributes": {"Start": {"kind": "date"}, "End": {"kind": "date"}}},
            {"name": "PM", "elements": ["Days", "Tenure", "Hired", "Early", "Flag"]},
        ],
        "cubes": [{"name": "Pay", "dimensions": ["Employee", "Month", "PM"], "default_type": "fixed(0)", "rules": rules}],
    }


DATA = "Employee,Month,PM,value\n" + "".join(f"{e},{m},Flag,1\n" for e in EMPLOYEES for m in MONTHS)


def model_dir(path: Path, d=None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(d or doc()))
    (path / "data" / "Pay.csv").write_text(DATA)
    return path


def api_for(tmp_path, d=None):
    model, data = load_model_dir(model_dir(tmp_path / "m", d))
    return Api(model, data)


def grid(api, measure, sandbox=None):
    cells = [{"Employee": e, "Month": m, "PM": measure} for e in EMPLOYEES for m in MONTHS]
    return [c["value"] for c in api.read_cells("Pay", cells, sandbox=sandbox)["cells"]]


def day(text):
    return (datetime.date.fromisoformat(text) - datetime.date(1899, 12, 30)).days


def test_overlap_days_in_each_month(tmp_path):
    # E1 from 15 Jan, open; E2 to 10 Feb; E3 from 31 Mar. Zero days is empty.
    assert grid(api_for(tmp_path), "Days") == ["17", "28", "31", "31", "10", None, None, None, "1"]


def test_days_between_dates(tmp_path):
    ends = ["2025-01-31", "2025-02-28", "2025-03-31"]
    want = [str(day(e) - day(s)) if day(e) != day(s) else None
            for s in ("2025-01-15", "2024-06-01", "2025-03-31") for e in ends]
    assert grid(api_for(tmp_path), "Tenure") == want


def test_date_of_text_and_comparisons(tmp_path):
    api = api_for(tmp_path)
    # "13 Nov 2025" is a date; "11/12/2025" is not (day and month order are unclear); E3 has none
    assert grid(api, "Hired") == [str(day("2025-11-13"))] * 3 + [None] * 6
    assert grid(api, "Early") == ["1", "1", "1", "1", "1", "1", None, None, None]


def test_date_attributes_are_kept_as_iso_and_checked(tmp_path):
    api = api_for(tmp_path)
    cell = {"Employee": "E2", "#_Employee_": "Start Date"}
    assert api.read_cells("#_Employee", [cell])["cells"][0]["value"] == "2024-06-01"
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "#_Employee", [{"cell": {"Employee": "E3", "#_Employee_": "Start Date"}, "value": "1 March 2025"}])
    assert api.read_cells("#_Employee", [{"Employee": "E3", "#_Employee_": "Start Date"}], sandbox=sb)["cells"][0]["value"] == "2025-03-01"
    assert grid(api, "Days", sb)[6:] == [None, None, "31"]
    with pytest.raises(DataError) as exc:
        api.write_cells(sb, "#_Employee", [{"cell": cell, "value": "31/12/2025"}])
    assert "is not a date" in str(exc.value)


def test_rule_warnings_name_text_that_is_not_a_date(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "#_Employee", [{"cell": {"Employee": "E1", "#_Employee_": "Hired Text"}, "value": "soon"}])
    w = next(x for x in api.validate_sandbox(sb)["rule_warnings"] if x["rule"] == "hired")
    ex = w["examples"][0]
    assert ex["reason"] == "not a date" and ex["reads"]["cell"] == {"Employee": "E1", "#_Employee_": "Hired Text"}
    assert "blank_attribute" not in ex


def test_explain_shows_dates(tmp_path):
    e = api_for(tmp_path).explain_cell("Pay", {"Employee": "E1", "Month": "Jan", "PM": "Tenure"})
    assert e["formula"] == 'Tenure = days(attr(Employee, "Start Date") 2025-01-15, attr(Month, "End") 2025-01-31) = 16'


ERRORS = [
    ('[Hired] = date("11/12/2025")', "is ambiguous"),
    ('[Hired] = date("2025-02-30")', '"2025-02-30" is not a date'),
    ("[Hired] = date([Flag])", "gives date something that is not text"),
    ('[Hired] = days(attr(Employee, "Start Date"))', "days takes 2 arguments but got 1"),
]


@pytest.mark.parametrize("rule,message", ERRORS)
def test_errors(rule, message):
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc([f"rule r for leaves: {rule}"]))
    assert message in str(exc.value)


def test_a_date_attribute_takes_no_type():
    d = doc()
    d["dimensions"][0]["attributes"]["Start Date"]["type"] = "fixed(0)"
    with pytest.raises(Exception) as exc:
        Model.from_dict(d)
    assert "is date, which takes no type" in str(exc.value)


def test_a_bad_date_in_the_document_is_refused():
    d = doc()
    d["dimensions"][0]["elements"]["E3"]["attributes"]["Start Date"] = "31/03/2025"
    with pytest.raises(Exception) as exc:
        Model.from_dict(d)
    assert "is not a date" in str(exc.value)


# ----- Rust against the reference ---------------------------------------------------------------

def test_rust_compiles_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    for k, rule in enumerate(RULES + [r for r, _ in ERRORS]):
        d = doc([rule if rule.startswith("rule ") else f"rule r for leaves: {rule}"])
        (tmp_path / f"c{k}").mkdir()
        assert rust(binary, d, tmp_path / f"c{k}") == python(d), rule
    for k, d in enumerate([doc()]):
        (tmp_path / f"d{k}").mkdir()
        assert rust(binary, d, tmp_path / f"d{k}") == python(d)
    bad = doc()
    bad["dimensions"][0]["elements"]["E3"]["attributes"]["Start Date"] = "31/03/2025"
    (tmp_path / "bad").mkdir()
    assert rust(binary, bad, tmp_path / "bad") == python(bad)


def test_rust_server_matches(binary, tmp_path):
    from test_rust_server import check_parity
    cells = [{"Employee": e, "Month": m, "PM": p} for e in EMPLOYEES for m in MONTHS for p in ("Days", "Tenure", "Hired", "Early")]
    attrs = [{"Employee": e, "#_Employee_": a} for e in EMPLOYEES for a in ("Start Date", "End Date", "Hired Text")]
    calls = [
        ("read_cells", {"cube": "Pay", "cells": cells}),
        ("read_cells", {"cube": "#_Employee", "cells": attrs}),
        *[("explain_cell", {"cube": "Pay", "cell": c}) for c in cells[::5]],
        ("create_sandbox", {"name": "s"}),
        ("write_cells", {"sandbox": "s", "cube": "#_Employee", "cells": [
            {"cell": {"Employee": "E3", "#_Employee_": "Start Date"}, "value": "1 March 2025"},
            {"cell": {"Employee": "E1", "#_Employee_": "End Date"}, "value": "2025-02-14"},
            {"cell": {"Employee": "E1", "#_Employee_": "Hired Text"}, "value": "soon"}]}),
        ("write_cells", {"sandbox": "s", "cube": "#_Employee", "cells": [
            {"cell": {"Employee": "E2", "#_Employee_": "Start Date"}, "value": "31/12/2025"}]}),
        ("read_cells", {"sandbox": "s", "cube": "Pay", "cells": cells}),
        ("read_cells", {"sandbox": "s", "cube": "#_Employee", "cells": attrs}),
        ("validate_sandbox", {"sandbox": "s"}),
        ("explain_cell", {"sandbox": "s", "cube": "Pay", "cell": {"Employee": "E1", "Month": "Jan", "PM": "Hired"}, "trace": True}),
        ("commit_sandbox", {"sandbox": "s"}),
        ("read_cells", {"cube": "Pay", "cells": cells}),
    ]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)
