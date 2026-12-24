# SPDX-License-Identifier: AGPL-3.0-only
"""Weight tables (model.rs): reading a total at every leaf of a dimension must not keep a
table per leaf. Each table is as long as the dimension, so the scale test's half-size build
held 0.5 GB of them for 10,000 customers (Nov 27). Leaves' tables are built on the spot and
dropped; totals' stay cached, up to a cap."""

from __future__ import annotations

import json
import subprocess

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_ui_4c import post

N = 2000


def test_reading_at_every_leaf_keeps_no_table_per_leaf(binary, tmp_path):  # noqa: F811
    path = tmp_path / "wide"
    path.mkdir()
    customers = [f"C{i:04d}" for i in range(N)]
    (path / "model.json").write_text(json.dumps({
        "format": 1, "name": "wide",
        "dimensions": [{"name": "Customer", "hierarchies": {"All": ["All Customers"] + [f"  {c}" for c in customers]}},
                       {"name": "Month", "hierarchies": {"Year": ["Year", "  Jan", "  Feb"]}}],
        "cubes": [{"name": "Sales", "dimensions": ["Customer", "Month"]}]}))
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        call = lambda tool, **a: post(base, {"tool": tool, "arguments": a}, token)[1]

        def customer_bytes():
            r = call("memory_info", model="wide")
            assert r["ok"], r
            return next(d for d in r["result"]["dimensions"] if d["dimension"] == "Customer")["structure"]["bytes"]

        before = customer_bytes()
        # every customer at the Year total: a total read per leaf
        for i in range(0, N, 500):
            r = call("read_cells", cube="Sales", cells=[{"Customer": c, "Month": "Year"} for c in customers[i:i + 500]])
            assert r["ok"], r
        grown = customer_bytes() - before
        # a table per leaf would be N * N * 5 bytes = 20 MB
        assert grown < 1_000_000, grown
    finally:
        proc.terminate()
        proc.wait(timeout=10)
