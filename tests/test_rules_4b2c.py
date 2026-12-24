# SPDX-License-Identifier: AGPL-3.0-only
"""stet and input() in rules (stage plan 4b.2c): where a rule stets, the cell is an ordinary input
(writable, stored, summed); elsewhere the rule calculates it and keeps the input it holds, which
shows again when the condition flips. input([X]) reads that held input. In the reference and in
Rust at parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.errors import NiisaError, RuleError
from test_rust_engine import binary  # noqa: F401 (a fixture)

RULES = [
    # Actual is typed in; other versions calculated.
    'rule sales for leaves: [Sales] = if(Version = "Actual", stet, [Units] * [Price])',
    # An override: a typed value wins, clearing it brings the calculation back.
    "rule ovr for leaves: [Out] = if(input([Out]) <> 0, stet, [Units] * 2)",
    # Depends on a cell value: Flag decides.
    "rule fx for leaves: [Fx] = if([Flag] > 0, stet, [Units] + 1)",
    # A total that stets consolidates; Budget totals are set.
    'rule cap for totals: [Units] = if(Version = "Budget", 100, stet)',
    # Reads the input under another rule's cell.
    "rule held for leaves: [Seen] = input([Sales]) + 0",
]
MEASURES = ["Units", "Price", "Sales", "Out", "Flag", "Fx", "Seen"]


def doc(rules=RULES):
    return {"format": 1, "name": "stet",
            "dimensions": [{"name": "Version", "elements": ["Actual", "Budget"]},
                           {"name": "Product", "hierarchies": {"Main": ["All Products", "  P1", "  P2"]}},
                           {"name": "Measure", "elements": MEASURES}],
            "cubes": [{"name": "C", "dimensions": ["Version", "Product", "Measure"], "default_type": "fixed(2)", "rules": rules}]}


# Budget Sales of P1 is held under the rule (it calculates there): loaded, kept, hidden.
DATA = ("Version,Product,Measure,value\n"
        "Actual,P1,Units,2\nActual,P2,Units,3\nBudget,P1,Units,4\nBudget,P2,Units,5\n"
        "Actual,P1,Price,10\nActual,P2,Price,20\nBudget,P1,Price,11\nBudget,P2,Price,21\n"
        "Actual,P1,Sales,25\nActual,P2,Sales,61\nBudget,P1,Sales,999\n")


def model_dir(path: Path, d=None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(d or doc()))
    (path / "data" / "C.csv").write_text(DATA)
    return path


def api_for(tmp_path):
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    return Api(model, data)


def cell(v, p, m):
    return {"Version": v, "Product": p, "Measure": m}


def read(api, cells, sandbox=None):
    return [c["value"] for c in api.read_cells("C", cells, sandbox=sandbox)["cells"]]


# ----- the reference -------------------------------------------------------------------------

def test_values(tmp_path):
    api = api_for(tmp_path)
    cells = [cell(v, p, "Sales") for v in ("Actual", "Budget") for p in ("P1", "P2", "All Products")]
    assert read(api, cells) == ["25.00", "61.00", "86.00", "44.00", "105.00", "149.00"]
    # input() sees the held 999 under Budget P1's calculated Sales; Actual's inputs too.
    assert read(api, [cell("Budget", "P1", "Seen"), cell("Actual", "P2", "Seen"), cell("Budget", "P2", "Seen")]) == ["999.00", "61.00", None]
    # Totals: Budget is set by the rule, Actual stets and consolidates.
    assert read(api, [cell("Budget", "All Products", "Units"), cell("Actual", "All Products", "Units")]) == ["100.00", "5.00"]


def test_writes_go_where_the_rule_stets(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "C", [{"cell": cell("Actual", "P1", "Sales"), "value": "30"}])
    assert read(api, [cell("Actual", "P1", "Sales"), cell("Actual", "All Products", "Sales")], sb) == ["30.00", "91.00"]
    with pytest.raises(NiisaError) as exc:
        api.write_cells(sb, "C", [{"cell": cell("Actual", "P2", "Sales"), "value": "1"},
                                  {"cell": cell("Budget", "P2", "Sales"), "value": "7"}])
    assert "is calculated by rule 'sales' here" in str(exc.value)
    # Nothing of the refused write stayed.
    assert read(api, [cell("Actual", "P2", "Sales"), cell("Budget", "P2", "Sales"), cell("Budget", "P2", "Seen")], sb) == ["61.00", "105.00", None]


def test_an_override_and_its_input(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    out = cell("Actual", "P1", "Out")
    assert read(api, [out], sb) == ["4.00"]
    api.write_cells(sb, "C", [{"cell": out, "value": "7"}])  # stets once written
    assert read(api, [out, cell("Actual", "All Products", "Out")], sb) == ["7.00", "13.00"]
    api.write_cells(sb, "C", [{"cell": out, "value": ""}])  # clearing is always allowed
    assert read(api, [out], sb) == ["4.00"]


def test_the_input_comes_back_when_the_condition_flips(tmp_path):
    api = api_for(tmp_path)
    sb = api.create_sandbox()["sandbox"]
    fx, flag = cell("Budget", "P1", "Fx"), cell("Budget", "P1", "Flag")
    assert read(api, [fx], sb) == ["5.00"]
    # Flag and the value in one write: checked once both are applied.
    api.write_cells(sb, "C", [{"cell": flag, "value": "1"}, {"cell": fx, "value": "42"}])
    assert read(api, [fx], sb) == ["42.00"]
    api.write_cells(sb, "C", [{"cell": flag, "value": ""}])
    assert read(api, [fx, cell("Budget", "All Products", "Fx")], sb) == ["5.00", "11.00"]
    api.write_cells(sb, "C", [{"cell": flag, "value": "2"}])
    assert read(api, [fx], sb) == ["42.00"]
    api.commit_sandbox(sb)
    assert read(api, [fx]) == ["42.00"]


def test_explain(tmp_path):
    api = api_for(tmp_path)
    e = api.explain_cell("C", cell("Actual", "P1", "Sales"))
    assert (e["source"], e["stet_rule"]) == ("input", "sales")
    e = api.explain_cell("C", cell("Budget", "P1", "Seen"))
    assert e["formula"] == "Seen = input([Sales]) 999.00 + 0 = 999.00"
    assert e["inputs"] == [{"cube": "C", "cell": cell("Budget", "P1", "Sales"), "value": "999.00", "input": True}]
    e = api.explain_cell("C", cell("Budget", "P1", "Sales"))
    assert e["formula"] == 'Sales = if(Version = "Actual", stet, [Units] 4.00 * [Price] 11.00) = 44.00'
    assert [i["cell"]["Measure"] for i in e["inputs"]] == ["Units", "Price"]


def test_the_companion_is_internal(tmp_path):
    api = api_for(tmp_path)
    assert [c["name"] for c in api.describe_model()["cubes"]] == ["C"]
    with pytest.raises(NiisaError) as exc:
        api.read_cells("#_input_C", [cell("Budget", "P1", "Sales")])
    assert "There is no cube '#_input_C'" in str(exc.value)


ERRORS = [
    ("[Out] = [Units] + stet", "uses stet inside a calculation"),
    ("[Out] = if(stet, 1, 2)", "uses stet inside a calculation"),
    ("[Out] = ifempty(stet, 2)", "uses stet inside a calculation"),
    ("[Out] = stet", "is stet everywhere"),
    ("[Out] = input([Units])", "reads input(...) of cube 'C', which has no rule with stet"),
    ("[Out] = input(3)", "input takes a reference"),
]


@pytest.mark.parametrize("rule,message", ERRORS)
def test_errors(rule, message):
    with pytest.raises(RuleError) as exc:
        Model.from_dict(doc([f"rule r for leaves: {rule}"]))
    assert message in str(exc.value)


# ----- Rust against the reference ---------------------------------------------------------------

def test_rust_compiles_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    cases = [RULES, ['rule r for leaves: [Out] = if([Flag] > 0, if(Version = "Actual", stet, 1), ifempty([Units], stet))'],
             ["rule r for all: [Price] = if(isleaf(Product), stet, [Sales] / [Units])", "rule s for leaves: [Out] = input([Price]) * 2"]]
    cases += [[f"rule r for leaves: {r}"] for r, _ in ERRORS]
    for k, rules in enumerate(cases):
        d = doc(rules)
        (tmp_path / f"c{k}").mkdir()
        assert rust(binary, d, tmp_path / f"c{k}") == python(d), rules


def all_cells():
    return [cell(v, p, m) for v in ("Actual", "Budget") for p in ("P1", "P2", "All Products") for m in MEASURES]


def test_rust_matches(binary, tmp_path):
    from test_rust_server import check_parity
    cells = all_cells()
    w = lambda sb, items: ("write_cells", {"sandbox": sb, "cube": "C", "cells": [{"cell": c, "value": v} for c, v in items]})  # noqa: E731
    calls = [("read_cells", {"cube": "C", "cells": cells}),
             *[("explain_cell", {"cube": "C", "cell": c, "trace": True}) for c in cells[::3]],
             ("describe_model", {}),
             ("read_cells", {"cube": "#_input_C", "cells": cells[:1]}),
             ("create_sandbox", {"name": "s"}),
             w("s", [(cell("Actual", "P1", "Sales"), "30")]),
             w("s", [(cell("Actual", "P2", "Sales"), "1"), (cell("Budget", "P2", "Sales"), "7")]),  # refused
             w("s", [(cell("Actual", "P1", "Out"), "7")]),
             w("s", [(cell("Budget", "P1", "Flag"), "1"), (cell("Budget", "P1", "Fx"), "42")]),
             ("read_cells", {"sandbox": "s", "cube": "C", "cells": cells}),
             w("s", [(cell("Budget", "P1", "Flag"), "")]),
             ("read_cells", {"sandbox": "s", "cube": "C", "cells": cells}),
             *[("explain_cell", {"sandbox": "s", "cube": "C", "cell": c}) for c in cells[1::4]],
             w("s", [(cell("Actual", "P1", "Out"), "")]),
             ("diff_sandbox", {"sandbox": "s"}),
             ("validate_sandbox", {"sandbox": "s"}),
             w("s", [(cell("Budget", "P1", "Flag"), "3")]),
             ("commit_sandbox", {"sandbox": "s"}),
             ("read_cells", {"cube": "C", "cells": cells}),
             # Direct writes: accepted where the rule stets, refused where it calculates.
             ("write_cells", {"cube": "C", "cells": [{"cell": cell("Actual", "P2", "Out"), "value": "5"}]}),
             ("write_cells", {"cube": "C", "cells": [{"cell": cell("Budget", "P2", "Fx"), "value": "5"}]}),
             ("read_cells", {"cube": "C", "cells": cells}),
             ("explain_cell", {"cube": "C", "cell": cell("Budget", "P1", "Fx")})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)


def _tool(server, name, args, i=[100]):  # noqa: B006 (a call counter)
    i[0] += 1
    r = server.handle({"jsonrpc": "2.0", "id": i[0], "method": "tools/call", "params": {"name": name, "arguments": args}})
    return json.loads(r["result"]["content"][0]["text"])


def test_rust_compile_and_restart_keep_held_inputs(binary, tmp_path):
    """niisa compile reads the data file itself (the parity tests export with Python): inputs at
    cells where a rule stets, and under it where it calculates, survive it and a restart."""
    import subprocess
    from test_rust_server import RustServer
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    engine = path / "engine"
    api = api_for(tmp_path / "ref")
    cells = all_cells()
    server = RustServer(binary, engine, durable=True)
    try:
        assert [c["value"] for c in _tool(server, "read_cells", {"cube": "C", "cells": cells})["cells"]] == read(api, cells)
        flag, fx = cell("Budget", "P1", "Flag"), cell("Budget", "P1", "Fx")
        _tool(server, "write_cells", {"cube": "C", "cells": [{"cell": flag, "value": "1"}, {"cell": fx, "value": "42"}]})
        _tool(server, "write_cells", {"cube": "C", "cells": [{"cell": flag, "value": ""}]})  # held, calculated again
    finally:
        server.close()
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "C", [{"cell": cell("Budget", "P1", "Flag"), "value": "1"}, {"cell": cell("Budget", "P1", "Fx"), "value": "42"}])
    api.write_cells(sb, "C", [{"cell": cell("Budget", "P1", "Flag"), "value": ""}])
    api.commit_sandbox(sb)
    server = RustServer(binary, engine, durable=True)
    try:
        assert [c["value"] for c in _tool(server, "read_cells", {"cube": "C", "cells": cells})["cells"]] == read(api, cells)
        _tool(server, "write_cells", {"cube": "C", "cells": [{"cell": cell("Budget", "P1", "Flag"), "value": "1"}]})
        assert _tool(server, "read_cells", {"cube": "C", "cells": [cell("Budget", "P1", "Fx")]})["cells"][0]["value"] == "42.00"
    finally:
        server.close()
