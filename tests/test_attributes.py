# SPDX-License-Identifier: AGPL-3.0-only
"""Attributes (milestone 7b), step 1 in the reference: declarations, generated attribute cubes
(kind 'attribute', an ordinary cube read and written with the usual tools), cube kinds, values
from the model document, and the model errors."""

from __future__ import annotations

import pytest

from conftest import build, model_doc
from decimal import Decimal

from niisa_ref import DataError, Model, ModelError, RuleError
from niisa_ref.evaluator import Evaluator
from niisa_ref.api import Api, ApiError


def attr_doc(**changes):
    """The hand-built model with Entity attributes: an alias, a text and a numeric one."""
    doc = model_doc()
    entity = doc["dimensions"][0]
    entity["attributes"] = {"Code": {"kind": "alias"}, "Region": {"kind": "text"}, "Exclude FX": {"kind": "numeric", "type": "fixed(0)"}}
    entity["elements"] = {
        "Group": {"attributes": {"Code": "GRP", "Region": "Global", "Exclude FX": 7}},
        "AU01": {"attributes": {"Code": "E01", "Region": "APAC", "Exclude FX": 1}},
        "NZ01": {"attributes": {"Code": "E02", "Region": "APAC"}},
    }
    for key, value in changes.items():
        entity[key] = value
    return doc


def api_for(doc=None):
    model, ev = build(doc or attr_doc())
    return Api(model, {c: dict(ev.states[c].inputs) for c in model.cubes})


def attr(api, element, attribute, sandbox=None):
    cell = {"Entity": element, "#_Entity_": attribute}
    return api.read_cells("#_Entity", [cell], sandbox=sandbox)["cells"][0]["value"]


def test_attribute_cube_is_generated():
    model = Model.from_dict(attr_doc())
    cube = model.cube("#_Entity")
    assert cube.kind == "attribute" and cube.of == "Entity"
    assert [d.name for d in cube.dims] == ["Entity", "#_Entity_"]
    assert cube.dims[0] is model.dimensions["Entity"]  # the real dimension, so rules elsewhere share it
    adim = model.dimensions["#_Entity_"]
    assert [(e.name, str(e.numeric_type)) for e in adim.elements] == [("Code", "text"), ("Region", "text"), ("Exclude FX", "fixed(0)")]
    assert model.cube("Finance").kind == "model"


def test_values_read_through_the_usual_tools():
    api = api_for()
    assert attr(api, "AU01", "Region") == "APAC" and attr(api, "AU01", "Code") == "E01"
    assert attr(api, "AU01", "Exclude FX") == "1"
    assert attr(api, "NZ01", "Exclude FX") is None
    # A total's attribute is its own value, not a sum of its children's (7, not 1).
    assert attr(api, "Group", "Exclude FX") == "7" and attr(api, "Group", "Region") == "Global"
    s = api.read_slice("#_Entity", rows={"dimension": "Entity", "parent": "Group"}, filter={"#_Entity_": "Region"})
    assert {r["row"]: r["value"] for r in s["rows"]} == {"AU01": "APAC", "NZ01": "APAC"}


def test_describe_model_shows_kinds_and_attributes():
    d = api_for().describe_model()
    cubes = {c["name"]: c for c in d["cubes"]}
    assert cubes["Finance"]["kind"] == "model" and "of" not in cubes["Finance"]
    assert cubes["#_Entity"]["kind"] == "attribute" and cubes["#_Entity"]["of"] == "Entity"
    entity = next(x for x in d["dimensions"] if x["name"] == "Entity")
    assert entity["attributes"] == [{"name": "Code", "kind": "alias"}, {"name": "Region", "kind": "text"},
                                    {"name": "Exclude FX", "kind": "numeric", "type": "fixed(0)"}]
    assert entity["attribute_cube"] == "#_Entity"
    plain = api_for(model_doc()).describe_model()
    assert all(c["kind"] == "model" for c in plain["cubes"])
    assert all("attributes" not in x for x in plain["dimensions"])


def test_write_commit_history_and_revert():
    api = api_for()
    cell = {"Entity": "Group", "#_Entity_": "Region"}  # a total's attribute is writable
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "#_Entity", [{"cell": cell, "value": "Worldwide"}])
    assert attr(api, "Group", "Region", sb) == "Worldwide" and attr(api, "Group", "Region") == "Global"
    v = api.commit_sandbox(sb)["version"]
    assert attr(api, "Group", "Region") == "Worldwide"
    hist = api.explain_cell("#_Entity", cell)["history"]
    assert [(h["old"], h["new"]) for h in hist] == [("Global", "Worldwide")]
    api.commit_sandbox(api.create_sandbox(revert_version=v)["sandbox"])
    assert attr(api, "Group", "Region") == "Global"
    api.write_cells(None, "#_Entity", [{"cell": {"Entity": "AU01", "#_Entity_": "Exclude FX"}, "value": "0"}])
    assert attr(api, "AU01", "Exclude FX") is None


def test_undeclared_attributes_stay_free_form():
    doc = model_doc()
    doc["dimensions"][0]["elements"] = {"AU01": {"attributes": {"Currency": "AUD"}}}
    model = Model.from_dict(doc)
    assert model.dimensions["Entity"].resolve("AU01").attributes == {"Currency": "AUD"}
    assert all(c.kind == "model" for c in model.cubes.values()) and "#_Entity_" not in model.dimensions


@pytest.mark.parametrize("case,doc,message", [
    ("bad kind", lambda: attr_doc(attributes={"Region": {"kind": "string"}}), "Attribute 'Region' of 'Entity' has kind 'string'"),
    ("numeric text", lambda: attr_doc(attributes={"X": {"kind": "numeric", "type": "text"}}), "Numeric attribute 'X' of 'Entity' has type text"),
    ("numeric float", lambda: attr_doc(attributes={"X": {"kind": "numeric", "type": "float"}}), "Numeric attribute 'X' of 'Entity' has type float"),
    ("declaration not an object", lambda: attr_doc(attributes={"X": "text"}), "Attribute 'X' of 'Entity' has kind None"),
    ("type on text", lambda: attr_doc(attributes={"Region": {"kind": "text", "type": "fixed(2)"}}), "is text, which takes no type"),
    ("twice", lambda: attr_doc(attributes={"Region": {"kind": "text"}, "region": {"kind": "text"}}), "declares attribute 'region' twice"),
    ("undeclared value", lambda: attr_doc(attributes={"Region": {"kind": "text"}}), "has a value for attribute 'Code', which 'Entity' does not declare"),
    ("number for text", lambda: attr_doc(elements={"AU01": {"attributes": {"Region": 5}}}), "is a text cell, but the value 5 is not text"),
    ("text for number", lambda: attr_doc(elements={"AU01": {"attributes": {"Exclude FX": "yes"}}}), "is a fixed(0) cell, but the value yes is not a number"),
    ("decimals", lambda: attr_doc(elements={"AU01": {"attributes": {"Exclude FX": "1.5"}}}), "more decimals than its type fixed(0) allows"),
    ("alias is a name", lambda: attr_doc(elements={"AU01": {"attributes": {"Code": "NZ01"}}}), "is the name of element 'NZ01'"),
    ("alias twice", lambda: attr_doc(elements={"AU01": {"attributes": {"Code": "X"}}, "NZ01": {"attributes": {"Code": "x"}}}),
     "is given to both 'AU01' and 'NZ01'"),
])
def test_model_errors(case, doc, message):
    with pytest.raises(ModelError, match=message.replace("(", r"\(").replace(")", r"\)")):
        Model.from_dict(doc())


def test_reserved_names():
    # '#_' starts only the names niisa generates, so a model cannot declare one, attributes or not.
    for doc in (attr_doc(), model_doc()):
        doc["dimensions"].append({"name": "#_Entity_", "elements": ["x"]})
        with pytest.raises(ModelError, match="Dimension '#_Entity_' starts with '#_', which is reserved"):
            Model.from_dict(doc)
    doc = model_doc()
    doc["cubes"].append({"name": " #_other", "dimensions": ["Entity"]})
    with pytest.raises(ModelError, match="Cube ' #_other' starts with '#_', which is reserved"):
        Model.from_dict(doc)
    # The old English names, and '#' without the underscore, are ordinary names.
    doc = attr_doc()
    doc["dimensions"].append({"name": "Entity Attribute", "elements": ["x"]})
    doc["cubes"].append({"name": "Entity Attributes", "dimensions": ["Entity"]})
    doc["cubes"].append({"name": "#Notes", "dimensions": ["Entity"]})
    model = Model.from_dict(doc)
    assert model.cube("Entity Attributes").kind == "model" and model.cube("#_Entity").kind == "attribute"


def underscore_doc():
    """Entity's attribute dimension and Entity_'s attribute cube are both '#_Entity_'; cubes and
    dimensions have separate names, and rules tell them apart by position."""
    doc = attr_doc()
    doc["dimensions"].append({"name": "Entity_", "elements": {"x": {"attributes": {"Size": 4}}},
                              "attributes": {"Size": {"kind": "numeric", "type": "fixed(0)"}}})
    doc["cubes"][0]["rules"] = ["rule r at leaf_only: [Reporting Amt, Account:Salaries] = "
                                "#_Entity![#_Entity_:Exclude FX] + #_Entity_ ![Entity_:x, #_Entity__:Size]"] + doc["cubes"][0]["rules"]
    return doc


def test_names_differing_by_the_trailing_underscore():
    model = Model.from_dict(underscore_doc())
    assert model.cube("#_Entity_").kind == "attribute" and model.cube("#_Entity_").of == "Entity_"
    assert [d.name for d in model.cube("#_Entity").dims] == ["Entity", "#_Entity_"]
    assert [d.name for d in model.cube("#_Entity_").dims] == ["Entity_", "#_Entity__"]


def test_cubes_cannot_declare_other_kinds():
    doc = model_doc()
    doc["cubes"][1]["kind"] = "attribute"
    with pytest.raises(ModelError, match="Cube 'FX' declares kind 'attribute', but only model cubes can be declared"):
        Model.from_dict(doc)
    doc["cubes"][1]["kind"] = "model"
    Model.from_dict(doc)


# ----- step 2: aliases as names -------------------------------------------------------------------
def fin(entity, account="Sales", dept="Sales Dept", month="Jan", ccy="AUD", measure="Local Amt"):
    return {"Entity": entity, "Account": account, "Department": dept, "Time": month, "Scenario": "Actual", "Currency": ccy, "Measure": measure}


def test_aliases_resolve_wherever_a_name_does():
    api = api_for()
    by_name = api.read_cells("Finance", [fin("AU01")])["cells"][0]
    by_alias = api.read_cells("Finance", [fin("E01")])["cells"][0]
    assert by_alias == by_name and by_alias["cell"]["Entity"] == "AU01"
    assert api.read_cells("Finance", [fin("e01")])["cells"][0]["cell"]["Entity"] == "AU01"  # normalised like names
    s = api.read_slice("Finance", rows={"dimension": "Entity", "parent": "GRP"}, filter={"Account": "Sales", "Measure": "Local Amt"})
    assert [r["row"] for r in s["rows"]] == ["AU01", "NZ01"]
    out = api.write_cells(None, "Finance", [{"cell": fin("E02", ccy="NZD"), "value": "5.00"}])
    assert out["cells"][0]["cell"]["Entity"] == "NZ01"


def test_rules_can_name_elements_by_alias():
    doc = attr_doc()
    doc["cubes"][0]["rules"] = doc["cubes"][0]["rules"] + ["rule e01 at leaf_only: [Reporting Amt, Entity:E01, Account:Salaries] = [Local Amt] * 2"]
    model = Model.from_dict(doc)
    rule = next(r for r in model.cube("Finance").rules if r.name == "e01")
    entity = model.dimensions["Entity"]
    assert rule.target_sets[0] == frozenset([entity.resolve("AU01").id])
    # A bare alias, as a bare element name would be written.
    doc["cubes"][0]["rules"] = doc["cubes"][0]["rules"][:-1] + ["rule e02 at leaf_only: [Reporting Amt, E02, Account:Salaries] = [Local Amt] * 2"]
    rule = next(r for r in Model.from_dict(doc).cube("Finance").rules if r.name == "e02")
    assert rule.target_sets[0] == frozenset([entity.resolve("NZ01").id])


def test_search_finds_alias_attributes():
    m = api_for().search_elements("E02")["matches"]
    assert m[0]["element"] == "NZ01" and m[0]["match"] == "exact" and m[0]["alias_attributes"] == {"Code": "E02"}


def test_sandbox_aliases_take_effect_at_commit():
    api = api_for()
    code = {"Entity": "AU01", "#_Entity_": "Code"}
    sb = api.create_sandbox()["sandbox"]
    out = api.write_cells(sb, "#_Entity", [{"cell": code, "value": "AUS"}])
    assert out["aliases_note"] == "Alias changes take effect as names when the sandbox commits."
    with pytest.raises(ModelError):
        api.read_cells("Finance", [fin("AUS")])
    assert api.read_cells("Finance", [fin("E01")])["cells"][0]["cell"]["Entity"] == "AU01"  # the committed alias still works
    api.commit_sandbox(sb)
    assert api.read_cells("Finance", [fin("AUS")])["cells"][0]["cell"]["Entity"] == "AU01"
    with pytest.raises(ModelError):
        api.read_cells("Finance", [fin("E01")])  # replaced
    direct = api.write_cells(None, "#_Entity", [{"cell": code, "value": "E01"}])
    assert "aliases_note" not in direct and api.read_cells("Finance", [fin("E01")])["cells"][0]["cell"]["Entity"] == "AU01"


def test_alias_clashes_are_refused_on_write():
    api = api_for()
    code = lambda e: {"Entity": e, "#_Entity_": "Code"}  # noqa: E731
    with pytest.raises(DataError, match="Alias 'NZ01' of 'AU01' \\(attribute 'Code' of 'Entity'\\) is the name of element 'NZ01'"):
        api.write_cells(None, "#_Entity", [{"cell": code("AU01"), "value": "NZ01"}])
    with pytest.raises(DataError, match="Alias 'E02' \\(attribute 'Code' of 'Entity'\\) is given to both 'AU01' and 'NZ01'"):
        api.write_cells(None, "#_Entity", [{"cell": code("AU01"), "value": "E02"}])
    # Swapping two aliases in one write is fine: only the final state counts.
    api.write_cells(None, "#_Entity", [{"cell": code("AU01"), "value": "E02"}, {"cell": code("NZ01"), "value": "E01"}])
    assert api.read_cells("Finance", [fin("E02")])["cells"][0]["cell"]["Entity"] == "AU01"


def test_alias_clash_between_sandboxes_is_caught_at_commit():
    api = api_for()
    a, b = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    api.write_cells(a, "#_Entity", [{"cell": {"Entity": "AU01", "#_Entity_": "Code"}, "value": "X1"}])
    api.write_cells(b, "#_Entity", [{"cell": {"Entity": "NZ01", "#_Entity_": "Code"}, "value": "X1"}])
    api.commit_sandbox(a)
    api.refresh_sandbox(b)
    check = api.validate_sandbox(b)
    assert not check["valid"] and "is given to both 'AU01' and 'NZ01'" in check["violations"][0]["problem"]
    with pytest.raises(ApiError, match="fails validation"):
        api.commit_sandbox(b)


# ----- the attribute data file ---------------------------------------------------------------------
def write_dir(tmp_path, doc, rows):
    import json
    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(doc))
    (tmp_path / "data" / "Entity.attributes.csv").write_text("element,attribute,value\n" + "\n".join(rows) + "\n")
    return tmp_path


def test_attribute_file_overrides_and_clears(tmp_path):
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(write_dir(tmp_path, attr_doc(), ["AU01,Region,Oceania", "NZ01,Region,", "nz01,Code,NZL", "Group,Exclude FX,9"]))
    api = Api(model, data)
    assert attr(api, "AU01", "Region") == "Oceania" and attr(api, "NZ01", "Region") is None
    assert attr(api, "Group", "Exclude FX") == "9" and attr(api, "AU01", "Code") == "E01"
    assert api.read_cells("Finance", [fin("NZL", ccy="NZD")])["cells"][0]["cell"]["Entity"] == "NZ01"


@pytest.mark.parametrize("rows,message", [
    (["AU01,Code,E02"], "Entity.attributes.csv: Alias 'E02' \\(attribute 'Code' of 'Entity'\\) is given to both 'AU01' and 'NZ01'"),
    (["XX99,Region,APAC"], "Row 1 of Entity.attributes.csv: 'XX99' is not an element of dimension 'Entity'"),
    (["AU01,Colour,red"], "Row 1 of Entity.attributes.csv: 'Colour' is not an element of dimension '#_Entity_'"),
    (["AU01,Exclude FX,1.5"], "has value 1.5, which has more decimals than its type fixed\\(0\\) allows"),
])
def test_attribute_file_errors(tmp_path, rows, message):
    from niisa_ref.data import load_model_dir
    with pytest.raises(DataError, match=message):
        load_model_dir(write_dir(tmp_path, attr_doc(), rows))


# ----- step 3: selecting by attribute -------------------------------------------------------------
def where_doc():
    """More entities, so selections have something to choose from."""
    doc = attr_doc()
    entity = doc["dimensions"][0]
    entity["hierarchies"]["Legal"] = ["Group", "  AU01", "  NZ01", "  SG01", "  UK01"]
    entity["elements"].update({"SG01": {"attributes": {"Code": "E03", "Region": "apac ", "Exclude FX": 3}},
                               "UK01": {"attributes": {"Code": "E04", "Region": "EMEA", "Exclude FX": 0}}})
    return doc


def rows_where(api, where, sandbox=None, parent="Group", leaves=False):
    rows = {"dimension": "Entity", "parent": parent, "where": where, **({"leaves": True} if leaves else {})}
    s = api.read_slice("Finance", rows=rows, filter={"Account": "Sales", "Measure": "Local Amt"}, include_empty=True, sandbox=sandbox)
    return [r["row"] for r in s["rows"]]


@pytest.mark.parametrize("where,expect", [
    ({"Region": "APAC"}, ["AU01", "NZ01", "SG01"]),  # case and spacing ignored, as for names
    ({"Region": {"!=": "APAC"}}, ["UK01"]),
    ({"Region": {"in": ["EMEA", "Nowhere"]}}, ["UK01"]),
    ({"Exclude FX": {">": 0}}, ["AU01", "SG01"]),  # NZ01 has no value: no comparison matches it
    ({"Exclude FX": {"<=": "1"}}, ["AU01"]),  # UK01's 0 is stored as empty, and an empty value takes part in no ordering
    ({"Exclude FX": ""}, ["NZ01", "UK01"]),  # empty (0 is empty)
    ({"Region": "APAC", "Exclude FX": {">=": 3}}, ["SG01"]),  # every condition must hold
    ({"code": "E04"}, ["UK01"]),  # attribute names are matched like element names
])
def test_where_selects_rows(where, expect):
    assert rows_where(api_for(where_doc()), where) == expect


def test_where_on_columns_and_in_a_sandbox():
    api = api_for(where_doc())
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "#_Entity", [{"cell": {"Entity": "UK01", "#_Entity_": "Region"}, "value": "APAC"}])
    assert rows_where(api, {"Region": "APAC"}, sb) == ["AU01", "NZ01", "SG01", "UK01"]  # the sandbox's values
    assert rows_where(api, {"Region": "APAC"}) == ["AU01", "NZ01", "SG01"]  # the base's
    s = api.read_slice("Finance", rows={"dimension": "Account", "parent": "Revenue"},
                       columns={"dimension": "Entity", "parent": "Group", "where": {"Region": "EMEA"}}, filter={"Measure": "Local Amt"})
    assert s["columns"] == ["UK01"]


@pytest.mark.parametrize("where,message", [
    ("APAC", "'where' must be an object of attribute to condition"),
    ({"Colour": "red"}, "Dimension 'Entity' has no attribute 'Colour'"),
    ({"Region": {"~": "A"}}, "Condition {'~': 'A'} on 'Region' is not understood"),
    ({"Region": {">": "A"}}, "Attribute 'Region' is text, so it cannot be compared with '>'"),
    ({"Region": {"in": "APAC"}}, "Condition 'in' on 'Region' needs a list"),
    ({"Exclude FX": {">": "lots"}}, "Condition value 'lots' for 'Exclude FX' is not a number"),
])
def test_where_errors(where, message):
    with pytest.raises(ApiError, match=message.replace("{", "\\{").replace("}", "\\}").replace("(", "\\(")):
        rows_where(api_for(where_doc()), where)


def test_where_needs_attributes():
    with pytest.raises(ApiError, match="Dimension 'Department' has no attributes, so 'where' cannot select on it"):
        api_for(where_doc()).read_slice("Finance", rows={"dimension": "Department", "where": {"Region": "APAC"}})


# ----- step 4: rules read numeric attributes ------------------------------------------------------
FLAG_RULE = "rule flagged at leaf_only: [Reporting Amt, Account:Salaries] = [Local Amt] * #_Entity![#_Entity_:Exclude FX]"
TOTAL_RULE = "rule group_flag at totals_only: [Reporting Amt, Account:Headcount] = #_Entity![#_Entity_:Exclude FX]"


def rule_doc():
    doc = attr_doc()
    doc["cubes"][0]["rules"] = [FLAG_RULE, TOTAL_RULE] + doc["cubes"][0]["rules"]  # first match wins: ahead of fx_reporting
    return doc


def sal(entity, dept="Sales Dept", measure="Reporting Amt", account="Salaries"):
    return fin(entity, account=account, dept=dept, measure=measure)


def oracle(api):
    """A from-scratch evaluation of the API's base inputs."""
    return Evaluator(api.model, {n: {k: api.base.leaf[n][k] for k in api.base.inputs[n]} for n in api.model.cubes})


def test_rule_multiplies_by_an_attribute_and_follows_changes():
    api = api_for(rule_doc())
    read = lambda cell: api.read_cells("Finance", [cell])["cells"][0]["value"]  # noqa: E731
    assert read(sal("AU01")) == "200.00"  # Local Amt 200.00 x Exclude FX 1
    assert read(sal("NZ01", "Ops")) is None  # NZ01 has no Exclude FX value
    explained = api.explain_cell("Finance", sal("AU01"))
    assert explained["rule"] == "flagged" and {"cube": "#_Entity", "cell": {"Entity": "AU01", "#_Entity_": "Exclude FX"},
                                               "value": "1"} in explained["inputs"]
    # Changing the attribute re-computes the rule cell and the totals above it.
    api.write_cells(None, "#_Entity", [{"cell": {"Entity": "AU01", "#_Entity_": "Exclude FX"}, "value": "3"}])
    assert read(sal("AU01")) == "600.00"
    total = sal("AU01", dept="All Departments")
    assert read(total) == str(oracle(api).read("Finance", total))
    assert oracle(api).read("Finance", sal("AU01")) == Decimal("600.00")


def test_a_total_reads_its_own_attribute():
    api = api_for(rule_doc())
    group = sal("Group", dept="All Departments", account="Headcount")
    assert api.read_cells("Finance", [group])["cells"][0]["value"] == "7.0"  # Group's own Exclude FX (7), at Headcount's fixed(1)
    api.write_cells(None, "#_Entity", [{"cell": {"Entity": "Group", "#_Entity_": "Exclude FX"}, "value": "8"}])
    assert api.read_cells("Finance", [group])["cells"][0]["value"] == "8.0"


def test_rules_cannot_read_text_attributes():
    doc = attr_doc()
    doc["cubes"][0]["rules"] = ["rule r at all_levels: [Margin %, Currency:AUD] = #_Entity![#_Entity_:Region]"] + doc["cubes"][0]["rules"]
    with pytest.raises(RuleError, match=r"reads text cells \(#_Entity_:Region\) in cube '#_Entity'"):
        Model.from_dict(doc)


def test_multi_word_cube_names_in_rules():
    doc = model_doc()
    doc["cubes"][1]["name"] = "FX Rates"
    doc["cubes"][0]["rules"] = [r.replace("FX![", "FX  Rates ![") for r in doc["cubes"][0]["rules"]]
    model = Model.from_dict(doc)
    rule = next(r for r in model.cube("Finance").rules if r.name == "fx_reporting")
    assert rule.refs[1].cube is model.cube("FX Rates")
    with pytest.raises(RuleError, match="'FX Rates!' must be followed by a reference in brackets"):
        Model.from_dict({**doc, "cubes": [{**doc["cubes"][0], "rules": ["rule x at leaf_only: [Reporting Amt] = FX   Rates! Rate"]}, doc["cubes"][1]]})


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_attribute_changes_match_a_fresh_evaluation(seed):
    """Random attribute writes (leaves and totals, set and clear, in sandboxes and direct): after
    each commit, rule cells and totals equal a from-scratch evaluation."""
    import itertools
    import random
    rng = random.Random(seed)
    api = api_for(rule_doc())
    entities, depts = ["Group", "AU01", "NZ01"], ["All Departments", "Sales Dept", "Ops", "Corporate"]
    cells = [sal(e, d, account=a) for e, d, a in itertools.product(entities, depts, ["Salaries", "Headcount", "Opex", "EBITDA"])]
    for _ in range(12):
        items = [{"cell": {"Entity": rng.choice(entities), "#_Entity_": "Exclude FX"}, "value": str(rng.choice([0, 1, 2, 5, 9]))}
                 for _ in range(rng.randint(1, 3))]
        if rng.random() < 0.5:
            api.write_cells(None, "#_Entity", items)
        else:
            sb = api.create_sandbox()["sandbox"]
            api.write_cells(sb, "#_Entity", items)
            api.commit_sandbox(sb)
        fresh = oracle(api)
        for cell in cells:
            got = api.read_cells("Finance", [cell])["cells"][0]["value"]
            want = fresh.read("Finance", cell)
            assert (None if got is None else Decimal(got)) == (None if want is None else Decimal(str(want))), cell
