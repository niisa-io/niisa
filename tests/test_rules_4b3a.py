# SPDX-License-Identifier: AGPL-3.0-only
"""Lookups in references (stage plan 4b.3a): an element position read per cell from a text
attribute (attr), a text cell of a cube, a whole number naming an element, or the cell's parent;
text attributes compared with elements and quoted text. Values, totals, explain and rule
warnings in the reference; recalculation after writes to the text, the looked-up cube and the
rule's own inputs, checked against a model built from scratch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.errors import RuleError

ENTITIES = ["E1", "E2", "E3", "E4", "E5"]

RULES = [
    'rule eur for leaves: [Sales EUR] = [Sales] * FX![Rate, Currency:attr(Entity, "Currency")]',
    "rule rate for leaves: [Rate Out] = FX![Rate, Currency:Set![Entity Currency]]",
    "rule growth for leaves: [Year Growth] = Growth![Growth, Year:Set![Plan Year]]",
    'rule retail for leaves: [Flag] = if(attr(Entity, "Type") = "Retail", 1, 0) * [Sales]',
    "rule parent for leaves: [Parent Sales] = [Sales, Entity:parent(Entity)]",
]
HOME = 'rule home for leaves: [Home] = if(attr(Entity, "Currency") = Currency, [Local], 0)'


def doc(rules=RULES):
    return {
        "format": 1, "name": "fx",
        "dimensions": [
            {"name": "Entity", "hierarchies": {"Main": ["All Entities", "  North", "    E1", "    E2", "  South", "    E3", "    E4", "    E5"]},
             "attributes": {"Currency": {"kind": "text"}, "Type": {"kind": "text"}},
             "elements": {"E1": {"attributes": {"Currency": "EUR", "Type": "Retail"}},
                          "E2": {"attributes": {"Currency": "USD", "Type": "retail"}},
                          "E3": {"attributes": {"Type": "Wholesale"}},
                          "E4": {"attributes": {"Currency": "us dollar"}},
                          "E5": {"attributes": {"Currency": "EUD"}}}},
            {"name": "Currency", "hierarchies": {"Main": ["All Currencies", "  EUR", "  USD", "  GBP"]},
             "attributes": {"Name": {"kind": "alias"}},
             "elements": {"USD": {"attributes": {"Name": "US Dollar"}}}},
            {"name": "Measure", "elements": ["Sales", "Sales EUR", "Rate Out", "Year Growth", "Flag", "Parent Sales", "Local", "Home"]},
            {"name": "FXM", "elements": ["Rate"]},
            {"name": "Year", "elements": ["2024", "2025"]},
            {"name": "GM", "elements": ["Growth"]},
            {"name": "SetM", "elements": {"Entity Currency": {"type": "text"}, "Plan Year": {"type": "fixed(0)"}}},
        ],
        "cubes": [
            {"name": "Fin", "dimensions": ["Entity", "Measure"], "default_type": "fixed(2)", "rules": rules},
            {"name": "Loc", "dimensions": ["Entity", "Currency", "Measure"], "default_type": "fixed(2)", "rules": [HOME]},
            {"name": "FX", "dimensions": ["Currency", "FXM"], "default_type": "fixed(4)"},
            {"name": "Growth", "dimensions": ["Year", "GM"], "default_type": "fixed(4)"},
            {"name": "Set", "dimensions": ["Entity", "SetM"], "type_dimensions": ["SetM"]},
        ],
    }


DATA = {
    "Fin": "Entity,Measure,value\nE1,Sales,100\nE2,Sales,200\nE3,Sales,300\nE4,Sales,400\nE5,Sales,500\n",
    "FX": "Currency,FXM,value\nEUR,Rate,1\nUSD,Rate,0.9\nGBP,Rate,1.15\n",
    "Growth": "Year,GM,value\n2024,Growth,0.05\n2025,Growth,0.1\n",
    "Set": 'Entity,SetM,value\nE1,Entity Currency,USD\nE2,Entity Currency,GBP\nE4,Entity Currency,nope\nE1,Plan Year,2025\nE2,Plan Year,2024\nE3,Plan Year,2026\n',
}


def model_dir(path: Path, d=None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(d or doc()))
    for cube, text in DATA.items():
        (path / "data" / f"{cube}.csv").write_text(text)
    return path


def api_for(tmp_path, d=None):
    model, data = load_model_dir(model_dir(tmp_path / "m", d))
    return Api(model, data)


def column(api, measure, sandbox=None, entities=ENTITIES):
    cells = [{"Entity": e, "Measure": measure} for e in entities]
    return [c["value"] for c in api.read_cells("Fin", cells, sandbox=sandbox)["cells"]]


# ----- values ------------------------------------------------------------------------------------

@pytest.mark.parametrize("measure,expected", [
    # E1 EUR; E2 USD; E3 blank; E4 "us dollar", USD's alias in another case; E5 "EUD", no such currency
    ("Sales EUR", ["100.00", "180.00", None, "360.00", None]),
    # a text cell of another cube: E1 USD, E2 GBP, E3 empty, E4 "nope", E5 no cell
    ("Rate Out", ["0.90", "1.15", None, None, None]),
    # a whole number names an element: 2025, 2024; 2026 names none
    ("Year Growth", ["0.10", "0.05", None, None, None]),
    # a text attribute compared with quoted text, as names compare (case aside); 0 is stored as empty
    ("Flag", ["100.00", "200.00", None, None, None]),
    # the parent's total: North 300, South 1,200
    ("Parent Sales", ["300.00", "300.00", "1200.00", "1200.00", "1200.00"]),
])
def test_values(tmp_path, measure, expected):
    assert column(api_for(tmp_path), measure) == expected


def test_totals_consolidate(tmp_path):
    api = api_for(tmp_path)
    assert column(api, "Sales EUR", entities=["North", "South", "All Entities"]) == ["280.00", "360.00", "640.00"]


def test_text_attribute_compared_with_the_cells_element(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    cells = [{"cell": {"Entity": e, "Currency": c, "Measure": "Local"}, "value": "10"}
             for e in ENTITIES for c in ("EUR", "USD", "GBP")]
    api.write_cells(sb, "Loc", cells)
    got = api.read_cells("Loc", [{"Entity": e, "Currency": "All Currencies", "Measure": "Home"} for e in ENTITIES], sandbox=sb)
    # E1 EUR and E2 USD by name, E4 by USD's alias; E3 blank and E5 "EUD" match no currency
    assert [c["value"] for c in got["cells"]] == ["10.00", "10.00", None, "10.00", None]


# ----- changes recalculate -------------------------------------------------------------------------

def test_writes_recalculate_like_a_fresh_model(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "#_Entity", [{"cell": {"Entity": "E3", "#_Entity_": "Currency"}, "value": "GBP"},
                                     {"cell": {"Entity": "E1", "#_Entity_": "Currency"}, "value": "USD"},
                                     {"cell": {"Entity": "E2", "#_Entity_": "Type"}, "value": "Wholesale"}])
    api.write_cells(sb, "FX", [{"cell": {"Currency": "USD", "FXM": "Rate"}, "value": "0.8"}])
    api.write_cells(sb, "Set", [{"cell": {"Entity": "E4", "SetM": "Entity Currency"}, "value": "EUR"},
                                {"cell": {"Entity": "E1", "SetM": "Entity Currency"}, "value": ""},
                                {"cell": {"Entity": "E3", "SetM": "Plan Year"}, "value": "2024"}])
    api.write_cells(sb, "Fin", [{"cell": {"Entity": "E5", "Measure": "Sales"}, "value": "50"}])
    assert column(api, "Sales EUR", sb) == ["80.00", "160.00", "345.00", "320.00", None]
    assert column(api, "Rate Out", sb) == [None, "1.15", None, "1.00", None]
    assert column(api, "Year Growth", sb) == ["0.10", "0.05", "0.05", None, None]
    assert column(api, "Flag", sb) == ["100.00", None, None, None, None]
    assert column(api, "Parent Sales", sb) == ["300.00", "300.00", "750.00", "750.00", "750.00"]
    api.commit_sandbox(sb)
    # the committed state matches a model built from it
    fresh = Api(api.model, api.base.input_cells())
    for m in ("Sales EUR", "Rate Out", "Year Growth", "Flag", "Parent Sales"):
        assert column(api, m) == column(fresh, m), m


# ----- explain and warnings --------------------------------------------------------------------------

def test_explain_names_the_looked_up_cell(tmp_path):
    api = api_for(tmp_path)
    e = api.explain_cell("Fin", {"Entity": "E2", "Measure": "Sales EUR"})
    assert e["formula"] == 'Sales EUR = [Sales] 200.00 * [FX: Currency:attr(Entity, "Currency")] 0.9000 = 180.00'
    assert {"cube": "FX", "cell": {"Currency": "USD", "FXM": "Rate"}, "value": "0.9000"} in e["inputs"]
    blank = api.explain_cell("Fin", {"Entity": "E5", "Measure": "Sales EUR"})
    assert blank["value"] is None


def test_rule_warnings_name_text_that_names_no_element(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "#_Entity", [{"cell": {"Entity": "E1", "#_Entity_": "Currency"}, "value": "EURO"},
                                     {"cell": {"Entity": "E2", "#_Entity_": "Currency"}, "value": ""}])
    warnings = api.validate_sandbox(sb)["rule_warnings"]
    eur = next(w for w in warnings if w["rule"] == "eur")
    reasons = {json.dumps(x["cell"], sort_keys=True): x for x in eur["examples"]}
    e1 = reasons[json.dumps({"Entity": "E1", "Measure": "Sales EUR"}, sort_keys=True)]
    assert e1["reason"] == "lookup names no element" and e1["reads"]["cell"]["Currency"] == '(no element: "EURO")'
    e2 = reasons[json.dumps({"Entity": "E2", "Measure": "Sales EUR"}, sort_keys=True)]
    assert e2["reason"] == "empty lookup" and e2["blank_attribute"] == {"dimension": "Entity", "element": "E2", "attribute": "Currency"}


# ----- errors --------------------------------------------------------------------------------------------

ERRORS = [
    ('[Sales EUR] = FX![Rate, Currency:attr(Entity, "Colour")]', "'Entity' has no attribute 'Colour'"),
    ('[Sales EUR] = FX![Rate, Currency:attr(Region, "Currency")]', "names 'Region', which is not a dimension of cube 'Fin'"),
    ('[Sales EUR] = FX![Rate, Currency:attr(Measure, "Currency")]', "reads an attribute of 'Measure', which declares none"),
    ("[Sales EUR] = FX![Rate, Currency:parent(Entity)]", "parent(Entity) gives an element of 'Entity', but the reference reads it as 'Currency'"),
    ('[Sales EUR] = FX![Rate, Currency:attr(Entity, Currency)]', "attr takes the attribute's name in quotes"),
    ('[Sales EUR] = FX![Rate, Currency:attr(Entity, "Currency")', "no closing"),
    ('[Sales EUR] = attr(Entity, "Currency") * 2', "reads text cells"),
    ('[Sales EUR] = attr(Entity, "Currency") = 2', "compares a text read with a number"),
    ('[Sales EUR] = attr(Entity, "Currency") = attr(Entity, "Type")', "compares two text reads"),
    ('[Sales EUR] = isleaf(attr(Entity, "Currency"))', "gives isleaf a text read"),
    ('[Sales EUR, Entity:attr(Entity, "Currency")] = 1', "a lookup must follow a dimension's name in a reference it reads"),
]


@pytest.mark.parametrize("rule,message", ERRORS)
def test_errors(rule, message):
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc([f"rule r for leaves: {rule}"]))
    assert message in str(exc.value)


# ----- Rust against the reference ---------------------------------------------------------------

from test_rust_engine import binary  # noqa: E402,F401 (a fixture)


def test_rust_compiles_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    good = RULES + [
        'rule iso for leaves: [Flag] = if(isancestor("North", attr(Entity, "Currency")), 1, 0) * [Sales]',
        'rule ne for leaves: [Flag] = if(attr(Entity, "Type") <> "retail", [Sales], 0)',
        "rule nest for leaves: [Rate Out] = FX![Rate, Currency:Set![Entity Currency]] + [Sales, Entity:parent(Entity)]",
        'rule pv for leaves: [Flag] = if(parent(Entity) = "North", [Sales], 0)',
    ]
    for k, rule in enumerate(good):
        d = doc([rule])
        (tmp_path / f"g{k}").mkdir()
        assert rust(binary, d, tmp_path / f"g{k}") == python(d), rule
    d = doc(RULES)
    (tmp_path / "all").mkdir()
    assert rust(binary, d, tmp_path / "all") == python(d)
    for k, (rule, _) in enumerate(ERRORS):
        d = doc([f"rule r for leaves: {rule}"])
        (tmp_path / f"e{k}").mkdir()
        assert rust(binary, d, tmp_path / f"e{k}") == python(d), rule


MEASURES = ["Sales EUR", "Rate Out", "Year Growth", "Flag", "Parent Sales"]
ALL_ENTITIES = ENTITIES + ["North", "South", "All Entities"]


def _parity_calls():
    fin = [{"Entity": e, "Measure": m} for e in ALL_ENTITIES for m in MEASURES]
    loc = [{"Entity": e, "Currency": c, "Measure": "Home"} for e in ALL_ENTITIES for c in ("EUR", "USD", "GBP", "All Currencies")]
    explain = [("explain_cell", {"cube": "Fin", "cell": c}) for c in fin[::3]]
    trace = [("explain_cell", {"cube": "Fin", "cell": {"Entity": e, "Measure": "Sales EUR"}, "trace": True}) for e in ENTITIES]
    return [
        ("read_cells", {"cube": "Fin", "cells": fin}),
        *explain, *trace,
        ("create_sandbox", {"name": "s"}),
        ("write_cells", {"sandbox": "s", "cube": "Loc", "cells": [{"cell": {"Entity": e, "Currency": c, "Measure": "Local"}, "value": "10"}
                                                                  for e in ENTITIES for c in ("EUR", "USD", "GBP")]}),
        ("read_cells", {"sandbox": "s", "cube": "Loc", "cells": loc}),
        ("write_cells", {"sandbox": "s", "cube": "#_Entity", "cells": [
            {"cell": {"Entity": "E3", "#_Entity_": "Currency"}, "value": "GBP"},
            {"cell": {"Entity": "E1", "#_Entity_": "Currency"}, "value": "EURO"},
            {"cell": {"Entity": "E2", "#_Entity_": "Type"}, "value": "Wholesale"}]}),
        ("read_cells", {"sandbox": "s", "cube": "Fin", "cells": fin}),
        ("read_cells", {"sandbox": "s", "cube": "Loc", "cells": loc}),
        ("validate_sandbox", {"sandbox": "s"}),
        ("explain_cell", {"sandbox": "s", "cube": "Fin", "cell": {"Entity": "E1", "Measure": "Sales EUR"}}),
        ("explain_cell", {"sandbox": "s", "cube": "Fin", "cell": {"Entity": "E1", "Measure": "Sales EUR"}, "trace": True}),
        ("write_cells", {"sandbox": "s", "cube": "FX", "cells": [{"cell": {"Currency": "USD", "FXM": "Rate"}, "value": "0.8"}]}),
        ("write_cells", {"sandbox": "s", "cube": "Set", "cells": [
            {"cell": {"Entity": "E4", "SetM": "Entity Currency"}, "value": "EUR"},
            {"cell": {"Entity": "E1", "SetM": "Entity Currency"}, "value": ""},
            {"cell": {"Entity": "E3", "SetM": "Plan Year"}, "value": "2024"}]}),
        ("write_cells", {"sandbox": "s", "cube": "Fin", "cells": [{"cell": {"Entity": "E5", "Measure": "Sales"}, "value": "50"}]}),
        ("read_cells", {"sandbox": "s", "cube": "Fin", "cells": fin}),
        ("read_cells", {"cube": "Fin", "cells": fin}),  # the base is unchanged
        ("diff_sandbox", {"sandbox": "s"}),
        ("commit_sandbox", {"sandbox": "s"}),
        ("read_cells", {"cube": "Fin", "cells": fin}),
        ("read_cells", {"cube": "Loc", "cells": loc}),
        # a direct write, and the base moving under an open sandbox
        ("create_sandbox", {"name": "t"}),
        ("write_cells", {"cube": "#_Entity", "cells": [{"cell": {"Entity": "E5", "#_Entity_": "Currency"}, "value": "US Dollar"}]}),
        ("read_cells", {"cube": "Fin", "cells": fin}),
        ("read_cells", {"sandbox": "t", "cube": "Fin", "cells": fin}),
        ("refresh_sandbox", {"sandbox": "t"}),
        ("read_cells", {"sandbox": "t", "cube": "Fin", "cells": fin}),
        ("discard_sandbox", {"sandbox": "t"}),
    ]


def test_rust_server_matches(binary, tmp_path):
    from test_rust_server import check_parity
    check_parity(binary, model_dir(tmp_path / "m"), _parity_calls(), guard=False)


def test_rust_after_a_structure_change_and_a_restart(binary, tmp_path):
    """A rule with a lookup added through MCP (a sandbox with its own engine), committed, then the
    server restarted from its log: the same answers as the reference."""
    from test_rust_server import check_parity
    d = doc(RULES[:1])
    fin = [{"Entity": e, "Measure": m} for e in ALL_ENTITIES for m in MEASURES]
    calls = [
        ("create_sandbox", {"name": "s"}),
        ("save_rule", {"sandbox": "s", "cube": "Fin", "rule": RULES[1]}),
        ("save_rule", {"sandbox": "s", "cube": "Fin", "rule": RULES[4]}),
        ("read_cells", {"sandbox": "s", "cube": "Fin", "cells": fin}),
        ("write_cells", {"sandbox": "s", "cube": "Set", "cells": [{"cell": {"Entity": "E3", "SetM": "Entity Currency"}, "value": "EUR"}]}),
        ("read_cells", {"sandbox": "s", "cube": "Fin", "cells": fin}),
        ("commit_sandbox", {"sandbox": "s"}),
        ("read_cells", {"cube": "Fin", "cells": fin}),
    ]
    check_parity(binary, model_dir(tmp_path / "m", d), calls, guard=False)


def _own_text_doc():
    """A text cell in the rule's own cube names the element: Fin![Ccy] picks the FX rate."""
    d = doc(['rule own for leaves: [Rate Out] = FX![Rate, Currency:[Ccy]] * [Sales]'])
    fin = d["cubes"][0]
    fin["type_dimensions"] = ["Measure"]
    measures = d["dimensions"][2]
    measures["elements"] = {m: {} for m in measures["elements"]}
    measures["elements"]["Ccy"] = {"type": "text"}
    return d


def _own_text_calls():
    fin = [{"Entity": e, "Measure": "Rate Out"} for e in ALL_ENTITIES]
    return [
        ("read_cells", {"cube": "Fin", "cells": fin}),
        ("create_sandbox", {"name": "s"}),
        ("write_cells", {"sandbox": "s", "cube": "Fin", "cells": [
            {"cell": {"Entity": "E1", "Measure": "Ccy"}, "value": "USD"},
            {"cell": {"Entity": "E2", "Measure": "Ccy"}, "value": "gbp"},
            {"cell": {"Entity": "E3", "Measure": "Ccy"}, "value": "nope"}]}),
        ("read_cells", {"sandbox": "s", "cube": "Fin", "cells": fin}),
        ("explain_cell", {"sandbox": "s", "cube": "Fin", "cell": {"Entity": "E3", "Measure": "Rate Out"}, "trace": True}),
        ("commit_sandbox", {"sandbox": "s"}),
        ("read_cells", {"cube": "Fin", "cells": fin}),
        ("write_cells", {"cube": "Fin", "cells": [{"cell": {"Entity": "E1", "Measure": "Ccy"}, "value": ""}]}),
        ("read_cells", {"cube": "Fin", "cells": fin}),
    ]


def test_text_in_the_rules_own_cube(tmp_path):
    api = api_for(tmp_path, _own_text_doc())
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Fin", [{"cell": {"Entity": "E1", "Measure": "Ccy"}, "value": "USD"},
                                {"cell": {"Entity": "E2", "Measure": "Ccy"}, "value": "gbp"}])
    assert column(api, "Rate Out", sb) == ["90.00", "230.00", None, None, None]


def test_rust_text_in_the_rules_own_cube(binary, tmp_path):
    from test_rust_server import check_parity
    check_parity(binary, model_dir(tmp_path / "m", _own_text_doc()), _own_text_calls(), guard=False)


def _rust_calls(binary, engine, calls, env=None, durable=False):
    import os
    from test_rust_server import RustServer
    s = RustServer(binary, engine, durable=durable, env={**os.environ, **(env or {})})
    out = [s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}})["result"]
           for i, (t, a) in enumerate(calls, start=1)]
    s.close()
    return out


@pytest.mark.parametrize("own_text", [False, True])
def test_rust_texts_before_rules_answers_as_texts_after(binary, tmp_path, own_text):
    """An engine given its text cells before its rules are worked out (docs/texts-before-rules.md)
    answers as one given them after, the way it was built before (NIISA_TEXTS_AFTER=1): on open,
    in a sandbox, after structure changes that rebuild the sandbox's engine (a rule, a label, a
    new dimension that renumbers the cubes), and after their commit."""
    from niisa_ref.export import export_dir
    d = _own_text_doc() if own_text else doc()
    calls = (_own_text_calls() if own_text else _parity_calls()) + [
        ("create_sandbox", {"name": "u"}),
        ("save_rule", {"sandbox": "u", "cube": "Fin", "rule": HOME.replace("home", "home2").replace("[Home]", "[Parent Sales]").replace("[Local]", "[Sales]")}),
        ("set_metadata", {"sandbox": "u", "dimension": "Entity", "description": "Legal entities"}),
        ("read_cells", {"sandbox": "u", "cube": "Fin", "cells": [{"Entity": e, "Measure": m} for e in ENTITIES for m in ("Sales EUR", "Rate Out", "Flag", "Parent Sales")]}),
        ("add_dimension", {"sandbox": "u", "dimension": {"name": "Region", "description": "Where", "hierarchies": {"R": ["All Regions", "  East"]},
                                                         "attributes": {"Code": {"kind": "text"}}}}),
        ("read_cells", {"sandbox": "u", "cube": "Fin", "cells": [{"Entity": e, "Measure": m} for e in ENTITIES for m in ("Sales EUR", "Rate Out", "Flag", "Parent Sales")]}),
        ("commit_sandbox", {"sandbox": "u"}),
        ("read_cells", {"cube": "Fin", "cells": [{"Entity": e, "Measure": m} for e in ALL_ENTITIES for m in MEASURES]}),
    ]
    engine = export_dir(model_dir(tmp_path / "m", d))
    now = _rust_calls(binary, engine, calls)
    before = _rust_calls(binary, engine, calls, {"NIISA_TEXTS_AFTER": "1"})
    for i, (a, b) in enumerate(zip(now, before)):
        assert a == b, f"call {i + 1} {calls[i][0]}: {a} != {b}"


def test_rust_text_cells_drive_rule_cells_when_an_engine_is_built(binary, tmp_path):
    """A rule cell only a text cell makes (if([Ccy] = "USD", ...)) is there after a restart, when
    the engine is built with its text cells; the planted bug, text cells left out as drivers
    (NIISA_TEST_NO_TEXT_DRIVERS=1), loses it."""
    from niisa_ref.export import export_dir
    d = _own_text_doc()
    d["cubes"][0]["rules"] = ['rule flag for leaves: [Flag] = if([Ccy] = "USD", 1, 0)']
    engine = export_dir(model_dir(tmp_path / "m", d))
    _rust_calls(binary, engine, [("write_cells", {"cube": "Fin", "cells": [{"cell": {"Entity": "E1", "Measure": "Ccy"}, "value": "USD"}]})], durable=True)
    read = [("read_cells", {"cube": "Fin", "cells": [{"Entity": "E1", "Measure": "Flag"}]})]
    value = lambda env=None: json.loads(_rust_calls(binary, engine, read, env, durable=True)[0]["content"][0]["text"])["cells"][0]["value"]  # noqa: E731
    assert value() == value({"NIISA_TEXTS_AFTER": "1"}) == "1.00"
    assert value({"NIISA_TEST_NO_TEXT_DRIVERS": "1"}) != "1.00"
