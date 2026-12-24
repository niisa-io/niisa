# SPDX-License-Identifier: AGPL-3.0-only
"""Input loading checks."""

import json

import pytest

from conftest import MODEL
from niisa_ref import DataError, Model, load_cube_data, load_evaluator

HEADER = "Entity,Account,Department,Time,Scenario,Currency,Measure,value\n"


def write(tmp_path, rows):
    path = tmp_path / "Finance.csv"
    path.write_text(HEADER + "".join(r + "\n" for r in rows))
    return path


def load(tmp_path, rows):
    model = Model.from_dict(MODEL)
    return load_cube_data(model, model.cube("Finance"), write(tmp_path, rows))


def test_valid_rows_load(tmp_path):
    data = load(tmp_path, ["AU01,Sales,Sales Dept,Jan,Actual,AUD,Local Amt,10.50", "AU01,Sales,Ops,Jan,Actual,AUD,Local Amt,0"])
    assert len(data) == 1


def test_consolidated_target_rejected(tmp_path):
    with pytest.raises(DataError) as info:
        load(tmp_path, ["Group,Sales,Sales Dept,Jan,Actual,AUD,Local Amt,1"])
    assert "Entity:Group" in info.value.problem


def test_rule_target_rejected(tmp_path):
    with pytest.raises(DataError) as info:
        load(tmp_path, ["AU01,Sales,Sales Dept,Jan,Actual,AUD,Reporting Amt,1"])
    assert "fx_reporting" in info.value.problem


def test_unknown_element_suggests(tmp_path):
    with pytest.raises(DataError) as info:
        load(tmp_path, ["AU01,Salse,Sales Dept,Jan,Actual,AUD,Local Amt,1"])
    assert "Sales" in info.value.valid_options


def test_too_many_decimals_rejected(tmp_path):
    with pytest.raises(DataError) as info:
        load(tmp_path, ["AU01,Headcount,Ops,Jan,Actual,AUD,Local Amt,1.25"])
    assert "fixed(1)" in info.value.problem


def test_duplicates_rejected(tmp_path):
    with pytest.raises(DataError):
        load(tmp_path, ["AU01,Sales,Ops,Jan,Actual,AUD,Local Amt,1", "AU01,Sales,Ops,Jan,Actual,AUD,Local Amt,2"])


def test_missing_columns(tmp_path):
    path = tmp_path / "Finance.csv"
    path.write_text("Entity,value\nAU01,1\n")
    model = Model.from_dict(MODEL)
    with pytest.raises(DataError) as info:
        load_cube_data(model, model.cube("Finance"), path)
    assert "Account" in info.value.problem


def test_model_directory_round_trip(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(MODEL))
    (tmp_path / "data" / "Finance.csv").write_text(HEADER + "NZ01,Sales,Sales Dept,Jan,Actual,NZD,Local Amt,1000.33\n")
    (tmp_path / "data" / "FX.csv").write_text("Currency,Time,FX Measure,value\nNZD,Jan,Rate,0.5\n")
    ev = load_evaluator(tmp_path)
    value = ev.read("Finance", {"Entity": "NZ01", "Account": "Sales", "Department": "Sales Dept", "Time": "Jan",
                                "Scenario": "Actual", "Currency": "NZD", "Measure": "Reporting Amt"})
    assert str(value) == "500.16"
