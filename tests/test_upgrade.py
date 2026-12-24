# SPDX-License-Identifier: AGPL-3.0-only
"""niisa upgrade: a format 0 model document rewritten as format 1 compiles to the same rules,
with free-form attributes declared and unknown keys refused."""

from __future__ import annotations

import copy
import json
import subprocess

import pytest

from conftest import MODEL, model_doc
from niisa_ref import Model
from niisa_ref.export import export_model
from test_rust_compile import MODELS, compiler  # noqa: F401 (compiler is a fixture)
from test_rust_engine import binary  # noqa: F401


def upgrade(compiler, doc, tmp_path, dry_run=True):
    (tmp_path / "m").mkdir(exist_ok=True)
    (tmp_path / "m" / "model.json").write_text(json.dumps(doc))
    args = [str(compiler), "upgrade", str(tmp_path / "m")] + (["--dry-run"] if dry_run else [])
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode:
        return {"error": json.loads(out.stderr.strip().splitlines()[-1])}
    return json.loads(out.stdout)


def rules_of(doc):
    """Each model cube's compiled rules (name, level, target, refs, expression), without their text."""
    model = Model.from_dict(copy.deepcopy(doc))
    out = {}
    for cube in export_model(model)["cubes"]:
        if cube["kind"] == "model":
            out[cube["name"]] = [{k: v for k, v in r.items() if k != "text"} for r in cube["rules"]]
    return out


def tricky_rules():
    """Divisions nested, in sums and products, with references holding "(" and ")"."""
    doc = model_doc()
    doc["dimensions"][1]["hierarchies"]["Statistics"] += ["  Ratio (x)"]
    doc["cubes"][0]["rules"] = [
        "rule a at leaf_only: [Services, Reporting Amt] = [Local Amt] - safe_div([Sales, Local Amt] + 1, [Materials, Local Amt] * 2)",
        "rule b at all_levels: [Margin %] = SAFE_DIV ( safe_div([Gross Margin, Reporting Amt], [Revenue, Reporting Amt]) , 2 ) * 100",
        "rule c at totals_only: [Ratio (x), Local Amt] = safe_div(-[Headcount, Local Amt], [Salaries, Local Amt] - [Sales, Local Amt])"
        " + safe_div([Headcount, Local Amt] * 3, FX![Rate, Currency:AUD]) - safe_div(1, abs([Sales, Local Amt]))",
        "rule d at leaf_only: [Materials, Reporting Amt] = safe_div([Local Amt], FX![Rate])",
    ]
    return doc


CASES = {name: doc for name, doc in MODELS.items() if doc is not None and "format" not in doc}
CASES["tricky divisions"] = tricky_rules()


@pytest.mark.parametrize("name", list(CASES))
def test_upgraded_model_compiles_to_the_same_rules(compiler, tmp_path, name):
    doc = CASES[name]
    result = upgrade(compiler, doc, tmp_path)
    assert "error" not in result, result
    upgraded = result["model.json"]
    assert next(iter(upgraded)) == "format" and upgraded["format"] == 1
    assert rules_of(upgraded) == rules_of(doc)
    assert all("safe_div" not in json.dumps(c.get("rules", [])) and " at " not in json.dumps(c.get("rules", []))
               for c in upgraded["cubes"])


def test_free_form_attributes_are_declared(compiler, tmp_path):
    doc = model_doc()
    doc["dimensions"][0]["elements"] = {"AU01": {"attributes": {"Region": "APAC", "Weight": 1.25, "Code": 7}},
                                        "NZ01": {"attributes": {"Region": "APAC", "Weight": 2, "Code": None}}}
    result = upgrade(compiler, doc, tmp_path)
    assert result["attributes_declared"] == {"Entity": {"Region": {"kind": "text"}, "Weight": {"kind": "numeric", "type": "fixed(2)"},
                                                        "Code": {"kind": "numeric", "type": "fixed(0)"}}}
    Model.from_dict(result["model.json"])


def test_refusals(compiler, tmp_path):
    doc = {**model_doc(), "colour": "red"}
    doc["cubes"][0]["owner"] = "me"
    error = upgrade(compiler, doc, tmp_path)["error"]
    assert "'colour'" in error["problem"] and "cube 'Finance': 'owner'" in error["problem"]
    doc = model_doc()
    doc["dimensions"][0]["elements"] = {"AU01": {"attributes": {"Region": "APAC"}}, "NZ01": {"attributes": {"Region": 5}}}
    assert "mixes kinds of value" in upgrade(compiler, doc, tmp_path)["error"]["problem"]


def test_writes_the_file_and_keeps_the_original(compiler, tmp_path):
    result = upgrade(compiler, MODEL, tmp_path, dry_run=False)
    assert result["backup"].endswith("model.format0.json")
    assert json.loads((tmp_path / "m" / "model.format0.json").read_text()) == MODEL
    upgraded = json.loads((tmp_path / "m" / "model.json").read_text())
    assert upgraded["format"] == 1 and rules_of(upgraded) == rules_of(MODEL)
    assert upgrade(compiler, upgraded, tmp_path, dry_run=False) == {"format": 1, "unchanged": True}
