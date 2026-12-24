# SPDX-License-Identifier: AGPL-3.0-only
"""A lookup inside an AND that the compiler did not choose as the driver (an FX rate by the entity's
currency attribute, times the input held under a rule that stets). When the attribute changes, Rust
finds the cells that can start to exist from the rest of the AND, not from the attribute's whole
fan, which made save_rule hang on a large cube. NIISA_ENUM_LIMIT=1 sends every such change down
that path; the answers must match the reference's either way."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)

ENTITIES = ["E1", "E2", "E3", "E4", "E5"]
MONTHS = ["M1", "M2", "M3"]
RULE = ('rule conv for leaves: [Measure:Sales] = if(attr(Entity, "Currency") = "EUR", stet, '
        'input([Measure:Sales]) * FX![Rate, Currency:attr(Entity, "Currency")])')


def doc():
    return {
        "format": 1, "name": "conv",
        "dimensions": [
            {"name": "Entity", "hierarchies": {"Main": ["All Entities", *[f"  {e}" for e in ENTITIES]]},
             "attributes": {"Currency": {"kind": "text"}},
             "elements": {"E1": {"attributes": {"Currency": "EUR"}}, "E2": {"attributes": {"Currency": "USD"}},
                          "E4": {"attributes": {"Currency": "GBP"}}, "E5": {"attributes": {"Currency": "USD"}}}},
            {"name": "Month", "hierarchies": {"Main": ["Year", *[f"  {m}" for m in MONTHS]]}},
            {"name": "Measure", "elements": ["Sales", "Qty"]},
            {"name": "Currency", "elements": ["EUR", "USD", "GBP"]},
            {"name": "FXM", "elements": ["Rate"]},
        ],
        "cubes": [
            {"name": "Sales", "dimensions": ["Entity", "Month", "Measure"], "default_type": "fixed(2)"},
            {"name": "FX", "dimensions": ["Currency", "FXM"], "default_type": "fixed(4)"},
        ],
    }


DATA = {
    # E3 has no currency yet; E4's M2 and E5's M1 are empty; Qty is outside the rule's target
    "Sales": ("Entity,Month,Measure,value\nE1,M1,Sales,100\nE1,M2,Sales,110\nE2,M1,Sales,200\nE2,M3,Sales,230\n"
              "E3,M1,Sales,300\nE3,M2,Sales,310\nE4,M1,Sales,400\nE4,M3,Sales,430\nE5,M2,Sales,520\nE5,M1,Qty,5\n"),
    "FX": "Currency,FXM,value\nUSD,Rate,1.5\nGBP,Rate,0.8\n",
}


def model_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(doc()))
    for cube, text in DATA.items():
        (path / "data" / f"{cube}.csv").write_text(text)
    return path


def _calls():
    cells = [{"Entity": e, "Month": m, "Measure": me} for e in [*ENTITIES, "All Entities"] for m in [*MONTHS, "Year"] for me in ("Sales", "Qty")]
    attr = lambda e, v: {"cell": {"Entity": e, "#_Entity_": "Currency"}, "value": v}  # noqa: E731
    return [
        ("create_sandbox", {"name": "s"}),
        ("save_rule", {"sandbox": "s", "cube": "Sales", "rule": RULE}),
        ("read_cells", {"sandbox": "s", "cube": "Sales", "cells": cells}),
        # blank to USD (cells start to exist), USD to EUR (stet: the input shows), EUR to GBP
        ("write_cells", {"sandbox": "s", "cube": "#_Entity", "cells": [attr("E3", "USD"), attr("E2", "EUR"), attr("E1", "GBP")]}),
        ("read_cells", {"sandbox": "s", "cube": "Sales", "cells": cells}),
        # a currency with no rate, then the rate arrives
        ("write_cells", {"sandbox": "s", "cube": "FX", "cells": [{"cell": {"Currency": "EUR", "FXM": "Rate"}, "value": "1"}]}),
        ("write_cells", {"sandbox": "s", "cube": "#_Entity", "cells": [attr("E5", "")]}),
        ("read_cells", {"sandbox": "s", "cube": "Sales", "cells": cells}),
        ("explain_cell", {"sandbox": "s", "cube": "Sales", "cell": {"Entity": "E3", "Month": "M2", "Measure": "Sales"}}),
        ("commit_sandbox", {"sandbox": "s"}),
        ("read_cells", {"cube": "Sales", "cells": cells}),
        # on the base: a direct attribute write, then a rate change
        ("write_cells", {"cube": "#_Entity", "cells": [attr("E5", "GBP"), attr("E4", "EUR")]}),
        ("read_cells", {"cube": "Sales", "cells": cells}),
        ("write_cells", {"cube": "FX", "cells": [{"cell": {"Currency": "GBP", "FXM": "Rate"}, "value": "0.75"}]}),
        ("read_cells", {"cube": "Sales", "cells": cells}),
    ]


@pytest.mark.parametrize("enum_limit", [None, "1"])
def test_rust_matches_the_reference(binary, tmp_path, monkeypatch, enum_limit):  # noqa: F811
    from test_rust_server import check_parity
    if enum_limit:
        monkeypatch.setenv("NIISA_ENUM_LIMIT", enum_limit)
    check_parity(binary, model_dir(tmp_path / "m"), _calls(), guard=False)


def test_values_in_the_reference(tmp_path):
    """The reference's answers, spelt out, so parity is with the right numbers."""
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    api = Api(model, data)
    sb = api.create_sandbox(name="s")["sandbox"]
    api.save_rule("Sales", sandbox=sb, rule=RULE)

    def sales(e):
        got = api.read_cells("Sales", [{"Entity": e, "Month": m, "Measure": "Sales"} for m in MONTHS], sandbox=sb)["cells"]
        return [c["value"] for c in got]

    assert sales("E1") == ["100.00", "110.00", None]  # EUR: stet keeps the inputs
    assert sales("E2") == ["300.00", None, "345.00"]  # USD at 1.5
    assert sales("E3") == [None, None, None]  # no currency: no rate
    api.write_cells(sandbox=sb, cube="#_Entity", cells=[{"cell": {"Entity": "E3", "#_Entity_": "Currency"}, "value": "USD"},
                                                        {"cell": {"Entity": "E2", "#_Entity_": "Currency"}, "value": "EUR"}])
    assert sales("E3") == ["450.00", "465.00", None]  # its held inputs now convert
    assert sales("E2") == ["200.00", None, "230.00"]  # stet again: the inputs show
