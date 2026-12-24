# SPDX-License-Identifier: AGPL-3.0-only
"""A reorder is a label (Dec 9; the user: structure changes that move nothing should cost
nothing): move_element within one parent, with before and no weight, changes no cell, total or
rule value, so like a description it rebuilds nothing. At full size (87M cells) it took 17 to 28 s,
the model compiled again and every cell copied.

Each case runs on two durable servers, one with NIISA_REBUILD=1 (the rebuild, as before), and
every reply must match: the reorder's own, reads in the sandbox and the base (rows in hierarchy
order), describe_model, export, other open sandboxes (they keep the order they branched with
until they refresh), commits, and everything again after a restart. The fast server must make
no engine for the reorder (no derive or build in its log). A model whose rules read lastleaf
(the one place the order reaches values) takes the rebuild."""

from __future__ import annotations

import json
import os

from niisa_ref.export import export_dir
from test_leaf_functions import model_dir as fx_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, hand_built_model_dir, same

RESTART = ("RESTART", {})


def dept_reads(sb=None):
    s = {"sandbox": sb} if sb else {}
    return [
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Department"}, "columns": {"dimension": "Entity"},
                        "filter": {"Account": "EBITDA", "Measure": "Reporting Amt", "Time": "FY", "Scenario": "Actual", "Currency": "All Currencies"},
                        "include_empty": True, "limit": 200, **s}),
        ("describe_model", {**s}),
        ("search_elements", {"dimension": "Department", "query": "o", "limit": 50, **s}),
        *([] if sb else [("export", {"what": "dimension", "name": "Department"})]),  # export reads the base
    ]


def run_both(binary, tmp_path, make_dir, calls):
    """The calls on a fast and a rebuilding durable server, every reply compared; the fast one's
    derive log lines."""
    fast_dir = export_dir(make_dir(tmp_path / "m1"), tmp_path / "fast")
    slow_dir = export_dir(make_dir(tmp_path / "m2"), tmp_path / "slow")
    log = tmp_path / "fast.txt"
    fast_env = {**os.environ, "NIISA_REBUILD": "0", "NIISA_DERIVE_LOG": "1"}
    slow_env = {**os.environ, "NIISA_REBUILD": "1"}
    logs = []

    def start():
        return RustServer(binary, fast_dir, durable=True, env=fast_env, stderr_path=log), RustServer(binary, slow_dir, durable=True, env=slow_env)

    fast, slow = start()
    try:
        for i, (tool, args) in enumerate(calls, start=1):
            if tool == "RESTART":
                fast.close()
                slow.close()
                logs.append(log.read_text())
                fast, slow = start()
                continue
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = slow.handle(message), fast.handle(message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {json.dumps(args)}\n{exc}") from None
            assert not expected["result"].get("isError") or tool == "move_element", (tool, expected)
    finally:
        fast.close()
        slow.close()
    logs.append(log.read_text())
    return "".join(logs)


def reorder(sb, element, parent, before):
    return ("move_element", {"sandbox": sb, "dimension": "Department", "element": element, "from": parent, "to": parent, "before": before})


def test_a_reorder_commits_and_survives_a_restart(binary, tmp_path):
    calls = [("create_sandbox", {}), reorder("sb1", "Corporate", "All Departments", "Sales Dept"), *dept_reads("sb1"), *dept_reads(),
             reorder("sb1", "Corporate", "Back Office", "Ops"), *dept_reads("sb1"),
             ("diff_sandbox", {"sandbox": "sb1"}), ("validate_sandbox", {"sandbox": "sb1"}),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(), RESTART, *dept_reads()]
    log = run_both(binary, tmp_path, hand_built_model_dir, calls)
    # no engine made for a reorder (startup's load aside): neither derived nor rebuilt
    assert "rules dirty" not in log and "phase side" not in log, log


def test_open_sandboxes_keep_their_order_until_they_refresh(binary, tmp_path):
    calls = [("create_sandbox", {}), ("create_sandbox", {}), reorder("sb1", "Corporate", "All Departments", "Sales Dept"),
             ("set_metadata", {"sandbox": "sb2", "dimension": "Department", "element": "Ops", "description": "ops"}),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads("sb2"), *dept_reads(),
             ("refresh_sandbox", {"sandbox": "sb2"}), *dept_reads("sb2"),
             reorder("sb2", "Ops", "All Departments", "Corporate"), *dept_reads("sb2"),
             ("commit_sandbox", {"sandbox": "sb2"}), RESTART, *dept_reads()]
    run_both(binary, tmp_path, hand_built_model_dir, calls)


def test_a_reorder_in_a_sandbox_with_its_own_engine(binary, tmp_path):
    """After an add (the sandbox's own engine) the reorder changes that engine's order; a later
    add rebuilds with it; undo takes it back."""
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Department", "elements": ["New"], "under": "All Departments"}),
             reorder("sb1", "New", "All Departments", "Sales Dept"), *dept_reads("sb1"),
             ("undo_structure", {"sandbox": "sb1"}), *dept_reads("sb1"),
             reorder("sb1", "New", "All Departments", "Ops"),
             ("add_elements", {"sandbox": "sb1", "dimension": "Department", "elements": ["Newer"], "under": "Back Office"}),
             reorder("sb1", "Newer", "Back Office", "Ops"), *dept_reads("sb1"),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(), RESTART, *dept_reads()]
    run_both(binary, tmp_path, hand_built_model_dir, calls)


def test_refused_reorders_answer_alike(binary, tmp_path):
    calls = [("create_sandbox", {}), reorder("sb1", "Corporate", "Front Office", "Sales Dept"),
             reorder("sb1", "Corporate", "All Departments", "Nowhere"),
             ("move_element", {"sandbox": "sb1", "dimension": "Department", "element": "Ops", "from": "All Departments", "to": "All Departments"}),
             *dept_reads("sb1")]
    run_both(binary, tmp_path, hand_built_model_dir, calls)


def test_a_model_reading_lastleaf_rebuilds(binary, tmp_path):
    """lastleaf reads the last month under a quarter: the order reaches values, so a reorder
    there is no label (the fast server derives or rebuilds)."""
    cells = [{"Month": m, "Currency": c, "FX Measure": f} for m in ("Q1", "Q2", "FY") for c in ("USD", "All Currencies")
             for f in ("Avg Rate", "Closing Rate", "Months", "Spread")]
    calls = [("create_sandbox", {}),
             ("move_element", {"sandbox": "sb1", "dimension": "Month", "element": "Sep", "from": "Q1", "to": "Q1", "before": "Jul"}),
             ("read_cells", {"sandbox": "sb1", "cube": "FX", "cells": cells}),
             ("commit_sandbox", {"sandbox": "sb1"}), ("read_cells", {"cube": "FX", "cells": cells}), RESTART,
             ("read_cells", {"cube": "FX", "cells": cells})]
    log = run_both(binary, tmp_path, fx_model_dir, calls)
    assert "rules dirty" in log or "phase side" in log, log
