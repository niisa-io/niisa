# SPDX-License-Identifier: AGPL-3.0-only
"""Subsets (milestone 7c), step 1 in the reference: definitions and their checks, standard
subsets, evaluation of every stage (in the base and in sandboxes), and the shared regular
expression syntax."""

from __future__ import annotations

import re

import pytest

from conftest import build, model_doc

from niisa_ref import ModelError
from niisa_ref.api import Api
from niisa_ref.subsets import find_subset, members, regex_to_python

ENTITY = {
    "name": "Entity",
    "hierarchies": {
        "Legal": ["Group", "  APAC", "    AU01", "    NZ01", "  EMEA", "    UK01", "    DE01", "    au99"],
        "Management": ["Mgmt", "  Big", "    UK01", "    AU01", "  Small", "    NZ01"],
    },
    "attributes": {"Code": {"kind": "alias"}, "Region": {"kind": "text"}, "Size": {"kind": "numeric", "type": "fixed(0)"}},
    "elements": {
        "AU01": {"attributes": {"Code": "E01", "Region": "APAC", "Size": 30}},
        "NZ01": {"attributes": {"Code": "E02", "Region": "APAC", "Size": 5}},
        "UK01": {"attributes": {"Code": "E11", "Region": "EMEA", "Size": 20}},
        "DE01": {"attributes": {"Code": "X12", "Region": "EMEA"}},
    },
}


def doc(subsets=None, **entity_changes):
    d = model_doc()
    entity = {**ENTITY, **entity_changes}
    if subsets is not None:
        entity["subsets"] = subsets
    d["dimensions"][0] = entity
    return d


def api_for(subsets=None, **entity_changes):
    model, ev = build(doc(subsets, **entity_changes))
    return Api(model, {c: dict(ev.states[c].inputs) for c in model.cubes})


def names(api, subset, sandbox=None, dimension="Entity"):
    dim = api.model.dimensions[dimension]
    return [dim.elements[e].name for e in members(dim, find_subset(dim, subset, ModelError), api._engine(sandbox).value)]


def one(spec, sandbox_writes=None):
    """The members of a single subset 'S' defined by spec."""
    api = api_for({"S": spec})
    sb = None
    if sandbox_writes:
        sb = api.create_sandbox()["sandbox"]
        for cube, cells in sandbox_writes:
            api.write_cells(sandbox=sb, cube=cube, cells=[{"cell": {k: v for k, v in c.items() if k != "value"}, "value": c["value"]} for c in cells])
    return names(api, "S", sb)


def problem(spec):
    with pytest.raises(ModelError) as exc:
        api_for({"S": spec})
    return exc.value.problem


# ----- standard subsets ---------------------------------------------------------------------
def test_standard_subsets():
    api = api_for()
    entity = api.model.dimensions["Entity"]
    assert list(entity.subsets) == ["#_All", "#_Leaves", "#_Totals", "#_Group tree", "#_Mgmt tree", "#_Level 0", "#_Level 1", "#_Level 2", "#_Default"]
    assert all(s.standard for s in entity.subsets.values())
    assert names(api, "#_All") == ["Group", "APAC", "AU01", "NZ01", "EMEA", "UK01", "DE01", "au99", "Mgmt", "Big", "Small"]
    assert names(api, "#_Leaves") == ["AU01", "NZ01", "UK01", "DE01", "au99"]
    assert names(api, "#_Totals") == ["Group", "APAC", "EMEA", "Mgmt", "Big", "Small"]
    assert names(api, "#_mgmt TREE") == ["Mgmt", "Big", "UK01", "AU01", "Small", "NZ01"]  # names are case-insensitive
    assert names(api, "#_Level 1") == ["APAC", "EMEA", "Big", "Small"]
    assert names(api, "#_Level 2") == ["Group", "Mgmt"]
    assert names(api, "#_Default") == ["Group"]
    # Generated dimensions have them too; a flat one has no tree and one level.
    assert list(api.model.dimensions["Scenario"].subsets) == ["#_All", "#_Leaves", "#_Totals", "#_Level 0", "#_Default"]
    assert names(api, "#_All", dimension="#_Entity_") == ["Code", "Region", "Size"]
    # A dimension with several roots and no default has no Default subset.
    assert "#_Default" not in api.model.dimensions["Measure"].subsets


def test_reserved_names():
    # Only the system prefix is reserved, so a model may call its own subsets All or Leaves.
    for name in ("#_All", "#_leaves", "#_Group tree", "#_Level 7", "#_Mine", " #_Spaced"):
        with pytest.raises(ModelError, match="starts with '#_', which is reserved for the standard subsets"):
            api_for({name: {}})
    subsets = api_for({"All": {"hierarchy": {"leaves": True}}, "Level 0": {}, "#Mine": {}}).model.dimensions["Entity"].subsets
    assert {"All", "Level 0", "#Mine", "#_All", "#_Level 0"} <= set(subsets)
    assert not subsets["All"].standard and subsets["#_All"].standard


# ----- hierarchy stage ------------------------------------------------------------------------
def test_hierarchy_below_above_depth():
    assert one({"hierarchy": {"below": "APAC"}}) == ["APAC", "AU01", "NZ01"]
    assert one({"hierarchy": {"below": "Group", "depth": 1}}) == ["Group", "APAC", "EMEA"]
    assert one({"hierarchy": {"below": "Group", "depth": 0}}) == ["Group"]
    assert one({"hierarchy": {"below": "Group", "leaves": True}}) == ["AU01", "NZ01", "UK01", "DE01", "au99"]
    assert one({"hierarchy": {"below": "Group", "totals": True}}) == ["Group", "APAC", "EMEA"]
    assert one({"hierarchy": {"hierarchy": "Management"}}) == ["Mgmt", "Big", "UK01", "AU01", "Small", "NZ01"]
    assert one({"hierarchy": {"hierarchy": "Management", "depth": 1}}) == ["Mgmt", "Big", "Small"]
    # Above: the element, then its parents nearest first, through every hierarchy unless one is named.
    assert one({"hierarchy": {"above": "AU01"}}) == ["AU01", "APAC", "Big", "Group", "Mgmt"]
    assert one({"hierarchy": {"above": "AU01", "depth": 1}}) == ["AU01", "APAC", "Big"]
    assert one({"hierarchy": {"above": "AU01", "hierarchy": "Legal"}}) == ["AU01", "APAC", "Group"]
    assert one({"hierarchy": {"level": 1}}) == ["APAC", "EMEA", "Big", "Small"]
    assert one({"hierarchy": {"below": "Mgmt", "level": 0}}) == ["UK01", "AU01", "NZ01"]
    # An alias names an element anywhere a definition does.
    assert one({"hierarchy": {"above": "E02", "hierarchy": "Management"}}) == ["NZ01", "Small", "Mgmt"]


def test_depth_counts_the_shortest_path():
    # X sits under A (two steps from Top) and directly under Top (one step): Y, under X, is two steps away.
    from niisa_ref import Model
    model = Model.from_dict({"dimensions": [{"name": "D", "hierarchies": {"H": ["Top", "  A", "    X", "      Y", "  X"]},
                                            "subsets": {"S": {"hierarchy": {"below": "Top", "depth": 2}}}}], "cubes": []})
    dim = model.dimensions["D"]
    assert [dim.elements[e].name for e in members(dim, dim.subsets["S"], lambda c, k: None)] == ["Top", "A", "X", "Y"]
    # Levels count up from the leaves along the longest path: Top is level 3 (through A), not 2 (through X).
    level = {n: [dim.elements[e].name for e in members(dim, dim.subsets[n], lambda c, k: None)] for n in dim.subsets if n.startswith("#_Level")}
    assert level == {"#_Level 0": ["Y"], "#_Level 1": ["X"], "#_Level 2": ["A"], "#_Level 3": ["Top"]}


def test_hierarchy_errors():
    assert "both 'below' and 'above'" in problem({"hierarchy": {"below": "Group", "above": "AU01"}})
    assert "'Nowhere', which is not an element of 'Entity'" in problem({"hierarchy": {"below": "Nowhere"}})
    assert "hierarchy 'Legl'" in problem({"hierarchy": {"hierarchy": "Legl"}})
    assert "not in hierarchy 'Management'" in problem({"hierarchy": {"below": "EMEA", "hierarchy": "Management"}})
    assert "depth but no element" in problem({"hierarchy": {"depth": 1}})
    assert "not a whole number of at least 0" in problem({"hierarchy": {"below": "Group", "depth": -1}})
    assert "leaves only and totals only" in problem({"hierarchy": {"leaves": True, "totals": True}})
    assert "not true or false" in problem({"hierarchy": {"leaves": "yes"}})
    assert "unknown key 'bellow'" in problem({"hierarchy": {"bellow": "Group"}})
    assert "unknown key 'filter'" in problem({"filter": {}})


# ----- text stage ---------------------------------------------------------------------------
def test_text_on_names_and_attributes():
    assert one({"text": {"regex": "^au"}}) == ["AU01", "au99"]  # case-insensitive
    assert one({"text": {"regex": "(?-i)^au"}}) == ["au99"]
    assert one({"text": {"regex": "01"}}) == ["AU01", "NZ01", "UK01", "DE01"]  # a match anywhere
    assert one({"text": {"regex": ["^NZ", "^DE"]}}) == ["NZ01", "DE01"]  # several patterns: alternatives
    assert one({"text": {"regex": "^E0[1-3]$", "on": "Code"}}) == ["AU01", "NZ01"]
    assert one({"text": {"regex": "^emea$", "on": "region"}}) == ["UK01", "DE01"]
    assert one({"hierarchy": {"leaves": True}, "text": {"regex": "^A", "on": "Region"}}) == ["AU01", "NZ01"]
    # Attribute text is read where the subset is read: a sandbox sees its own values.
    write = [("#_Entity", [{"Entity": "DE01", "#_Entity_": "Code", "value": "E03"}])]
    assert one({"text": {"regex": "^E0", "on": "Code"}}, write) == ["AU01", "NZ01", "DE01"]


def test_text_errors():
    assert "lookahead" in problem({"text": {"regex": "^A(?=U)"}})
    assert "neither 'name' nor an attribute" in problem({"text": {"regex": "x", "on": "Colour"}})
    assert "'Size', which is a numeric attribute" in problem({"text": {"regex": "x", "on": "Size"}})
    assert "gives no regex" in problem({"text": {"on": "Code"}})
    assert "gives 0 patterns" in problem({"text": {"regex": []}})
    assert "not text" in problem({"text": {"regex": 5}})


# ----- the shared regular expression syntax ---------------------------------------------------
def py(pattern):
    return regex_to_python(pattern, "a test")


def matches(pattern, text):
    return re.search(py(pattern), text, re.IGNORECASE) is not None


@pytest.mark.parametrize("pattern,text,expected", [
    ("^E0[1-3]$", "E02", True),
    ("^E0[1-3]$", "E04", False),
    ("ab$", "ab\n", False),  # Rust's $ is the end of the text; Python's would match before a final new line
    ("(?m)ab$", "ab\ncd", True),
    ("(?m)^cd", "ab\ncd", True),
    ("^cd", "ab\ncd", False),
    ("a.b", "a\nb", False),
    ("(?s)a.b", "a\nb", True),
    ("abc", "ABC", True),
    ("(?-i)abc", "ABC", False),
    ("a(?-i)b|c", "C", False),  # a bare flag lasts to the end of its group, alternatives included
    ("a(?-i)b|c", "Ab", True),
    ("(a(?-i)b)|c", "C", True),  # ...but not past the group
    ("x(?-i:B)y", "XBY", True),
    ("x(?-i:B)y", "Xby", False),
    ("a??b", "ab", True),
    ("a{2,3}?", "aa", True),
    (r"\d+\.\d{2}\z", "12.50", True),
    (r"\x41B", "ab", True),
    (r"[\]\-a]", "-", True),
    ("[]a]", "]", True),
    ("[^a-c]", "b", False),
    (r"\bAU\b", "x AU y", True),
    (r"\B", "", True),  # Rust: empty text has no word boundary, so \B matches; Python's \B alone would not
    (r"a\B", "ab", True),
    (r"a\B", "a b", False),
    (r"(?P<code>E\d)", "E5", True),
    ("", "anything", True),
    (r"\#\&\~", "#&~", True),
])
def test_shared_syntax_matches(pattern, text, expected):
    assert matches(pattern, text) is expected


@pytest.mark.parametrize("pattern,feature", [
    ("A(?=U)", "lookahead"), ("A(?!U)", "lookahead"), ("(?<=A)U", "lookbehind"), ("(?<!A)U", "lookbehind"),
    (r"(a)\1", "a backreference"), (r"\0", "a backreference"), ("(?P<x>a)(?P=x)", "a named backreference"),
    (r"\k<x>", "a named backreference"), (r"\p{L}", "a Unicode class"), (r"\Z", "\\Z"), (r"\x{41}", "the escape \\x{...}"),
    (r"\x4", "an incomplete escape \\x"), (r"\N{DASH}", "the escape \\N"), (r"\<", "the escape \\<"), (r"\/", "the escape \\/"),
    ("(?#note)", "a comment group"), ("(?(1)a|b)", "a conditional group"), ("(?>a)", "an atomic group"),
    ("(?<x>a)", "a named group (?<name>...)"), ("(?x)a b", "the flag 'x'"), ("(?U)a*", "the flag 'U'"), ("(?)", "the flag group"),
    ("(?i-)", "the flag group"), ("(?ii)", "the flag group"), ("(?P<1>a)", "a group name"), ("(?P<x>a)(?P<x>b)", "the group name 'x' twice"),
    ("a*+", "a possessive repetition"), ("a**", "a repetition of a repetition"), ("a*??", "a repetition of a repetition"),
    ("a{2}{3}", "a repetition of a repetition"), ("*a", "a * with nothing to repeat"), ("(*)", "a * with nothing to repeat"),
    ("a|+", "a + with nothing to repeat"), ("^*", "a * with nothing to repeat"), (r"\b+", "a + with nothing to repeat"),
    ("(?i)*", "a * with nothing to repeat"), ("a{", "a { that is not a repetition"), ("a{,3}", "a { that is not a repetition"),
    ("a{1, 2}", "a { that is not a repetition"), ("{2}", "a { with nothing to repeat"), ("a{1001}", "a repetition count above 1000"),
    ("a{3,2}", "the repetition {3,2}"), ("a]", "an unescaped ]"), ("a}", "an unescaped }"), ("(a", "a group that is not closed"),
    ("a)", "a ) that closes no group"), ("[a", "a character class that is not closed"), ("[", "a character class that is not closed"),
    ("[[:alpha:]]", "a [ inside a character class"), ("[a[b]]", "a [ inside a character class"), ("[a&&b]", "'&&' inside"),
    ("[a--b]", "'--' inside"), ("[a~~b]", "'~~' inside"), ("[z-a]", "a range from 'z' down to 'a'"), (r"[\d-z]", "a range that starts at \\d"),
    (r"[a-\d]", "a range that ends in \\d"), ("[a-c-e]", "a - right after a range"), ("a\\", "a backslash at the end"),
    (r"\q", "the escape \\q"), (r"[\b]", "the escape \\b"), ("x" * 1001, "1001 characters long"),
])
def test_shared_syntax_refuses(pattern, feature):
    with pytest.raises(ModelError) as exc:
        py(pattern)
    assert feature in exc.value.problem, exc.value.problem


def test_refusal_names_the_pattern_and_subset():
    assert problem({"text": {"regex": "a(?=b)"}}) == (
        "The pattern 'a(?=b)' in the text stage of subset 'S' of 'Entity' uses lookahead, which subsets do not support.")


# ----- where stage --------------------------------------------------------------------------
def test_where():
    assert one({"where": {"Region": "apac"}}) == ["AU01", "NZ01"]
    assert one({"where": {"Size": {">=": 20}}}) == ["AU01", "UK01"]
    assert one({"hierarchy": {"below": "EMEA"}, "where": {"Region": {"!=": "EMEA"}}}) == ["EMEA", "au99"]
    write = [("#_Entity", [{"Entity": "DE01", "#_Entity_": "Size", "value": "50"}])]
    assert one({"where": {"Size": {">": 25}}}, write) == ["AU01", "DE01"]
    assert "no attribute 'Colour'" in problem({"where": {"Colour": "red"}})
    assert "cannot be compared with '>'" in problem({"where": {"Region": {">": "A"}}})


# ----- data stage ---------------------------------------------------------------------------
REVENUE = {"Account": "Revenue", "Time": "Jan", "Measure": "Local Amt"}  # AU01 1500, NZ01 1000.33


def test_data_stage():
    leaves = {"hierarchy": {"leaves": True}}
    assert one({**leaves, "data": {"cube": "Finance", "cell": REVENUE, "top": 1}}) == ["AU01"]
    assert one({**leaves, "data": {"cube": "Finance", "cell": REVENUE, "top": 5}}) == ["AU01", "NZ01"]  # empty cells never count
    assert one({**leaves, "data": {"cube": "Finance", "cell": REVENUE, "above": 1000}}) == ["AU01", "NZ01"]
    assert one({**leaves, "data": {"cube": "Finance", "cell": REVENUE, "above": "1000.33"}}) == ["AU01"]
    assert one({**leaves, "data": {"cube": "Finance", "cell": REVENUE, "below": 1200}}) == ["NZ01"]
    # Totals have values too, and the order is largest first for top.
    assert one({"data": {"cube": "Finance", "cell": REVENUE, "top": 3}}) == ["Group", "APAC", "Mgmt"]
    # A sandbox reads its own values.
    write = [("Finance", [{"Entity": "UK01", "Account": "Sales", "Department": "Sales Dept", "Time": "Jan", "Scenario": "Actual",
                           "Currency": "AUD", "Measure": "Local Amt", "value": "5000.00"}])]
    assert one({**leaves, "data": {"cube": "Finance", "cell": REVENUE, "top": 2}}, write) == ["UK01", "AU01"]


def test_data_errors():
    assert "'FX', which does not have dimension 'Entity'" in problem({"data": {"cube": "FX", "top": 1}})
    assert "cube 'Finanse', which does not exist" in problem({"data": {"cube": "Finanse", "top": 1}})
    assert "fixes 'Entity', the subset's own dimension" in problem({"data": {"cube": "Finance", "cell": {"Entity": "AU01"}, "top": 1}})
    assert "dimension 'Colour', which cube 'Finance' does not have" in problem({"data": {"cube": "Finance", "cell": {"Colour": "x"}, "top": 1}})
    assert "'Revenu', which is not an element of 'Account'" in problem({"data": {"cube": "Finance", "cell": {"Account": "Revenu"}, "top": 1}})
    assert "gives none of top, above and below" in problem({"data": {"cube": "Finance"}})
    assert "gives top and above" in problem({"data": {"cube": "Finance", "top": 1, "above": 2}})
    assert "not a whole number of at least 1" in problem({"data": {"cube": "Finance", "cell": REVENUE, "top": 0}})
    assert "not a number" in problem({"data": {"cube": "Finance", "cell": REVENUE, "above": "lots"}})
    # Measure has two roots and no default, so a cell must name it.
    assert "no element for 'Measure'" in problem({"data": {"cube": "Finance", "cell": {"Account": "Revenue"}, "top": 1}})


# ----- picklist -----------------------------------------------------------------------------
def test_picklist():
    assert one({"picklist": {"elements": ["NZ01", "Group", "AU01"]}}) == ["NZ01", "Group", "AU01"]  # a static list, in its order
    leaves = {"hierarchy": {"below": "APAC", "leaves": True}}
    assert one({**leaves, "picklist": {"elements": ["UK01", "NZ01"], "mode": "only"}}) == ["NZ01"]
    assert one({**leaves, "picklist": {"elements": ["UK01", "NZ01"], "mode": "add_front"}}) == ["UK01", "NZ01", "AU01"]
    assert one({**leaves, "picklist": {"elements": ["UK01", "AU01"], "mode": "add_end"}}) == ["NZ01", "UK01", "AU01"]
    assert one({"picklist": {"elements": ["E11"]}}) == ["UK01"]  # aliases name elements
    assert "'XX01', which is not an element of 'Entity'" in problem({"picklist": {"elements": ["XX01"]}})
    assert "lists 'AU01' twice" in problem({"picklist": {"elements": ["AU01", "E01"]}})
    assert "mode 'first'" in problem({"picklist": {"elements": ["AU01"], "mode": "first"}})
    assert "no list of elements" in problem({"picklist": {"elements": []}})


# ----- sort ---------------------------------------------------------------------------------
def test_sort():
    leaves = {"hierarchy": {"leaves": True}}
    assert one({**leaves, "sort": {"by": "name"}}) == ["AU01", "au99", "DE01", "NZ01", "UK01"]
    assert one({**leaves, "sort": {"by": "name", "descending": True}}) == ["UK01", "NZ01", "DE01", "au99", "AU01"]
    assert one({**leaves, "picklist": {"elements": ["UK01"], "mode": "add_front"}, "sort": {}}) == ["AU01", "NZ01", "UK01", "DE01", "au99"]
    assert one({**leaves, "sort": {"descending": True}}) == ["au99", "DE01", "UK01", "NZ01", "AU01"]
    # Empty values go last either way; ties keep their order.
    assert one({**leaves, "sort": {"by": "attribute", "attribute": "Size"}}) == ["NZ01", "UK01", "AU01", "DE01", "au99"]
    assert one({**leaves, "sort": {"by": "attribute", "attribute": "Size", "descending": True}}) == ["AU01", "UK01", "NZ01", "DE01", "au99"]
    assert one({**leaves, "sort": {"by": "attribute", "attribute": "Region"}}) == ["AU01", "NZ01", "UK01", "DE01", "au99"]
    assert one({**leaves, "sort": {"by": "value", "cube": "Finance", "cell": REVENUE}}) == ["NZ01", "AU01", "UK01", "DE01", "au99"]
    assert one({**leaves, "sort": {"by": "value", "cube": "Finance", "cell": REVENUE, "descending": True}}) == \
        ["AU01", "NZ01", "UK01", "DE01", "au99"]
    assert "sorts by 'size'" in problem({"sort": {"by": "size"}})
    assert "sorts by name, which takes no 'attribute'" in problem({"sort": {"by": "name", "attribute": "Size"}})
    assert "attribute 'Colour'" in problem({"sort": {"by": "attribute", "attribute": "Colour"}})


# ----- the whole subset ---------------------------------------------------------------------
def test_stages_apply_in_order_and_subsets_are_found_by_name():
    api = api_for({
        "Big APAC": {"description": "APAC entities over 15 staff, largest first",
                     "hierarchy": {"below": "Group", "leaves": True}, "where": {"Region": "APAC", "Size": {">": 15}},
                     "sort": {"by": "attribute", "attribute": "Size", "descending": True}},
        "Reporting Entities": {"text": {"regex": "^E", "on": "Code"}, "picklist": {"elements": ["Group"], "mode": "add_front"}},
    })
    entity = api.model.dimensions["Entity"]
    assert list(entity.subsets)[-2:] == ["Big APAC", "Reporting Entities"]
    s = find_subset(entity, "big  apac", ModelError)
    assert s.name == "Big APAC" and not s.standard and s.description == "APAC entities over 15 staff, largest first"
    assert names(api, "Big APAC") == ["AU01"]
    assert names(api, "Reporting Entities") == ["Group", "AU01", "NZ01", "UK01"]
    with pytest.raises(ModelError) as exc:
        find_subset(entity, "Big APEC", ModelError)
    assert exc.value.problem == "Dimension 'Entity' has no subset 'Big APEC'." and exc.value.valid_options[0] == "Big APAC"


def test_definition_errors():
    with pytest.raises(ModelError, match="defines subset 'twice' twice"):
        api_for({"Twice": {}, "twice": {}})
    with pytest.raises(ModelError, match="not an object of subset name"):
        api_for(["S"])
    with pytest.raises(ModelError, match="not an object"):
        api_for({"S": "leaves"})


# ----- step 2: read_slice axes, describe_model, search_elements --------------------------------
from niisa_ref.api import ApiError  # noqa: E402

SUBSETS = {
    "Reporting Entities": {"description": "Entities we report on", "text": {"regex": "^E", "on": "Code"},
                           "sort": {"by": "name", "descending": True}},
    "Top Revenue": {"hierarchy": {"leaves": True}, "data": {"cube": "Finance", "cell": REVENUE, "top": 2}},
}
FIXED = {"Account": "Revenue", "Time": "Jan", "Measure": "Local Amt"}


def rows(result):
    return [(r["row"], r.get("value", r.get("values"))) for r in result["rows"]]


def test_read_slice_rows_and_columns_by_subset():
    api = api_for(SUBSETS)
    s = api.read_slice("Finance", rows={"dimension": "Entity", "subset": "reporting entities"}, filter=FIXED, include_empty=True)
    assert rows(s) == [("UK01", None), ("NZ01", "1000.33"), ("AU01", "1500.00")]  # the subset's order
    assert all("weight_in_parent" not in r for r in s["rows"])
    s = api.read_slice("Finance", rows={"dimension": "Entity", "subset": "#_Leaves"}, filter=FIXED)
    assert rows(s) == [("AU01", "1500.00"), ("NZ01", "1000.33")]
    assert "3 empty rows left out" in s["truncated"]
    s = api.read_slice("Finance", rows={"dimension": "Account", "parent": "Revenue"},
                       columns={"dimension": "Entity", "subset": "Top Revenue"}, filter={"Time": "Jan", "Measure": "Local Amt"})
    assert s["columns"] == ["AU01", "NZ01"]
    assert rows(s) == [("Sales", ["1000.00", "1000.33"]), ("Services", ["500.00", None])]
    # Weights in a parent belong to parent axes: a subset of Account (whose default parent subtracts Opex) shows none.
    s = api.read_slice("Finance", rows={"dimension": "Account", "subset": "#_Level 1"}, filter={"Time": "Jan", "Measure": "Local Amt"},
                       include_empty=True)
    assert [r["row"] for r in s["rows"]] == ["Revenue", "COGS", "Opex", "FX Translated", "Statistics"]
    assert all("weight_in_parent" not in r for r in s["rows"])
    # where applies after the subset.
    s = api.read_slice("Finance", rows={"dimension": "Entity", "subset": "Reporting Entities", "where": {"Region": "APAC"}},
                       filter=FIXED, include_empty=True)
    assert rows(s) == [("NZ01", "1000.33"), ("AU01", "1500.00")]


def test_read_slice_subset_follows_the_sandbox():
    api = api_for(SUBSETS)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sandbox=sb, cube="Finance", cells=[{"cell": {"Entity": "UK01", "Account": "Sales", "Department": "Sales Dept", "Time": "Jan",
                                                              "Currency": "AUD", "Measure": "Local Amt"}, "value": "5000.00"}])
    axis = {"dimension": "Entity", "subset": "Top Revenue"}
    assert [r["row"] for r in api.read_slice("Finance", rows=axis, filter=FIXED)["rows"]] == ["AU01", "NZ01"]
    assert [r["row"] for r in api.read_slice("Finance", rows=axis, filter=FIXED, sandbox=sb)["rows"]] == ["UK01", "AU01"]


def test_read_slice_subset_errors():
    api = api_for(SUBSETS)
    with pytest.raises(ApiError) as exc:
        api.read_slice("Finance", rows={"dimension": "Entity", "subset": "Reporting Entitys"}, filter=FIXED)
    assert exc.value.problem == "Dimension 'Entity' has no subset 'Reporting Entitys'."
    assert exc.value.valid_options[0] == "Reporting Entities"
    for key, value in (("parent", "APAC"), ("leaves", True)):
        with pytest.raises(ApiError) as exc:
            api.read_slice("Finance", rows={"dimension": "Entity", "subset": "#_Leaves", key: value}, filter=FIXED)
        assert exc.value.problem == f"The rows give both 'subset' and '{key}'."
    with pytest.raises(ApiError, match="The columns give both"):
        api.read_slice("Finance", rows={"dimension": "Account"}, columns={"dimension": "Entity", "subset": "#_All", "parent": "Group"}, filter=FIXED)


def test_describe_model_lists_model_subsets():
    d = api_for(SUBSETS).describe_model()
    entity = next(x for x in d["dimensions"] if x["name"] == "Entity")
    assert entity["subsets"] == [{"name": "Reporting Entities", "description": "Entities we report on", "kind": "dynamic",
                                  "stages": ["text", "sort"], "changes_with": "attribute values"},
                                 {"name": "Top Revenue", "kind": "dynamic", "stages": ["hierarchy", "data"], "changes_with": "cell values"}]
    assert all("subsets" not in x for x in d["dimensions"] if x["name"] != "Entity")
    assert any("standard subsets #_All, #_Leaves, #_Totals" in c for c in d["conventions"])


def test_search_finds_model_subsets():
    api = api_for(SUBSETS)
    r = api.search_elements("revenue")
    assert r["subsets"] == [{"dimension": "Entity", "subset": "Top Revenue"}]
    r = api.search_elements("Reporting Entities", dimension="Entity")
    assert r["subsets"] == [{"dimension": "Entity", "subset": "Reporting Entities", "description": "Entities we report on"}]
    assert "subsets" not in api.search_elements("AU01")
    assert "subsets" not in api.search_elements("leaves")  # standard subsets are in describe_model's conventions
    assert "subsets" not in api.search_elements("tree")
    assert "subsets" not in api.search_elements("revenue", dimension="Account")
