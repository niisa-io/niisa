# SPDX-License-Identifier: AGPL-3.0-only
"""The command line opens a model as the server does (Dec 1): `niisa dump --rules` left out every
cell of a rule reading a text (attr(...), a text cell), because its engine was built without the
text cells rules look up; niisa-sales' allocations were missing from it."""

from __future__ import annotations

import csv

from test_rules_4b3a import model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import run
from test_rust_server import RustServer


def test_dump_with_rules_has_the_cells_of_rules_reading_text(binary, tmp_path):  # noqa: F811
    d = model_dir(tmp_path / "m")
    run(binary, "compile", d, "--out", d / "engine")
    out = tmp_path / "fin.csv"
    run(binary, "dump", d / "engine", "Fin", out, "--rules")
    rows = {(r["Entity"], r["Measure"]): r["value"] for r in csv.DictReader(open(out))}
    s = RustServer(binary, d / "engine")
    cells = [{"Entity": e, "Measure": m} for e in ("E1", "E2", "E3", "E4", "E5") for m in ("Sales EUR", "Rate Out", "Flag")]
    r = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_cells", "arguments": {"cube": "Fin", "cells": cells}}})
    s.close()
    import json
    served = {(c["cell"]["Entity"], c["cell"]["Measure"]): c["value"] for c in json.loads(r["result"]["content"][0]["text"])["cells"]}
    assert served[("E2", "Sales EUR")] and served[("E1", "Rate Out")], served  # the rules read their texts
    for k, v in served.items():
        assert rows.get(k) == v, (k, rows.get(k), v)
