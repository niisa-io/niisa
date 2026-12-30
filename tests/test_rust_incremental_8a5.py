# SPDX-License-Identifier: AGPL-3.0-only
"""The incremental path for structure changes (stage plan 8a.5) against the rebuild path: the
random sessions of 8a.3 (rules and labels), 8a.4 (additions) and 8a.4b (whole documents) sent
to two Rust servers, one with NIISA_REBUILD=1, must get the same response to every call. The
incremental server logs what it kept (NIISA_DERIVE_LOG=1), so the test also checks that it took
the incremental path, sometimes keeping some rules' cells and calculating others. It also
checks every view of each derived engine against a fresh fill (NIISA_CHECK_VIEWS=1), since
views taken over from the old engine (8a.5e) are rarely read on models this small."""

from __future__ import annotations

import os
import random
import re

import pytest

import test_rust_apply_document_8a4b as docs
import test_rust_rules_8a3 as rules
import test_rust_structure_8a4 as additions
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, same

SESSIONS = [(rules, 1), (rules, 2), (rules, 3), (rules, 4), (rules, 5), (rules, 6),
            (additions, 1), (additions, 2), (docs, 1), (docs, 2)]


def calls_of(module, d, seed):
    out = module.random_calls(d, random.Random(seed), 160 if module is docs else 250)
    return out if isinstance(out, list) else out.calls


def run_both(binary, tmp_path, calls):
    engine = export_dir(rules.model_dir(tmp_path))
    log = tmp_path / "derive.txt"
    fast = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "0", "NIISA_DERIVE_LOG": "1", "NIISA_CHECK_VIEWS": "1"}, stderr_path=log)
    slow = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "1"})
    try:
        for i, (tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            try:
                same(slow.handle(message), fast.handle(message))
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {args}\n{exc}") from None
    finally:
        fast.close()
        slow.close()
    return [line for line in log.read_text().splitlines() if line.startswith("derive:")]


@pytest.mark.parametrize("module,seed", SESSIONS, ids=[f"{m.__name__.split('_', 2)[-1]}-{s}" for m, s in SESSIONS])
def test_incremental_matches_rebuild(binary, tmp_path, module, seed):
    d = rules.model_dir(tmp_path / "gen")
    derived = [x for x in run_both(binary, tmp_path, calls_of(module, d, seed)) if "rules dirty" in x]
    assert len(derived) >= 10, derived


def test_incremental_keeps_and_recalculates(binary, tmp_path):
    """Across the rule sessions, some changes keep every rule's cells, some recalculate some."""
    counts = {"none": 0, "some": 0, "all": 0}
    reused = {"none": 0, "some": 0}
    for seed in (1, 2, 3):
        d = rules.model_dir(tmp_path / f"gen{seed}")
        (tmp_path / f"run{seed}").mkdir()
        for line in run_both(binary, tmp_path / f"run{seed}", calls_of(rules, d, seed)):
            if m := re.match(r"derive: (\d+) views reused", line):
                reused["none" if m.group(1) == "0" else "some"] += 1
                continue
            m = re.match(r"derive: (\d+)/(\d+) rules dirty", line)
            if not m:
                continue  # the other derive lines (a delete's or a put back's path, say)
            dirty, n = int(m.group(1)), int(m.group(2))
            counts["none" if dirty == 0 else "all" if dirty == n else "some"] += 1
    assert counts["none"] >= 5 and counts["some"] >= 5, counts
    # Views are taken over from the old engine where nothing they sum changed, and filled
    # again elsewhere (8a.5e); the parity checks above show either way gives the same answers.
    assert reused["none"] >= 3 and reused["some"] >= 3, reused


def test_an_undo_that_drops_cells_recalculates_what_reads_them(binary, tmp_path):
    """Headcount written to a department the sandbox added feeds alloc_overhead through the
    All Departments total; taking the department back must recalculate the allocation."""
    from test_rust_rules_8a3 import cells, read
    from test_rust_server import check_parity
    hc = {**cells("Headcount", "Local Amt")[0], "Department": "Temp Dept"}
    calls = [("create_sandbox", {}), read("sb1", "Allocated Overhead", Department="Sales Dept"),
             ("add_elements", {"sandbox": "sb1", "dimension": "Department", "elements": ["Temp Dept"], "under": "All Departments"}),
             ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": hc, "value": "40"}]}),
             read("sb1", "Allocated Overhead", Department="Sales Dept"),
             ("undo_structure", {"sandbox": "sb1"}), read("sb1", "Allocated Overhead", Department="Sales Dept"),
             read("sb1", "Allocated Overhead", Department="Ops"), ("commit_sandbox", {"sandbox": "sb1"}),
             read(None, "Allocated Overhead", Department="Sales Dept")]
    check_parity(binary, rules.model_dir(tmp_path), calls, guard=False)
