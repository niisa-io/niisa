# SPDX-License-Identifier: AGPL-3.0-only
"""niisa compile against the Python front end (niisa_ref): the same compiled model (engine
model.json and api.json) for every model, and the same error, word for word, for every invalid one.

NIISA_BIN points the tests at another binary (a build outside engine/target)."""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import MODEL, RULES, RULES_1, model_doc, model_doc_1
from niisa_ref import Model
from niisa_ref.errors import NiisaError
from niisa_ref.export import export_api, export_model
from test_graph_dimensions import graph_doc
from test_rust_engine import binary  # noqa: F401 (a fixture: compiler() asks for it by name)

ROOT = Path(__file__).resolve().parents[1]
IMPORTED = Path(os.environ.get("NIISA_IMPORTED_MODEL", "/nonexistent")) / "model.json"  # an imported real model, kept outside git


@pytest.fixture(scope="module")
def compiler(request):
    if os.environ.get("NIISA_BIN"):
        return Path(os.environ["NIISA_BIN"])
    return request.getfixturevalue("binary")


def compiled(path):
    """A file the Rust compiler wrote, without its checksum (integrity.rs)."""
    return {k: v for k, v in json.loads(path.read_text()).items() if k != "crc32"}


def rust(compiler, doc, tmp_path):
    (tmp_path / "m").mkdir(exist_ok=True)
    (tmp_path / "m" / "model.json").write_text(json.dumps(doc))
    out = subprocess.run([str(compiler), "compile", str(tmp_path / "m"), "--out", str(tmp_path / "e")], capture_output=True, text=True)
    if out.returncode:
        return {"error": json.loads(out.stderr.strip().splitlines()[-1])}
    return {"model": compiled((tmp_path / "e" / "model.json")), "api": compiled((tmp_path / "e" / "api.json"))}


def python(doc):
    try:
        model = Model.from_dict(copy.deepcopy(doc))
    except NiisaError as exc:
        d = exc.to_dict()
        return {"error": {"error": d["error"], "problem": d["problem"], "valid_options": d["valid_options"], "suggestion": d["suggestion"]}}
    return {"model": json.loads(json.dumps(export_model(model))), "api": json.loads(json.dumps(export_api(model)))}


def generated(name):
    path = ROOT / "generated" / name / "model.json"
    return json.loads(path.read_text()) if path.exists() else None


def hand_built_variants():
    from test_rust_server import hand_built_model_dir  # noqa: F401 (for its model edits)
    docs = {"hand built": MODEL, "hand built, graph": graph_doc(), "hand built, graph default": graph_doc(default="Avg")}
    doc = model_doc()
    doc["cubes"][0]["default_type"] = "fixed(5)"
    docs["hand built, default fixed(5)"] = doc
    doc = model_doc()  # numbers as written, leading zeros and all
    doc["cubes"][0]["rules"] = RULES + ["rule scaled at leaf_only: [Services, Reporting Amt] = [Local Amt] * 007.50 + 0.25 - 00.5"]
    docs["hand built, numbers"] = doc
    from conftest import CONSTANT_RULES
    doc = model_doc()  # rules with constant terms: their drivers leave the constants out
    doc["cubes"][0]["rules"] = CONSTANT_RULES + RULES
    docs["hand built, constant terms"] = doc
    doc = model_doc()  # a cube name of two words, referenced from a rule
    doc["cubes"][1]["name"] = "FX Rates"
    doc["cubes"][0]["rules"] = [r.replace("FX![", "FX  Rates ![") for r in RULES]
    docs["hand built, two-word cube"] = doc
    from test_attributes import attr_doc, rule_doc, underscore_doc, where_doc
    docs["hand built, attributes"] = attr_doc()
    docs["hand built, attribute names differing by '_'"] = underscore_doc()
    docs["hand built, attributes and rules"] = rule_doc()
    docs["hand built, more attributes"] = where_doc()
    docs["hand built, text"] = text_doc()
    doc = text_doc()  # a text measure: the first type dimension (Account) still decides where it types
    doc["dimensions"][6]["elements"]["Remark"] = {"type": "text"}
    doc["cubes"][0]["rules"] = RULES + ["rule hc at leaf_only: [Headcount, Currency:NZD] = [Currency:AUD]"]
    docs["hand built, text measure"] = doc
    return docs


def text_doc(rules=None, weight=0):
    """The hand-built model plus a text account, Comment, under a Notes total."""
    doc = model_doc()
    account = doc["dimensions"][1]
    account["hierarchies"]["Notes"] = ["Notes", "  ~Comment" if weight == 0 else "  Comment"]
    account["elements"]["Comment"] = {"type": "text"}
    if rules is not None:
        doc["cubes"][0]["rules"] = rules
    return doc


def text_edited(fn):
    doc = text_doc()
    fn(doc)
    return doc


MODELS = {**hand_built_variants(), **{f"generated {n}": generated(n) for n in ("tiny", "standard30k", "deep_wide10m")}}
MODELS["with settings"] = {**graph_doc(), "settings": {"max_new_spread_cells": 25, "decimal": ","}}
MODELS["format 1"] = model_doc_1()
MODELS["format 1, attributes"] = {"format": 1, **__import__("test_attributes").attr_doc()}
MODELS["format 1, attributes"]["cubes"][0]["rules"] = RULES_1
MODELS["format 1, numbers and division"] = model_doc_1()
MODELS["format 1, numbers and division"]["cubes"][0]["rules"] += [
    "rule scaled for leaves: [Services, Reporting Amt] = [Local Amt] * 007.50 / 2 + 0.25 - 00.5 / [Local Amt]",
    {"rule": "rule two_word for totals: [Salaries, Reporting Amt] = min([Local Amt], 3) / abs(FX![Closing Rate])", "description": ""}]
MODELS["settings empty"] = {**graph_doc(), "settings": {}}


@pytest.mark.parametrize("name", list(MODELS))
def test_compiled_models_match(compiler, tmp_path, name):
    doc = MODELS[name]
    if doc is None:
        pytest.skip(f"{name} is not generated here")
    assert rust(compiler, doc, tmp_path) == python(doc)


def test_imported_model_matches(compiler, tmp_path):
    if not IMPORTED.exists():
        pytest.skip("no imported model (set NIISA_IMPORTED_MODEL)")
    doc = json.loads(IMPORTED.read_text())
    assert rust(compiler, doc, tmp_path) == python(doc)


def with_rules(*extra, replace=False):
    doc = model_doc()
    doc["cubes"][0]["rules"] = list(extra) if replace else RULES + list(extra)
    return doc


def edited(path, value):
    doc = graph_doc()
    target = doc
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return doc


def attr_case(**changes):
    from test_attributes import attr_doc
    return attr_doc(**changes)


def attr_edited(fn):
    from test_attributes import attr_doc
    doc = attr_doc()
    fn(doc)
    return doc


INVALID = {
    "unknown element": with_rules("rule bad at leaf_only: [Revenu, Reporting Amt] = [Local Amt] * 2"),
    "unknown element, many close matches": with_rules("rule bad at leaf_only: [Saless, Reporting Amt] = [Local Amt] * 2"),
    "plain division": with_rules("rule bad at all_levels: [Margin %] = [Gross Margin] / [Revenue]", replace=True),
    "unknown function": with_rules("rule bad at leaf_only: [Reporting Amt] = sqrt([Local Amt])", replace=True),
    "wrong arity": with_rules("rule bad at leaf_only: [Reporting Amt] = safe_div([Local Amt])", replace=True),
    "bad level": with_rules("rule bad at somewhere: [Reporting Amt] = [Local Amt]", replace=True),
    "unreadable": with_rules("bad rule", replace=True),
    "unclosed bracket": with_rules("rule bad at leaf_only: [Reporting Amt] = [Local Amt", replace=True),
    "trailing text": with_rules("rule bad at leaf_only: [Reporting Amt] = [Local Amt] [Sales]", replace=True),
    "unexpected character": with_rules("rule bad at leaf_only: [Reporting Amt] = [Local Amt] # 2", replace=True),
    "two names": with_rules("rule bad at leaf_only: [Reporting Amt] = [Local Amt]", "rule bad at leaf_only: [Sales, Reporting Amt] = [Local Amt]", replace=True),
    "cycle": with_rules("rule a at leaf_only: [Sales, Reporting Amt] = [Services, Reporting Amt]",
                        "rule b at leaf_only: [Services, Reporting Amt] = [Sales, Reporting Amt]", replace=True),
    "cross cube unpinned": with_rules("rule bad at leaf_only: [Reporting Amt] = [Local Amt] * FX![Currency:AUD]", replace=True),
    "unknown cube": with_rules("rule bad at leaf_only: [Reporting Amt] = Nope![Rate]", replace=True),
    "dimension twice": with_rules("rule bad at leaf_only: [Reporting Amt, Measure:Local Amt] = [Local Amt]", replace=True),
    "bad type": edited(["dimensions", 1, "elements", "Headcount", "type"], "decimal(3)"),
    "too many places": edited(["dimensions", 1, "elements", "Headcount", "type"], "fixed(13)"),
    "float default": edited(["cubes", 0, "default_type"], "float"),
    "unknown dimension": edited(["cubes", 0, "dimensions"], ["Entity", "Acount"]),
    "unknown type dimension": edited(["cubes", 0, "type_dimensions"], ["Accounts"]),
    "odd indent": edited(["dimensions", 4], {"name": "Scenario", "hierarchies": {"H": ["Top", "   Odd"]}}),
    "too deep": edited(["dimensions", 4], {"name": "Scenario", "hierarchies": {"H": ["Top", "    Deep"]}}),
    "two roots": edited(["dimensions", 4], {"name": "Scenario", "hierarchies": {"H": ["Top", "Other"]}}),
    "listed twice": edited(["dimensions", 4], {"name": "Scenario", "hierarchies": {"H": ["Top", "  A", "  A"]}}),
    "cycle in dimension": edited(["dimensions", 4], {"name": "Scenario", "consolidations": {"A": ["B"], "B": ["A"]}}),
    "bad weight": edited(["dimensions", 4], {"name": "Scenario", "consolidations": {"A": [["Actual", "x"]]}}),
    "bad outline weight": edited(["dimensions", 4], {"name": "Scenario", "hierarchies": {"H": ["Top", "  *abc A"]}}),
    "different children": edited(["dimensions", 2, "hierarchies", "Other"], ["Everything", "  Back Office", "    Ops"]),
    "unknown default": edited(["dimensions", 4], {"name": "Scenario", "elements": ["Actual"], "default": "Nope"}),
    "no elements": edited(["dimensions", 4], {"name": "Scenario"}),
    "dimension twice in model": edited(["dimensions", 4], {"name": "entity", "elements": ["X"]}),
    "alias collision": edited(["dimensions", 1, "elements", "Headcount", "aliases"], ["Sales"]),
    "float summed": edited(["dimensions", 1, "hierarchies", "Statistics"], ["Statistics", "  Headcount", "  Margin %"]),
    "text summed": text_doc(weight=1),
    "cube declares a kind": edited(["cubes", 1, "kind"], "attribute"),
    "settings not an object": edited(["settings"], [1000]),
    "unknown setting": edited(["settings"], {"max_new_cells": 10}),
    "setting not a number": edited(["settings"], {"max_new_spread_cells": "1000"}),
    "setting a bool": edited(["settings"], {"max_new_spread_cells": True}),
    "decimal setting unknown": edited(["settings"], {"decimal": ";"}),
    "decimal setting not a string": edited(["settings"], {"decimal": 1}),
    "setting a float": edited(["settings"], {"max_new_spread_cells": 10.0}),
    "setting negative": edited(["settings"], {"max_new_spread_cells": -1}),
    "setting too large": edited(["settings"], {"max_new_spread_cells": 1_000_000_001}),
    "attribute kind": attr_case(attributes={"Region": {"kind": "string"}}),
    "attribute declaration not an object": attr_case(attributes={"X": "text"}),
    "attributes not an object": attr_case(attributes=["Region"]),
    "numeric attribute typed text": attr_case(attributes={"X": {"kind": "numeric", "type": "text"}}),
    "numeric attribute typed float": attr_case(attributes={"X": {"kind": "numeric", "type": "float"}}),
    "numeric attribute bad type": attr_case(attributes={"X": {"kind": "numeric", "type": "decimal"}}),
    "text attribute with a type": attr_case(attributes={"Region": {"kind": "text", "type": "fixed(2)"}}),
    "attribute twice": attr_case(attributes={"Region": {"kind": "text"}, "region": {"kind": "text"}}),
    "undeclared attribute value": attr_case(attributes={"Region": {"kind": "text"}}),
    "number for a text attribute": attr_case(elements={"AU01": {"attributes": {"Region": 5}}}),
    "bool for a text attribute": attr_case(elements={"AU01": {"attributes": {"Region": True}}}),
    "text for a number attribute": attr_case(elements={"AU01": {"attributes": {"Exclude FX": "yes"}}}),
    "decimals in an attribute": attr_case(elements={"AU01": {"attributes": {"Exclude FX": "1.5"}}}),
    "attribute too large": attr_case(elements={"AU01": {"attributes": {"Exclude FX": "1" + "0" * 18}}}),
    "long text attribute": attr_case(elements={"AU01": {"attributes": {"Region": "x" * 65_537}}}),
    "alias is a name": attr_case(elements={"AU01": {"attributes": {"Code": "NZ01"}}}),
    "alias twice": attr_case(elements={"AU01": {"attributes": {"Code": "X"}}, "NZ01": {"attributes": {"Code": "x"}}}),
    "reserved attribute dimension": attr_edited(lambda d: d["dimensions"].append({"name": "#_Entity_", "elements": ["x"]})),
    "reserved attribute cube": attr_edited(lambda d: d["cubes"].append({"name": "#_Entity", "dimensions": ["Entity"]})),
    "reserved dimension name, no attributes": edited(["dimensions", 0, "name"], " #_Mine"),
    "reserved cube name, no attributes": edited(["cubes", 0, "name"], "#_mine"),
    "'#' in a rule, not a cube": with_rules("rule x at leaf_only: [Reporting Amt] = #[Local Amt]", replace=True),
    "'#_' name in a rule without '!'": with_rules("rule x at leaf_only: [Reporting Amt] = #_FX + 1", replace=True),
    "'#' before a number in a rule": with_rules("rule x at leaf_only: [Reporting Amt] = #1", replace=True),
    "rule reads a text attribute": attr_edited(lambda d: d["cubes"][0].update(
        {"rules": ["rule r at all_levels: [Margin %, Currency:AUD] = #_Entity![#_Entity_:Region]"] + d["cubes"][0]["rules"]})),
    "two-word cube without brackets": with_rules("rule x at leaf_only: [Reporting Amt] = FX   Rates! Rate", replace=True),
    "text total": text_edited(lambda d: d["dimensions"][1]["elements"].update({"Notes": {"type": "text"}})),
    "text default": text_edited(lambda d: d["cubes"][0].update({"default_type": "text"})),
    "rule targets text": text_doc(RULES + ["rule copy at leaf_only: [Reporting Amt, Currency:AUD] = [Local Amt]"]),
    "rule reads text": text_doc(RULES + ["rule echo at all_levels: [Margin %, Currency:AUD] = [Comment]"]),
    "rule reads text in another cube": text_edited(lambda d: (d["dimensions"][7]["elements"].update({"Source": {"type": "text"}}),
                                                              d["cubes"][0].update({"rules": RULES + ["rule src at all_levels: [Margin %, Currency:AUD] = FX![Source]"]}))),
    "rule targets a text measure": text_edited(lambda d: (d["dimensions"][6]["elements"].update({"Remark": {"type": "text"}}),
                                                          d["cubes"][0].update({"rules": RULES + ["rule acct at leaf_only: [Sales, Currency:NZD] = [Currency:AUD]"]}))),
}


def subset_docs():
    """Every model document test_subsets.py builds, valid or not (recorded by running its tests),
    plus one per shared-syntax case with the pattern in a text stage."""
    import test_subsets as ts

    recorded = {}
    original = ts.doc

    def recording(subsets=None, **changes):
        d = original(subsets, **changes)
        recorded.setdefault(json.dumps(d, sort_keys=True), copy.deepcopy(d))
        return d

    ts.doc = recording
    try:
        for name in sorted(dir(ts)):
            test = getattr(ts, name)
            if not name.startswith("test_") or not callable(test):
                continue
            params = [m for m in getattr(test, "pytestmark", []) if m.name == "parametrize"]
            for args in (params[0].args[1] if params else [()]):
                if params and name.startswith("test_shared_syntax"):
                    ts.doc({"S": {"text": {"regex": args[0]}}})
                else:
                    test(*args)
    finally:
        ts.doc = original
    return list(recorded.values())


SUBSET_DOCS = subset_docs()


@pytest.mark.parametrize("i", range(len(SUBSET_DOCS)))
def test_subset_models_match(compiler, tmp_path, i):
    """Subset definitions: the same checked, resolved subsets in api.json, or the same error."""
    assert rust(compiler, SUBSET_DOCS[i], tmp_path) == python(SUBSET_DOCS[i])


from test_format import INVALID_1, with_fx_subset  # noqa: E402

INVALID.update({f"format 1: {name}": doc for name, (doc, _) in INVALID_1.items()})


def data_subset_target(subset):
    doc = with_fx_subset("[Reporting Amt, Entity:{Chosen}]")
    doc["dimensions"][0]["attributes"] = {"Region": {"kind": "text"}}
    doc["dimensions"][0]["elements"] = {"AU01": {"attributes": {"Region": "APAC"}}}
    doc["dimensions"][0]["subsets"] = {"Chosen": subset}
    return doc


INVALID.update({
    "subset target: unknown, qualified": with_fx_subset("[Reporting Amt, Account:{Nope}]"),
    "subset target: unknown": with_fx_subset("[Reporting Amt, {Nope}]"),
    "subset target: close names": with_fx_subset("[Reporting Amt, {FX Acounts}]"),
    "subset target: ambiguous": with_fx_subset("[Reporting Amt, {#_Leaves}]"),
    "subset target: unknown dimension": with_fx_subset("[Reporting Amt, Acount:{FX Accounts}]"),
    "subset target: dimension twice": with_fx_subset("[Reporting Amt, Account:{FX Accounts}, Account:Sales]"),
    "subset target: empty": with_fx_subset("[Reporting Amt, Account:{None}]", {"None": {"text": {"regex": "^zzz"}}}),
    "subset target: where": data_subset_target({"where": {"Region": "APAC"}}),
    "subset target: text on an attribute": data_subset_target({"text": {"regex": "AP", "on": "Region"}}),
    "subset target: data": data_subset_target({"data": {"cube": "Finance", "top": 1, "cell": {
        "Account": "Sales", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}}}),
    "subset in a reference": with_fx_subset("[Reporting Amt]") | {"cubes": [
        {**model_doc_1()["cubes"][0], "rules": ["rule m for all: [Margin %] = [Gross Margin, Account:{#_Leaves}]"]}, model_doc_1()["cubes"][1]]},
})
from test_format import NAMED_RULES, named_doc  # noqa: E402

INVALID.update({f"names as written: {i}": named_doc(rule) for i, rule in enumerate([
    "rule q for leaves: [Ratio (x, Reporting Amt] = [Local Amt]",
    "rule q for leaves: [Mix [a, Reporting Amt] = [Local Amt]",
    "rule q for leaves: [Acount:Sales, Reporting Amt] = [Local Amt]",
    "rule q for leaves: [Account:Sales, Account:Services, Reporting Amt] = [Local Amt]",
    "rule q for leaves: [Reporting Amt] = FX![Rate, Currency:AU]",
    "rule q for leaves: [Reporting Amt] = FX![Rate, Currncy:AUD, x]",
    "rule q for leaves: [Ratio (x, y), Reporting Amt] = [Rate: Plan, Local Amt, Account:Mix [a]]",
    "rule q for leaves: [Reporting Amt, {Nope, x}] = [Local Amt]",
    "rule q for leaves: [Reporting Amt, Account:{FX Accounts}, y] = [Local Amt]",
])})
NAMED = {"all": named_doc(*NAMED_RULES), **{f"rule {i}": named_doc(r) for i, r in enumerate(NAMED_RULES)},
         "subset with a comma": {**named_doc("rule q for leaves: [Reporting Amt, Account:{Odd, Even}] = [Local Amt]")}}
NAMED["subset with a comma"]["dimensions"][1]["subsets"] = {"Odd, Even": {"picklist": {"elements": ["Mix [a]"], "mode": "only"}}}
# An element named like a qualified name: 'Currency:AUD' reads as the qualifier first.
NAMED["element named like a qualifier"] = named_doc("rule q for leaves: [Reporting Amt, Currency:AUD, Account:Sales] = [Local Amt] * 2")
NAMED["element named like a qualifier"]["dimensions"][1]["hierarchies"]["Statistics"] += ["  Currency:AUD"]


@pytest.mark.parametrize("name", list(NAMED))
def test_names_as_written_match(compiler, tmp_path, name):
    """Format 1 names written as they are (commas, colons, brackets, apostrophes): the same
    compiled rules in both engines."""
    expected = python(NAMED[name])
    assert "model" in expected, expected
    assert rust(compiler, NAMED[name], tmp_path) == expected


INVALID.update({
    "subset scope unknown": with_fx_subset("[Reporting Amt, Account:{FX Accounts}]", {"FX Accounts": {"scope": "team"}}),
    "subset scope not text": with_fx_subset("[Reporting Amt, Account:{FX Accounts}]", {"FX Accounts": {"scope": 1}}),
    "subset owner not text": with_fx_subset("[Reporting Amt, Account:{FX Accounts}]", {"FX Accounts": {"owner": ["a"]}}),
    "private subset as a target": with_fx_subset("[Reporting Amt, Account:{FX Accounts}]", {
        "FX Accounts": {"hierarchy": {"below": "FX Translated", "leaves": True}, "scope": "private", "owner": "ana"}}),
})
SCOPED = with_fx_subset("[Reporting Amt, Account:{FX Accounts}]", {
    "FX Accounts": {"hierarchy": {"below": "FX Translated", "leaves": True}, "owner": "ana"},
    "Mine": {"hierarchy": {"below": "EBITDA"}, "scope": "private", "owner": "ben"},
    "Unused": {"picklist": {"elements": ["Sales"], "mode": "only"}, "scope": "shared"}})


def test_subset_scope_and_rule_use_match(compiler, tmp_path):
    """Scope and owner, and which subsets rule targets name (in_rules), the same in both engines."""
    expected = python(SCOPED)
    subsets = {s["name"]: s for d in expected["api"]["dimensions"] for s in d["subsets"] if d["name"] == "Account"}
    assert subsets["FX Accounts"].get("in_rules") and subsets["FX Accounts"]["owner"] == "ana" and "scope" not in subsets["FX Accounts"]
    assert subsets["Mine"]["scope"] == "private" and not subsets["Mine"].get("in_rules") and "scope" not in subsets["Unused"]
    assert rust(compiler, SCOPED, tmp_path) == expected


SUBSET_TARGETS = {
    "qualified": with_fx_subset("[Reporting Amt, Account:{FX Accounts}]"),
    "picklist, sorted": with_fx_subset("[Reporting Amt, {FX Picks}]"),
    "spacing and case": with_fx_subset("[{ fx accounts }, Reporting Amt]"),
    "name pattern": with_fx_subset("[Reporting Amt, Account:{S Names}]"),
    "standard subset, totals rule": with_fx_subset("[Reporting Amt, Account:{#_Leaves}]").__class__(
        with_fx_subset("[Reporting Amt, Account:{FX Accounts}]"), cubes=[
            {**model_doc_1()["cubes"][0], "rules": model_doc_1()["cubes"][0]["rules"] + [
                "rule tot for totals: [Local Amt, Department:{Two Depts}, Account:{#_Level 1}] = 1"]}, model_doc_1()["cubes"][1]],
        dimensions=[d if d["name"] != "Department" else {**d, "subsets": {"Two Depts": {"picklist": {"elements": ["Front Office", "Ops"], "mode": "add_end"},
                                                                                          "hierarchy": {"below": "Back Office", "depth": 1}}}}
                    for d in with_fx_subset("[Reporting Amt, Account:{FX Accounts}]")["dimensions"]]),
}


@pytest.mark.parametrize("name", list(SUBSET_TARGETS))
def test_subset_targets_match(compiler, tmp_path, name):
    """A format 1 target naming a subset: the same compiled rule regions in both engines."""
    assert rust(compiler, SUBSET_TARGETS[name], tmp_path) == python(SUBSET_TARGETS[name])


@pytest.mark.parametrize("name", list(INVALID))
def test_errors_match(compiler, tmp_path, name):
    expected = python(INVALID[name])
    assert "error" in expected, name  # the case really is invalid
    assert rust(compiler, INVALID[name], tmp_path) == expected


@pytest.mark.parametrize("name", ["tiny", "standard30k"])
def test_parquet_data_matches_python_export(compiler, tmp_path, name):
    """Data given as Parquet (dictionary strings, decimal128 values): niisa compile stores the
    same cells as the Python exporter."""
    from niisa_ref.export import export_dir

    model_dir = ROOT / "generated" / name
    if not (model_dir / "data").exists():
        pytest.skip(f"generated/{name} is not available")
    out = subprocess.run([str(compiler), "compile", str(model_dir), "--out", str(tmp_path / "rust")], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert all(d["refused"] == 0 for d in json.loads(out.stdout)["data"])
    export_dir(model_dir, tmp_path / "py")
    for cube in ("Finance", "FX"):
        dumps = []
        for side in ("rust", "py"):
            target = tmp_path / f"{side}-{cube}.csv"
            subprocess.run([str(compiler), "dump", str(tmp_path / side), cube, str(target)], check=True, capture_output=True)
            dumps.append(target.read_text())
        assert dumps[0] == dumps[1], cube
        assert dumps[0].count("\n") > 10


def test_format_0_warns(compiler, tmp_path):
    """The compile report warns about a document without "format", and only then."""
    from niisa_ref.model import FORMAT_0_WARNING
    for doc, warnings in [(MODEL, [FORMAT_0_WARNING]), (model_doc_1(), None)]:
        (tmp_path / "m").mkdir(exist_ok=True)
        (tmp_path / "m" / "model.json").write_text(json.dumps(doc))
        out = subprocess.run([str(compiler), "compile", str(tmp_path / "m"), "--out", str(tmp_path / "e")], capture_output=True, text=True, check=True)
        assert json.loads(out.stdout).get("warnings") == warnings


# ----- security step 1a: element grants (niisa_ref/grants.py) -----------------------------------

def granted(grants, dim="Account", **subsets):
    """SCOPED with a data-stage subset, and grants on one dimension."""
    doc = copy.deepcopy(SCOPED)
    acc = doc["dimensions"][1]
    acc["subsets"]["Top"] = {"hierarchy": {"below": "EBITDA", "leaves": True},
                             "data": {"cube": "Finance", "cell": {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual",
                                                                  "Currency": "AUD", "Measure": "Local Amt"}, "top": 2}}
    acc["subsets"].update(subsets)
    next(d for d in doc["dimensions"] if d["name"] == dim)["grants"] = grants
    return doc


G = {"role": "APAC planners", "element": "Sales", "right": "write"}
GRANT_DOCS = {
    "an element, a subset, a standard subset": granted([G, {"role": "Auditors", "subset": "fx accounts", "right": "read"},
                                                        {"role": "Auditors", "subset": "#_Leaves", "right": "none"},
                                                        {"role": " apac   planners ", "element": "services", "right": "none"}]),
    "another dimension": granted([{"role": "R", "element": "AU01", "right": "read"}], dim="Entity"),
    "empty list": granted([]),
    "not a list": granted({"role": "R"}),
    "not an object": granted([G, "R"]),
    "unknown key": granted([{**G, "rigth": "read"}]),
    "no role": granted([{"element": "Sales", "right": "read"}]),
    "blank role": granted([{**G, "role": "  "}]),
    "role not text": granted([{**G, "role": 3}]),
    "both": granted([{**G, "subset": "FX Accounts"}]),
    "neither, write": granted([{"role": "R", "right": "write"}]),  # step 5a: a right on the dimension is none or read
    "dimension twice": granted([{"role": "R", "right": "none"}, {"role": "r", "right": "read"}]),
    "bad right": granted([{**G, "right": "admin"}]),
    "no right": granted([{"role": "R", "element": "Sales"}]),
    "right not text": granted([{**G, "right": 2}]),
    "unknown element": granted([{**G, "element": "Salse"}]),
    "element not text": granted([{**G, "element": 7}]),
    "unknown subset": granted([{"role": "R", "subset": "FX Acounts", "right": "read"}]),
    "private subset": granted([{"role": "R", "subset": "Mine", "right": "read"}]),
    "data stage": granted([{"role": "R", "subset": "Top", "right": "read"}]),
    "twice": granted([G, {**G, "element": "SALES", "right": "read"}]),
    "twice, a subset": granted([{"role": "R", "subset": "Unused", "right": "read"}, {"role": "r", "subset": "unused", "right": "none"}]),
}


@pytest.mark.parametrize("name", list(GRANT_DOCS))
def test_grant_models_match(compiler, tmp_path, name):
    """Grants: the same model, or the same error, from both engines."""
    assert rust(compiler, GRANT_DOCS[name], tmp_path) == python(GRANT_DOCS[name])


def test_grants_checked_in_the_reference():
    ok = python(GRANT_DOCS["an element, a subset, a standard subset"])
    assert "model" in ok, ok
    from niisa_ref.model import Model
    m = Model.from_dict(copy.deepcopy(GRANT_DOCS["an element, a subset, a standard subset"]))
    assert m.grants["Account"] == [{"role": "APAC planners", "element": "Sales", "right": "write"},
                                   {"role": "Auditors", "subset": "FX Accounts", "right": "read"},
                                   {"role": "Auditors", "subset": "#_Leaves", "right": "none"},
                                   {"role": "apac planners", "element": "Services", "right": "none"}]
    for name, doc in GRANT_DOCS.items():
        if name not in ("an element, a subset, a standard subset", "another dimension", "empty list"):
            assert "error" in python(doc), name
