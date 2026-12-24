# SPDX-License-Identifier: AGPL-3.0-only
"""Rules whose exact fractions outgrow 128 bits, on the Rust server against the Python reference.

The Rust engine evaluates rules as exact 128-bit fractions and, when a step would overflow,
evaluates the rule again in 50-digit decimal as the reference always does. These rules multiply
three 13-digit inputs (about 10^39 scaled, past 128 bits) before dividing back to a storable
result, so they exercise that fallback; values near the input limit check storage at the edge.
"""

import json
import random

import pytest

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (binary is a fixture)
from test_rust_server import RustServer, py_handle, same
from test_rust_server_writes import body_of

INPUTS = ["A", "B", "C", "D", "E"]
MODEL = {
    "name": "overflow",
    "dimensions": [
        {"name": "Item", "hierarchies": {"Items": ["All Items", *[f"  {x}" for x in INPUTS]],
                                         "Results": ["All Results", "  P", "  S", "  N"]},
         "elements": {"R": {"type": "float"}, "S": {"type": "fixed(6)"}, "N": {"type": "fixed(0)"}}},
        {"name": "Period", "hierarchies": {"Year": ["Year", "  H1", "    Q1", "    Q2", "  H2", "    Q3", "    Q4"]}},
    ],
    "cubes": [{
        "name": "Calc", "dimensions": ["Item", "Period"], "type_dimensions": ["Item"],
        "rules": [
            "rule p at leaf_only: [P] = safe_div([A] * [B] * [C], [D] * [E])",
            "rule r at all_levels: [R] = safe_div([A] * [B], [C] * [D]) * safe_div([E], [A] + 7)",
            "rule s at leaf_only: [S] = safe_div([A], 7) * safe_div([B], 11) * safe_div([C], 13) * safe_div(1, [D] * [E]) * 1000",
            "rule n at leaf_only: [N] = max(safe_div([A] * [B] * [C], [D] * [E] * 3), -safe_div([A] * [B] * [C], [D] * [E] * 7))",
        ],
    }],
}
PERIODS = ["Q1", "Q2", "Q3", "Q4"]


def value(rng, item, small=0.1):
    roll = rng.random()
    if item in "ABC":
        digits = rng.randint(10**13, 10**15)  # 11 to 13 digits before the point
    else:
        digits = rng.randint(10**14, 10**16)
    if roll < small:
        digits = rng.randint(1, 10**5)  # small: the exact path, or (as a divisor) a result too large to store
    sign = "-" if rng.random() < 0.2 else ""
    return f"{sign}{digits // 100}.{digits % 100:02d}"


def model_dir(path, rng):
    (path / "data").mkdir(parents=True)
    (path / "model.json").write_text(json.dumps(MODEL))
    # The starting data must load, so no small divisors there: every rule result is storable.
    rows = ["Item,Period,value"] + [f"{i},{p},{value(rng, i, small=0)}" for i in INPUTS for p in PERIODS]
    (path / "data" / "Calc.csv").write_text("\n".join(rows) + "\n")
    return path


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_overflowing_rules_match_reference(binary, tmp_path, seed):
    rng = random.Random(seed)
    d = model_dir(tmp_path / "m", rng)
    model, data = load_model_dir(d)
    py = mcp_server.Server(Api(model, data))
    rust = RustServer(binary, export_dir(d))
    cells = [{"Item": i, "Period": p} for i in ["P", "R", "S", "N", "All Results"] for p in PERIODS + ["H1", "H2", "Year"]]
    n = 0
    outcomes = set()

    def call(tool, args):
        nonlocal n
        n += 1
        m = {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        expected, got = py_handle(py, m), rust.handle(m)
        try:
            same(body_of(expected), body_of(got))
        except AssertionError as exc:
            raise AssertionError(f"call {n}: {tool} {json.dumps(args)[:400]}\n{exc}") from None
        return body_of(expected)

    try:
        call("read_cells", {"cube": "Calc", "cells": cells})
        for round_ in range(10):
            sb = call("create_sandbox", {})["sandbox"]
            writes = [{"cell": {"Item": i, "Period": p}, "value": value(rng, i)}
                      for i in INPUTS for p in rng.sample(PERIODS, 2)]
            if round_ % 3 == 2:  # values at and past the input limit
                writes[0]["value"] = rng.choice(["9999999999999999.99", "-9999999999999999.99", "10000000000000000.00"])
            refused = "error" in call("write_cells", {"sandbox": sb, "cube": "Calc", "cells": writes})
            outcomes.add(refused)
            body = call("read_cells", {"cube": "Calc", "sandbox": sb, "cells": cells})
            assert any(c["value"] is not None for c in body["cells"])
            call("read_slice", {"cube": "Calc", "sandbox": sb, "rows": {"dimension": "Item", "parent": "All Results"},
                                "columns": {"dimension": "Period", "parent": "Year", "leaves": True}})
            call("explain_cell", {"cube": "Calc", "sandbox": sb, "cell": {"Item": "P", "Period": "Q1"}})
            call("commit_sandbox" if round_ % 2 == 0 else "discard_sandbox", {"sandbox": sb})
            call("read_cells", {"cube": "Calc", "cells": cells})
        assert outcomes == {True, False}, outcomes  # both accepted and refused writes were compared
    finally:
        rust.close()
