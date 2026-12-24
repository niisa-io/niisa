# SPDX-License-Identifier: AGPL-3.0-only
"""An attribute's description (the user, Dec 3): what an attribute means, for agents choosing one
in a rule, filter or link mapping, and for people. In the model format ("description" in the
attribute's declaration), add_attribute's description, set_metadata with dimension and attribute,
and describe_model. In the reference, and in Rust at parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.model import ModelError
from test_rust_engine import binary  # noqa: F401 (a fixture)

REGION = "Sales region after the FY24 restructure; use for reporting, not the legal-entity rollup."


def doc(region=REGION):
    return {"format": 1, "name": "attrs",
            "dimensions": [{"name": "Entity", "elements": {"E1": {}, "E2": {}},
                            "attributes": {"Region": {"kind": "text", "description": region}, "Code": {"kind": "alias"},
                                           "Size": {"kind": "numeric", "type": "fixed(0)", "description": "Headcount band, 1 to 5."}}},
                           {"name": "Measure", "elements": ["Sales"]}],
            "cubes": [{"name": "C", "dimensions": ["Entity", "Measure"], "default_type": "fixed(2)"}]}


def model_dir(path: Path, d=None) -> Path:
    (path / "data").mkdir(parents=True, exist_ok=True)
    (path / "model.json").write_text(json.dumps(d or doc()))
    return path


def attrs(api, sandbox=None):
    d = api.describe_model(sandbox=sandbox) if sandbox else api.describe_model()
    return next(x for x in d["dimensions"] if x["name"] == "Entity")["attributes"]


def test_the_reference(tmp_path):
    api = Api(*load_model_dir(model_dir(tmp_path / "m")))
    assert attrs(api) == [{"name": "Region", "kind": "text", "description": REGION}, {"name": "Code", "kind": "alias"},
                          {"name": "Size", "kind": "numeric", "type": "fixed(0)", "description": "Headcount band, 1 to 5."}]
    api.create_sandbox(name="s")
    api.add_attribute(sandbox="sb1", dimension="Entity", name="Grp2", kind="text", description="Planning group for the FY26 budget.")
    api.set_metadata(sandbox="sb1", dimension="Entity", attribute="code", description="The ledger's entity code.")
    api.set_metadata(sandbox="sb1", dimension="Entity", attribute="Size", description="")  # "" clears
    got = {a["name"]: a.get("description") for a in attrs(api, "sb1")}
    assert got == {"Region": REGION, "Code": "The ledger's entity code.", "Size": None, "Grp2": "Planning group for the FY26 budget."}
    assert {a["name"]: a.get("description") for a in attrs(api)}["Code"] is None  # not until committed
    api.commit_sandbox(sandbox="sb1")
    assert {a["name"]: a.get("description") for a in attrs(api)} == got


def test_refusals(tmp_path):
    with pytest.raises(ModelError, match="description"):
        load_model_dir(model_dir(tmp_path / "bad", doc(region=7)))
    api = Api(*load_model_dir(model_dir(tmp_path / "m")))
    api.create_sandbox(name="s")
    for args, says in [({"attribute": "Region", "description": "x"}, "named with its dimension"),
                       ({"dimension": "Entity", "element": "E1", "attribute": "Region", "description": "x"}, "not both"),
                       ({"dimension": "Entity", "attribute": "Nope", "description": "x"}, "no attribute 'Nope'"),
                       ({"dimension": "Entity", "attribute": "Region", "unit": "x"}, "cannot be set on the attribute")]:
        with pytest.raises(Exception, match=says):
            api.set_metadata(sandbox="sb1", **args)
    with pytest.raises(Exception, match="description must be text"):
        api.add_attribute(sandbox="sb1", dimension="Entity", name="X", kind="text", description=3)


def test_rust_matches(binary, tmp_path):  # noqa: F811 (the fixture)
    from test_rust_server import check_parity
    calls = [("describe_model", {}),
             ("create_sandbox", {"name": "s"}),
             ("add_attribute", {"sandbox": "sb1", "dimension": "Entity", "name": "Grp2", "kind": "text", "description": "Planning group for the FY26 budget."}),
             ("add_attribute", {"sandbox": "sb1", "dimension": "Entity", "name": "X", "kind": "text", "description": 3}),
             ("set_metadata", {"sandbox": "sb1", "dimension": "Entity", "attribute": "code", "description": "The ledger's entity code."}),
             ("set_metadata", {"sandbox": "sb1", "dimension": "Entity", "attribute": "Size", "description": ""}),
             ("set_metadata", {"sandbox": "sb1", "attribute": "Region", "description": "x"}),
             ("set_metadata", {"sandbox": "sb1", "dimension": "Entity", "element": "E1", "attribute": "Region", "description": "x"}),
             ("set_metadata", {"sandbox": "sb1", "dimension": "Entity", "attribute": "Nope", "description": "x"}),
             ("set_metadata", {"sandbox": "sb1", "dimension": "Entity", "attribute": "Region", "unit": "x"}),
             ("describe_model", {"sandbox": "sb1"}),
             ("diff_sandbox", {"sandbox": "sb1"}),
             ("describe_model", {}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             ("describe_model", {}),
             # Renamed, it keeps its description.
             ("create_sandbox", {"name": "t"}),
             ("rename", {"sandbox": "sb2", "kind": "attribute", "dimension": "Entity", "from": "Region", "to": "Sales Region"}),
             ("describe_model", {"sandbox": "sb2"}),
             ("commit_sandbox", {"sandbox": "sb2"}),
             ("describe_model", {})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)


def test_set_from_the_explorer(binary, tmp_path):  # noqa: F811
    """The Attributes tab's Edit (set_description with dimension and attribute): a commit of its
    own; "" clears it; an unknown attribute is refused and leaves no sandbox open."""
    import subprocess
    from test_ui_4c import post
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        call = lambda tool, args: post(base, {"tool": tool, "arguments": args}, token)[1]  # noqa: E731
        version = lambda: call("describe_model", {})["result"]["context"]["base_version"]  # noqa: E731
        shown = lambda: {a["name"]: a.get("description") for a in call("describe_model", {})["result"]["dimensions"][0]["attributes"]}  # noqa: E731
        v = version()
        r = call("set_description", {"dimension": "Entity", "attribute": "Code", "description": "The ledger's entity code."})
        assert r["ok"], r
        assert version() == v + 1 and shown()["Code"] == "The ledger's entity code."
        assert call("set_description", {"dimension": "Entity", "attribute": "Region", "description": ""})["ok"]
        assert shown()["Region"] is None
        bad = call("set_description", {"dimension": "Entity", "attribute": "Nope", "description": "x"})
        assert not bad["ok"] and "Nope" in bad["result"]["problem"], bad
        assert call("describe_model", {})["result"]["open_sandboxes"] == []
    finally:
        proc.terminate()
        proc.wait(timeout=10)
