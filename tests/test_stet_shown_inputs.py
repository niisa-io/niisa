# SPDX-License-Identifier: AGPL-3.0-only
"""Where a rule stets, the cell is an ordinary input (4b.2c), so the tools that read inputs read it:
copy_slice copies it, export without rule values exports it, drill_through lists it. Inputs held
where the rule calculates stay hidden. Found by the swarm benchmark (Dec 3): copy_slice skipped
an FX rule's AUD cells, and refused, or copied part of a slice, without saying so. In the
reference, and in Rust at parity."""

from __future__ import annotations

import json
from pathlib import Path

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)

RULES = [
    # Budget is calculated; Actual and Forecast are typed in.
    'rule s for leaves: [Sales] = if(Version = "Budget", [Units] * [Price], stet)',
    # An override: Actual P2 Out is held under the rule where it calculates (Flag is empty there).
    "rule o for leaves: [Out] = if([Flag] > 0, stet, [Units] * 2)",
]


def doc():
    return {"format": 1, "name": "shown",
            "dimensions": [{"name": "Version", "elements": ["Actual", "Budget", "Forecast"]},
                           {"name": "Product", "hierarchies": {"Main": ["All Products", "  P1", "  P2", "  P3"]}},
                           {"name": "Measure", "elements": ["Units", "Price", "Sales", "Flag", "Out"]}],
            "cubes": [{"name": "C", "dimensions": ["Version", "Product", "Measure"], "default_type": "fixed(2)", "rules": RULES}]}


DATA = ("Version,Product,Measure,value\n"
        "Actual,P1,Sales,25\nActual,P2,Sales,61\nActual,P3,Units,7\n"
        "Budget,P1,Units,4\nBudget,P1,Price,11\n"
        "Actual,P1,Flag,1\nActual,P1,Out,9\nActual,P2,Out,5\nBudget,P2,Out,8\n")


def model_dir(path: Path) -> Path:
    (path / "data").mkdir(parents=True, exist_ok=True)
    (path / "model.json").write_text(json.dumps(doc()))
    (path / "data" / "C.csv").write_text(DATA)
    return path


def cell(v, p, m):
    return {"Version": v, "Product": p, "Measure": m}


def test_the_reference_reads_stet_cells_as_inputs(tmp_path):
    api = Api(*load_model_dir(model_dir(tmp_path / "m")))
    rows = api.export("cube", "C")["content"].splitlines()
    assert "Actual,P1,Sales,25.00" in rows and "Actual,P2,Sales,61.00" in rows  # where the rule stets
    assert "Actual,P1,Out,9.00" in rows and "Actual,P2,Out,5.00" not in rows  # held where it calculates: hidden
    assert not any(r.startswith("Budget,P1,Sales") for r in rows)  # a rule result
    drill = api.drill_through("C", cell("Actual", "All Products", "Sales"))
    assert [r["value"] for r in drill["rows"]] == ["61.00", "25.00"]
    sb = api.create_sandbox()["sandbox"]
    copied = api.copy_slice(sandbox=sb, cube="C", source={"Version": "Actual"}, target={"Version": "Forecast"})
    # Sales P1 and P2, Units P3, Flag P1, and Out P1 (its rule stets: Flag is set); not Out P2 (held, hidden).
    # Out P1 lands too: Flag P1 is copied in the same call, so the rule stets there once it is applied.
    assert copied["source_cells"] == 5
    got = api.read_cells(sandbox=sb, cube="C", cells=[cell("Forecast", p, "Sales") for p in ("P1", "P2", "All Products")])
    assert [c["value"] for c in got["cells"]] == ["25.00", "61.00", "86.00"]


def test_rust_matches(binary, tmp_path):  # noqa: F811 (the fixture)
    from test_rust_server import check_parity
    totals = [cell(v, "All Products", m) for v in ("Actual", "Forecast") for m in ("Sales", "Out")]
    leaves = [cell(v, p, m) for v in ("Actual", "Budget", "Forecast") for p in ("P1", "P2", "P3") for m in ("Units", "Sales", "Flag", "Out")]
    calls = [("export", {"what": "cube", "name": "C"}),
             ("export", {"what": "cube", "name": "C", "rule_values": True}),
             *[("drill_through", {"cube": "C", "cell": c}) for c in totals],
             ("create_sandbox", {"name": "s"}),
             ("copy_slice", {"sandbox": "s", "cube": "C", "source": {"Version": "Actual"}, "target": {"Version": "Forecast"}}),
             ("copy_slice", {"sandbox": "s", "cube": "C", "source": {"Version": "Actual"}, "target": {"Version": "Forecast"},
                             "filter": {"Measure": "Sales"}, "factor": "1.1"}),
             ("read_cells", {"sandbox": "s", "cube": "C", "cells": leaves + totals}),
             *[("drill_through", {"sandbox": "s", "cube": "C", "cell": c}) for c in totals],
             ("commit_sandbox", {"sandbox": "s"}),
             ("export", {"what": "cube", "name": "C"}),
             # Flag set at Actual P2: its held Out (5) shows, and is exported and copied from then on.
             # Out P2 holds 5 but had no value (its Units are empty): the flip must reach the total too.
             ("write_cells", {"cube": "C", "cells": [{"cell": cell("Actual", "P2", "Flag"), "value": "1"}]}),
             ("read_cells", {"cube": "C", "cells": leaves + totals}),
             ("export", {"what": "cube", "name": "C"}),
             ("drill_through", {"cube": "C", "cell": cell("Actual", "All Products", "Out")}),
             # The same in a sandbox: Budget Out P2 holds 8 with nothing calculated; Actual P3 Out is
             # calculated (14) and holds nothing, so where its rule stets it is empty.
             ("create_sandbox", {"name": "t"}),
             ("write_cells", {"sandbox": "t", "cube": "C", "cells": [{"cell": cell("Budget", "P2", "Flag"), "value": "1"},
                                                                     {"cell": cell("Actual", "P3", "Flag"), "value": "1"}]}),
             ("read_cells", {"sandbox": "t", "cube": "C", "cells": leaves + totals + [cell("Budget", "All Products", "Out")]}),
             ("diff_sandbox", {"sandbox": "t"}),
             ("commit_sandbox", {"sandbox": "t"}),
             ("read_cells", {"cube": "C", "cells": leaves + totals + [cell("Budget", "All Products", "Out")]}),
             ("export", {"what": "cube", "name": "C"})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)
