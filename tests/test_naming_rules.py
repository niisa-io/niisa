# SPDX-License-Identifier: AGPL-3.0-only
"""The naming rules (stage plan, Nov 26): new names may not be empty, start with '#_' or run past
255 characters; names are tidied on the way in; names a model already has keep working. Both
engines answer every call the same."""

from __future__ import annotations

import json
import subprocess

import pytest

from niisa_ref.api import Api, NAME_LIMIT, name_problem
from niisa_ref.errors import StructureError
from niisa_ref.model import Model
from test_links_4b5 import hr_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir


def calls():
    sb = {"sandbox": "sb1"}
    long = "L" * (NAME_LIMIT + 1)
    return [
        ("create_sandbox", {}),
        ("add_elements", {**sb, "dimension": "Department", "elements": ["#_mine"]}),
        ("add_elements", {**sb, "dimension": "Department", "elements": [long]}),
        ("add_elements", {**sb, "dimension": "Department", "elements": ["M" * NAME_LIMIT]}),  # the longest allowed
        ("add_elements", {**sb, "dimension": "Department", "elements": ["Tab\\there", "Plan: 2027 [draft]!"]}),
        ("add_elements", {**sb, "dimension": "Department", "elements": ["x]"]}),
        ("add_elements", {**sb, "dimension": "Department", "elements": ["{curly}"]}),
        ("add_elements", {**sb, "dimension": "Department", "elements": ["[x]"]}),
        ("add_elements", {**sb, "dimension": "Department", "elements": ["Plan [draft] 2027", "a{b}"]}),
        ("add_attribute", {**sb, "dimension": "Department", "name": "#_attr", "kind": "text"}),
        ("add_attribute", {**sb, "dimension": "Department", "name": "Head", "kind": "text"}),
        ("load_dimension", {**sb, "dimension": "Department", "rows": [{"element": "#_x", "parent": ""}]}),
        ("load_dimension", {**sb, "dimension": "Department", "rows": [{"element": "Loaded", "parent": "", "#_bad": "v"}]}),
        ("add_dimension", {**sb, "dimension": {"name": "Region", "elements": {"": {}, "A": {}}}}),
        ("add_dimension", {**sb, "dimension": {"name": "Region", "hierarchies": {"#_H": ["World", "  A"]}}}),
        ("add_dimension", {**sb, "dimension": {"name": "Region", "hierarchies": {"Regions": ["World", "  A"]}}}),
        ("add_cube", {**sb, "cube": {"name": "C" * (NAME_LIMIT + 5), "dimensions": ["Region"]}}),
        ("rename", {**sb, "kind": "element", "from": "Ops", "to": long, "dimension": "Department"}),
        ("rename", {**sb, "kind": "element", "from": "Ops", "to": "Operations", "dimension": "Department"}),
        ("describe_model", {**sb, "dimension": "Department"}),
        ("diff_sandbox", sb), ("commit_sandbox", sb),
    ]


def test_naming_rules_match_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), calls(), guard=False)


@pytest.mark.parametrize("what,owner,name,start", [
    ("element", "Version", "", "An element of dimension 'Version' has an empty name."),
    ("cube", "", "   ", "A cube has an empty name."),
    ("attribute", "Month", "#_Year", "Attribute '#_Year' of dimension 'Month' starts with '#_'"),
    ("element", "Version", "x" * 256, "Element '" + "x" * 40 + "…' of dimension 'Version' is 256 characters long"),
])
def test_the_refusals_say_what_and_why(what, owner, name, start):
    assert name_problem(what, owner, name)[0].startswith(start)
    assert name_problem(what, owner, "Fine name: 2027 [draft]!") is None


def test_names_a_model_has_keep_working():
    """A model compiled with a name the rules now refuse opens, and other changes still commit."""
    doc = hr_doc()
    doc["dimensions"][0] = {"name": "Version", "elements": {"Actual": {}, "#_old": {}}}
    api = Api(Model.from_dict(doc), {})
    sb = api.create_sandbox()["sandbox"]
    api.add_elements(sandbox=sb, dimension="Version", elements=["Plan"])
    assert api.commit_sandbox(sb)["version"] == 1
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(StructureError, match="#_new"):
        api.add_elements(sandbox=sb, dimension="Version", elements=["#_new"])


def test_rust_keeps_names_a_model_has(binary, tmp_path):  # noqa: F811
    doc = hr_doc()
    doc["dimensions"][0] = {"name": "Version", "elements": {"Actual": {}, "#_old": {}}}
    root = tmp_path / "m"
    root.mkdir()
    (root / "model.json").write_text(json.dumps(doc))
    from niisa_ref.export import export_dir
    export_dir(root, root / "engine")
    lines = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}} for i, (t, a) in enumerate([
        ("create_sandbox", {}), ("add_elements", {"sandbox": "sb1", "dimension": "Version", "elements": ["Plan"]}),
        ("commit_sandbox", {"sandbox": "sb1"})], 1)]
    out = subprocess.run([str(binary), "serve", str(root / "engine"), "--memory-only"], input="\n".join(json.dumps(x) for x in lines) + "\n",
                         capture_output=True, text=True, timeout=60)
    answers = [json.loads(x)["result"] for x in out.stdout.splitlines()]
    assert not any(a["isError"] for a in answers), answers


def test_names_with_signs_work_in_rules():
    """Names holding : , ! ; ' " + / # ~ or paired brackets, accepted by the rules, can be named in
    a rule's reference as they are, with or without their dimension."""
    names = ["Plan: 2027", "a,b", "x[1]", 'say "hi"', "Bang!", "semi;colon", "it's", "plus+minus", "a/b", "#x", "~t", "a{b}", "Plan [draft] 2027"]
    assert all(name_problem("element", "Item", n) is None for n in names)
    doc = {"format": 1, "name": "t", "dimensions": [{"name": "Item", "elements": ["Src"] + names}, {"name": "M", "elements": ["Val", "Out"]}],
           "cubes": [{"name": "C", "dimensions": ["Item", "M"]}]}
    api = Api(Model.from_dict(doc), {})
    api.write_cells(cube="C", cells=[{"cell": {"Item": n, "M": "Val"}, "value": str(i + 1)} for i, n in enumerate(names)])
    for i, n in enumerate(names):
        for ref in (f"[{n}, M:Val]", f"[Item:{n}, M:Val]"):
            sb = api.create_sandbox()["sandbox"]
            api.save_rule(sandbox=sb, cube="C", rule=f"rule r for leaves: [Item:Src, M:Out] = {ref}")
            assert api.read_cells(sandbox=sb, cube="C", cells=[{"Item": "Src", "M": "Out"}])["cells"][0]["value"] == f"{i + 1}.00", (n, ref)
            api.discard_sandbox(sb)
