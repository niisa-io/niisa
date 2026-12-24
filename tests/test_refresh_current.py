# SPDX-License-Identifier: AGPL-3.0-only
"""A refresh of a sandbox that is already current (Dec 8, from the second agent trial: such a
refresh replayed about 1M writes for 6 to 9 s and changed nothing). It answers at once, and
what follows is what the replay gives: the same answers with NIISA_REFRESH_REPLAY=1, which
replays anyway, and the same answers from the reference. A refresh after a commit still
replays (conflicts found, base changes applied)."""

from __future__ import annotations

import json
import os

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, check_parity, export_dir, hand_built_model_dir, same

CELL = {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt", "Time": "Jan"}
FILTER = {k: v for k, v in CELL.items() if k not in ("Account", "Time")}


def reads(sb):
    return [
        ("read_slice", {"sandbox": sb, "cube": "Finance", "rows": {"dimension": "Account", "parent": "Revenue"},
                        "columns": {"dimension": "Time", "parent": "FY"}, "filter": FILTER}),
        ("read_slice", {"sandbox": sb, "cube": "Finance", "rows": {"dimension": "Department", "parent": "All Departments"},
                        "filter": {k: v for k, v in CELL.items() if k != "Department"}}),
        ("diff_sandbox", {"sandbox": sb}),
        ("validate_sandbox", {"sandbox": sb}),
        ("describe_model", {"sandbox": sb, "dimension": "Department"}),
    ]


def calls():
    out = [
        ("create_sandbox", {}),
        ("refresh_sandbox", {"sandbox": "sb1"}),  # empty and current
        ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": CELL, "value": 777},
                                                                         {"cell": {**CELL, "Time": "Feb"}, "value": 12.5}]}),
        ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": {**CELL, "Department": "All Departments", "Time": "Feb", "Account": "Sales"},
                                                                         "value": 900}], "spread": "equal"}),  # a spread onto a total
        ("save_rule", {"sandbox": "sb1", "cube": "Finance", "rule": "rule x at leaf_only: [Reporting Amt] = [Local Amt] * 2"}),
        ("add_elements", {"sandbox": "sb1", "dimension": "Department", "elements": ["Research"], "under": "All Departments"}),
        ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": {**CELL, "Department": "Research"}, "value": 31}]}),
        *reads("sb1"),
        ("refresh_sandbox", {"sandbox": "sb1"}),  # current, with writes, a spread, a rule and a new element
        *reads("sb1"),
        ("refresh_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {}),
        ("write_cells", {"sandbox": "sb2", "cube": "Finance", "cells": [{"cell": CELL, "value": 5}, {"cell": {**CELL, "Entity": "NZ01", "Currency": "NZD"}, "value": 6}]}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("refresh_sandbox", {"sandbox": "sb2"}),  # behind: replays, one conflict, base changes applied
        *reads("sb2"),
        ("refresh_sandbox", {"sandbox": "sb2"}),  # current again
        *reads("sb2"),
        ("commit_sandbox", {"sandbox": "sb2", "keep_mine": True}),  # it replaces sb1's cell (the overwrite warning)
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "parent": "Revenue"}, "columns": {"dimension": "Time", "parent": "FY"},
                        "filter": FILTER}),
    ]
    return out


def answers(binary, d, env):
    server = RustServer(binary, export_dir(d), env=dict(os.environ, **env))
    try:
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        return [server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}})
                for i, (t, a) in enumerate(calls(), start=1)]
    finally:
        server.close()


def test_a_current_refresh_answers_as_the_replay_does(binary, tmp_path):
    d = hand_built_model_dir(tmp_path / "m")
    quick, replayed = answers(binary, d, {}), answers(binary, d, {"NIISA_REFRESH_REPLAY": "1"})
    for (tool, args), a, b in zip(calls(), quick, replayed):
        try:
            same(a, b)
        except AssertionError as exc:
            raise AssertionError(f"{tool} {json.dumps(args)}\n{exc}") from None
    bodies = [json.loads(r["result"]["content"][0]["text"]) for r in quick]
    assert not any(r["result"]["isError"] for r in quick), [b for r, b in zip(quick, bodies) if r["result"]["isError"]]
    refreshes = [b for (t, _), b in zip(calls(), bodies) if t == "refresh_sandbox"]
    assert [r["base_changes_applied"] > 0 for r in refreshes] == [False, False, False, True, False]
    assert [r["conflicts_count"] for r in refreshes] == [0, 0, 0, 1, 0]


def test_the_reference_agrees(binary, tmp_path):
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), calls(), guard=False)
