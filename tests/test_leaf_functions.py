# SPDX-License-Identifier: AGPL-3.0-only
"""avgleaves, countleaves and lastleaf: rules for totals that read the stored leaves under the cell
(an average over the leaves that hold a value, how many hold one, the value at the last leaf of a
dimension). The Rust server answers as the reference does, in the base and in a sandbox."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity

DOC = {"name": "fx", "format": 1, "dimensions": [
    {"name": "Month", "hierarchies": {"Calendar": ["FY", "  Q1", "    Jul", "    Aug", "    Sep", "  Q2", "    Oct", "    Nov", "    Dec"]}},
    {"name": "Currency", "hierarchies": {"All": ["All Currencies", "  USD", "  NZD"]}},
    {"name": "FX Measure", "elements": ["Avg Rate", "Closing Rate", "Months", "Spread"]}],
    "cubes": [{"name": "FX", "dimensions": ["Month", "Currency", "FX Measure"], "default_type": "fixed(4)", "rules": [
        "rule AvgT for totals: [Avg Rate] = avgleaves([Avg Rate])",
        "rule CloseT for totals: [Closing Rate] = lastleaf([Closing Rate], Month)",
        "rule CountT for totals: [Months] = countleaves([Avg Rate])",
        "rule SpreadT for totals: [Spread] = lastleaf([Closing Rate], Month) - avgleaves([Avg Rate]) + countleaves([Closing Rate]) / 100"]}]}

VALUES = {("Jul", "USD", "Avg Rate"): "1.40", ("Aug", "USD", "Avg Rate"): "1.50", ("Oct", "USD", "Avg Rate"): "1.60",
          ("Jul", "NZD", "Avg Rate"): "0.80", ("Jul", "USD", "Closing Rate"): "1.41", ("Aug", "USD", "Closing Rate"): "1.52",
          ("Sep", "USD", "Closing Rate"): "1.55", ("Dec", "USD", "Closing Rate"): "1.70", ("Sep", "NZD", "Closing Rate"): "0.83"}


def model_dir(path):
    path.mkdir(parents=True)
    (path / "data").mkdir()
    (path / "model.json").write_text(json.dumps(DOC))
    rows = "".join(f"{m},{c},{f},{v}\n" for (m, c, f), v in VALUES.items())
    (path / "data" / "FX.csv").write_text("Month,Currency,FX Measure,value\n" + rows)
    return path


def cells():
    return [{"Month": m, "Currency": c, "FX Measure": f} for m in ("Q1", "Q2", "FY", "Jul") for c in ("USD", "All Currencies")
            for f in ("Avg Rate", "Closing Rate", "Months", "Spread")]


def calls():
    read = lambda sb=None: ("read_cells", {"cube": "FX", "cells": cells(), **({"sandbox": sb} if sb else {})})  # noqa: E731
    return [
        read(), ("list_functions", {}),
        ("explain_cell", {"cube": "FX", "cell": {"Month": "Q1", "Currency": "USD", "FX Measure": "Avg Rate"}}),
        ("explain_cell", {"cube": "FX", "cell": {"Month": "FY", "Currency": "USD", "FX Measure": "Closing Rate"}}),
        ("create_sandbox", {"name": "s"}),
        ("write_cells", {"sandbox": "sb1", "cube": "FX", "cells": [
            {"cell": {"Month": "Sep", "Currency": "USD", "FX Measure": "Avg Rate"}, "value": "1.70"},
            {"cell": {"Month": "Jul", "Currency": "USD", "FX Measure": "Avg Rate"}, "value": ""},
            {"cell": {"Month": "Dec", "Currency": "USD", "FX Measure": "Closing Rate"}, "value": "1.75"}]}),
        read("sb1"),
        ("save_rule", {"sandbox": "sb1", "cube": "FX", "rule": "rule B for leaves: [Months] = countleaves([Avg Rate])"}),
        ("save_rule", {"sandbox": "sb1", "cube": "FX", "rule": "rule B for totals: [Months] = lastleaf([Avg Rate], 3)"}),
        ("save_rule", {"sandbox": "sb1", "cube": "FX", "rule": "rule B for totals: [Months] = avgleaves(2)"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        read(),
    ]


def test_reference_values(tmp_path):
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    api = Api(model, data)
    got = {(c["cell"]["Month"], c["cell"]["Currency"], c["cell"]["FX Measure"]): c["value"] for c in api.read_cells("FX", cells())["cells"]}
    assert got[("Q1", "USD", "Avg Rate")] == "1.4500" and got[("FY", "USD", "Avg Rate")] == "1.5000"
    assert got[("Q1", "USD", "Months")] == "2.0000" and got[("FY", "All Currencies", "Months")] == "4.0000"
    assert got[("Q1", "USD", "Closing Rate")] == "1.5500" and got[("FY", "USD", "Closing Rate")] == "1.7000"
    assert got[("Q1", "All Currencies", "Closing Rate")] == "2.3800"  # Sep, summed over the currencies
    assert got[("Q2", "USD", "Avg Rate")] == "1.6000" and got[("Jul", "USD", "Avg Rate")] == "1.4000"


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)
