# SPDX-License-Identifier: AGPL-3.0-only
"""Many conflicting cells (the multi-agent trial, Dec 4): two agents spread over one channel, and a
refresh answered with all 334,893 cells both changed, 58 MB. refresh_sandbox now names at most
REFRESH_CONFLICTS_SHOWN cells and counts them all (conflicts_count, conflicts_by_cube);
diff_sandbox names at most limit conflicts and changes, and counts them; a refused commit counts
every conflict. The Rust server against the reference."""

from __future__ import annotations

import json

from niisa_ref import mcp_server
from niisa_ref.api import REFRESH_CONFLICTS_SHOWN, Api
from niisa_ref.data import load_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

BASE = {"Entity": "AU01", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
CELLS = [{**BASE, "Account": a, "Department": d, "Time": t}  # 24, more than are shown
         for a in ("Sales", "Services", "Materials", "Salaries") for d in ("Sales Dept", "Ops", "Corporate") for t in ("Jan", "Feb")]


def write(sandbox, value):
    return ("write_cells", {"sandbox": sandbox, "cube": "Finance", "cells": [{"cell": c, "value": value} for c in CELLS]})


def calls():
    return [("create_sandbox", {"name": "a"}), ("create_sandbox", {"name": "b"}), ("create_sandbox", {"name": "c"}),
            write("a", 5), write("b", 6), write("c", 7),
            ("commit_sandbox", {"sandbox": "a"}),
            ("diff_sandbox", {"sandbox": "b", "limit": 3}),
            ("refresh_sandbox", {"sandbox": "b"}),
            ("diff_sandbox", {"sandbox": "b"}),
            ("commit_sandbox", {"sandbox": "c"}),  # refused: every conflict counted, five named
            ("commit_sandbox", {"sandbox": "b"}),  # refused: its refresh found it replaces a's cells (the overwrite warning)
            ("commit_sandbox", {"sandbox": "b", "keep_mine": True})]


def test_many_conflicts_are_counted_and_few_named(binary, tmp_path):
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), calls(), guard=False)


def test_the_reference_counts_what_it_does_not_name(tmp_path):
    model, data = load_model_dir(hand_built_model_dir(tmp_path / "m"))
    s = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(calls()):
        r = s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
        out.append((r.get("isError"), json.loads(r["content"][0]["text"])))
    assert not any(e for e, _ in out[:10]), [x for x in out if x[0]]
    diff, refresh, after = out[7][1], out[8][1], out[9][1]
    assert diff["conflicts_count"] == 24 and len(diff["conflicts"]) == 3 and diff["changed_inputs"] == 24 and len(diff["changes"]) == 3
    assert refresh["conflicts_count"] == 24 and len(refresh["conflicts"]) == REFRESH_CONFLICTS_SHOWN == 20
    assert refresh["conflicts_by_cube"] == {"Finance": 24} and "24 cells conflict; the first 20" in refresh["note"]
    assert after["conflicts_count"] == 0 and after["conflicts"] == []
    refused, text = out[10]
    assert refused and "(and 19 more)" in text["problem"]
    assert out[11][0] and "24 cells changed by version 1 (sandbox sb1)" in out[11][1]["problem"], out[11]
    assert out[12][0] is False or out[12][0] is None
