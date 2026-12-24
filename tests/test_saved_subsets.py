# SPDX-License-Identifier: AGPL-3.0-only
"""Saving subsets through the API (stage plan 8a.1): in a sandbox, seen by that sandbox's reads,
committed and reverted like data, refreshed with conflicts reported."""

from __future__ import annotations

import pytest

from conftest import FINANCE_INPUTS, model_doc_1
from niisa_ref import Model
from niisa_ref.api import Api, ApiError
from niisa_ref.errors import ModelError, RuleError, StructureError

KIWIS = {"picklist": {"elements": ["NZ01"], "mode": "only"}}
FX_LEAVES = {"hierarchy": {"below": "FX Translated", "leaves": True}}
F = {"Measure": "Local Amt", "Scenario": "Actual", "Time": "Jan"}


@pytest.fixture
def api():
    doc = model_doc_1()
    doc["dimensions"][1]["subsets"] = {"FX Accounts": FX_LEAVES, "Spare": {"picklist": {"elements": ["Sales"], "mode": "only"}}}
    rules = doc["cubes"][0]["rules"]
    rules[1] = {"rule": rules[1]["rule"].replace("Account:FX Translated", "Account:{FX Accounts}")}
    model = Model.from_dict(doc)
    a = Api(model, {c: {} for c in model.cubes})
    a.write_cells(None, "Finance", [{"cell": {"Entity": e, "Account": acc, "Department": d, "Time": t, "Scenario": "Actual",
                                              "Currency": c, "Measure": "Local Amt"}, "value": v} for e, acc, d, t, c, v in FINANCE_INPUTS])
    return a


def rows(api, subset, sandbox=None, dim="Entity"):
    return [r["row"] for r in api.read_slice("Finance", {"dimension": dim, "subset": subset}, filter=F, include_empty=True,
                                             sandbox=sandbox)["rows"]]


def own_subsets(api, dim="Entity", sandbox=None):
    return next(d for d in api.describe_model(sandbox)["dimensions"] if d["name"] == dim).get("subsets")


def test_saved_in_a_sandbox_and_committed(api):
    sb = api.create_sandbox()["sandbox"]
    out = api.save_subset("Entity", "Kiwis", sb, KIWIS)
    assert out["changes"] == [{"op": "save_subset", "dimension": "Entity", "subset": "Kiwis", "definition": KIWIS, "was": None}]
    assert rows(api, "Kiwis", sb) == ["NZ01"]
    with pytest.raises(ApiError, match="has no subset 'Kiwis'"):
        rows(api, "Kiwis")
    assert own_subsets(api, sandbox=sb) == [{"name": "Kiwis", "kind": "fixed list", "stages": ["picklist"]}] and own_subsets(api) is None
    assert api.diff_sandbox(sb)["structure"] == out["changes"]
    assert api.describe_model()["open_sandboxes"] == [{"id": sb, "name": sb, "writes": 0, "structure_changes": 1}]
    done = api.commit_sandbox(sb)
    assert (done["version"], done["structure_changes"], done["cells_changed"]) == (2, 1, 0)
    assert rows(api, "Kiwis") == ["NZ01"] and own_subsets(api) == [{"name": "Kiwis", "kind": "fixed list", "stages": ["picklist"]}]
    assert api.search_elements("kiw")["subsets"] == [{"dimension": "Entity", "subset": "Kiwis"}]


def test_replace_keeps_its_place_and_delete(api):
    sb = api.create_sandbox()["sandbox"]
    out = api.save_subset("Account", "spare", sb, {"picklist": {"elements": ["Services"], "mode": "only"}, "description": "Now Services"})
    assert out["changes"][0]["was"] == {"picklist": {"elements": ["Sales"], "mode": "only"}}
    assert own_subsets(api, "Account", sb) == [{"name": "FX Accounts", "kind": "dynamic", "stages": ["hierarchy"]}, {"name": "spare", "description": "Now Services", "kind": "fixed list", "stages": ["picklist"]}]
    assert rows(api, "spare", sb, "Account") == ["Services"]
    out = api.save_subset("Account", "SPARE", sb, delete=True)
    assert out["changes"][0] == {"op": "delete_subset", "dimension": "Account", "subset": "spare",
                                 "was": {"picklist": {"elements": ["Services"], "mode": "only"}, "description": "Now Services"}}
    assert own_subsets(api, "Account", sb) == [{"name": "FX Accounts", "kind": "dynamic", "stages": ["hierarchy"]}]
    api.commit_sandbox(sb)
    assert own_subsets(api, "Account") == [{"name": "FX Accounts", "kind": "dynamic", "stages": ["hierarchy"]}]


def test_scope_and_owner(api):
    sb = api.create_sandbox()["sandbox"]
    api.save_subset("Entity", "Mine", sb, {**KIWIS, "scope": "private", "owner": "ana"})
    assert own_subsets(api, sandbox=sb) == [{"name": "Mine", "scope": "private", "owner": "ana", "kind": "fixed list", "stages": ["picklist"]}]
    with pytest.raises(ModelError, match="has scope 'team'"):
        api.save_subset("Entity", "Bad", sb, {**KIWIS, "scope": "team"})


def test_revert_puts_back_definitions_not_changed_again(api):
    for name, definition in [("Kiwis", KIWIS), ("Other", KIWIS)]:
        sb = api.create_sandbox()["sandbox"]
        api.save_subset("Entity", name, sb, definition)
        api.commit_sandbox(sb)  # versions 2 and 3
    sb = api.create_sandbox()["sandbox"]
    api.save_subset("Entity", "Kiwis", sb, {"picklist": {"elements": ["AU01"], "mode": "only"}})
    api.save_subset("Entity", "Spare", sb, KIWIS)
    api.commit_sandbox(sb)  # version 4
    sb = api.create_sandbox()["sandbox"]
    api.save_subset("Entity", "Spare", sb, delete=True)
    api.commit_sandbox(sb)  # version 5
    out = api.create_sandbox(revert_version=4)
    assert out["structure_changes"] == 1 and out["structure_skipped"] == [{"dimension": "Entity", "subset": "Spare"}]
    assert rows(api, "Kiwis", out["sandbox"]) == ["NZ01"]
    out = api.create_sandbox(revert_version=2)
    assert out["structure_skipped"] == [{"dimension": "Entity", "subset": "Kiwis"}]
    out = api.create_sandbox(revert_version=3)
    api.commit_sandbox(out["sandbox"])
    assert [s["name"] for s in own_subsets(api)] == ["Kiwis"]


def test_refresh_keeps_the_sandbox_definition_and_reports_it(api):
    a = api.create_sandbox()["sandbox"]
    b = api.create_sandbox()["sandbox"]
    api.save_subset("Entity", "Kiwis", a, KIWIS)
    api.save_subset("Entity", "Kiwis", b, {"picklist": {"elements": ["AU01"], "mode": "only"}})
    api.save_subset("Entity", "Only B", b, KIWIS)
    api.commit_sandbox(a)
    diff = api.diff_sandbox(b)
    assert diff["base_structure_since_branch"] == [{"version": 2, "op": "save_subset", "dimension": "Entity", "subset": "Kiwis"}]
    assert {"dimension": "Entity", "subset": "Kiwis"} in diff["conflicts"]
    out = api.refresh_sandbox(b)
    assert out["conflicts"] == [{"dimension": "Entity", "subset": "Kiwis", "base_now": KIWIS,
                                 "sandbox_keeps": {"picklist": {"elements": ["AU01"], "mode": "only"}}}]
    assert api.diff_sandbox(b)["structure"][0]["was"] == KIWIS  # now relative to the new base
    api.commit_sandbox(b, keep_mine=True)
    assert rows(api, "Kiwis") == ["AU01"] and rows(api, "Only B") == ["NZ01"]


def test_from_sandbox_copies_structure(api):
    a = api.create_sandbox()["sandbox"]
    api.save_subset("Entity", "Kiwis", a, KIWIS)
    b = api.create_sandbox(from_sandbox=a)
    assert b["structure_changes"] == 1 and rows(api, "Kiwis", b["sandbox"]) == ["NZ01"]


def test_discard_and_op_id(api):
    sb = api.create_sandbox()["sandbox"]
    first = api.save_subset("Entity", "Kiwis", sb, KIWIS, op_id="k1")
    again = api.save_subset("Entity", "Kiwis", sb, {"picklist": {"elements": ["AU01"], "mode": "only"}}, op_id="k1")
    assert again == {**first, "replayed": True} and len(api.diff_sandbox(sb)["structure"]) == 1
    api.discard_sandbox(sb)
    assert own_subsets(api) is None


@pytest.mark.parametrize("call,error,words", [
    (lambda a, sb: a.save_subset("Entity", "Kiwis", None, KIWIS), StructureError, "Structure changes go in a sandbox"),
    (lambda a, sb: a.save_subset("Entty", "Kiwis", sb, KIWIS), ApiError, "There is no dimension 'Entty'"),
    (lambda a, sb: a.save_subset("Entity", "  ", sb, KIWIS), ModelError, "empty name"),
    (lambda a, sb: a.save_subset("Entity", "#_Mine", sb, KIWIS), ModelError, "reserved for the standard subsets"),
    (lambda a, sb: a.save_subset("Entity", "Kiwis", sb), ApiError, "Give the subset's definition"),
    (lambda a, sb: a.save_subset("Entity", "Kiwis", sb, KIWIS, delete=True), ApiError, "not both"),
    (lambda a, sb: a.save_subset("Entity", "Nope", sb, delete=True), ApiError, "has no subset 'Nope'"),
    (lambda a, sb: a.save_subset("Entity", "Bad", sb, {"hierarchy": {"below": "Nowhere"}}), ModelError, "Nowhere"),
    # a fixed list given without its picklist stage: refused with the picklist form (Nov 27)
    (lambda a, sb: a.save_subset("Entity", "Bad", sb, {"elements": ["AU01", "NZ01"]}), ModelError, "a fixed list of members is a picklist stage"),
    # A subset a rule targets changes through the compiler (8a.3): the rules must still compile.
    (lambda a, sb: a.save_subset("Account", "FX Accounts", sb, KIWIS), ModelError, "is not an element of 'Account'"),
    (lambda a, sb: a.save_subset("Account", "fx accounts", sb, delete=True), RuleError, "has no subset 'FX Accounts'"),
    (lambda a, sb: a.save_subset("Entity", "Kiwis", "sb99", KIWIS), ApiError, "no open sandbox 'sb99'"),
])
def test_refusals(api, call, error, words):
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(error, match=words):
        call(api, sb)
    assert api.diff_sandbox(sb).get("structure") is None  # nothing recorded


def test_describe_model_gives_each_subsets_kind_and_stages(api):
    """A saved subset is a fixed list (a picklist of only its members) or dynamic, with its stages
    and what besides structure it changes with (Nov 27: the Explorer showed every one as static)."""
    sb = api.create_sandbox()["sandbox"]
    api.save_subset("Entity", "Fixed", sb, {"picklist": {"elements": ["NZ01", "AU01"], "mode": "only"}, "sort": {"by": "name"}})
    api.save_subset("Entity", "Ruled", sb, {"hierarchy": {"below": "Group"}, "text": {"regex": "^AU"}})
    api.save_subset("Entity", "Plus", sb, {"hierarchy": {"below": "Group", "leaves": True}, "picklist": {"elements": ["Group"], "mode": "add_front"}})
    got = {s["name"]: s for s in own_subsets(api, sandbox=sb)}
    assert (got["Fixed"]["kind"], got["Fixed"]["stages"]) == ("fixed list", ["picklist", "sort"])
    assert (got["Ruled"]["kind"], got["Ruled"]["stages"]) == ("dynamic", ["hierarchy", "text"])
    assert (got["Plus"]["kind"], got["Plus"]["stages"]) == ("dynamic", ["hierarchy", "picklist"])
    assert "changes_with" not in got["Ruled"]
    assert rows(api, "Plus", sb)[0] == "Group"  # the total first, then its leaves
