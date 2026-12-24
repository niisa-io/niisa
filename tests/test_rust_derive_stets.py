# SPDX-License-Identifier: AGPL-3.0-only
"""Structure changes in a model whose rules stet take the incremental path (stage plan 8a.5) when
no rule that stets changes (Dec 6: any such rule sent every change through the rebuild, which on
a real sales model calculated every rule again: minutes at full size). Their inputs, held in the
companion cube, move over like any cube's cells. A change to a rule that stets still rebuilds,
since only the rebuild routes inputs to and from the companion. Checked against the reference,
and against a server that always rebuilds (NIISA_REBUILD=1), call by call."""

from __future__ import annotations

import os

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import RustServer, check_parity, same

RULE = 'rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E1", stet, input([Payroll Measure:FTE]) * 2)'
LATER = 'rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E2", stet, input([Payroll Measure:FTE]) * 3)'
AT = {"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1", "Payroll Measure": "FTE"}
EMPLOYEES = ("E1", "E2", "E3", "Team A", "All Employees")


def read(sb=None, **more):
    return ("read_cells", {"cube": "Payroll", "cells": [{**AT, "Employee": e, **more} for e in EMPLOYEES], **({"sandbox": sb} if sb else {})})


def calls():
    return [
        ("create_sandbox", {}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULE}), ("commit_sandbox", {"sandbox": "sb1"}),
        read(),
        # a new dimension, new leaves and a rename beside the rule that stets
        ("create_sandbox", {}),
        ("add_dimension", {"sandbox": "sb2", "dimension": {"name": "Scenario", "elements": ["Base", "Upside"]}}),
        ("write_cells", {"sandbox": "sb2", "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": "E1"}, "value": "4"}]}),
        ("add_elements", {"sandbox": "sb2", "dimension": "Employee", "elements": ["E4"], "under": "Team A"}),
        ("write_cells", {"sandbox": "sb2", "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": "E4"}, "value": "2"}]}),
        read("sb2"), ("diff_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}), read(),
        # the cube with the rule gets a dimension: its inputs and the companion's move to Base
        ("create_sandbox", {}),
        ("restructure_cube", {"sandbox": "sb3", "cube": "Payroll", "steps": [{"add": "Scenario"}]}),
        read("sb3", Scenario="Base"), read("sb3", Scenario="Upside"),
        ("write_cells", {"sandbox": "sb3", "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": "E1", "Scenario": "Upside"}, "value": "7"}]}),
        read("sb3", Scenario="Upside"), ("commit_sandbox", {"sandbox": "sb3"}), read(Scenario="Base"), read(Scenario="Upside"),
        # the rule that stets changes: the rebuild routes the inputs
        ("create_sandbox", {}), ("save_rule", {"sandbox": "sb4", "cube": "Payroll", "rule": LATER}),
        read("sb4", Scenario="Base"), ("commit_sandbox", {"sandbox": "sb4"}), read(Scenario="Base"),
        ("explain_cell", {"cube": "Payroll", "cell": {**AT, "Employee": "E2", "Scenario": "Base"}}),
    ]


def one_element_add():
    """A one-element dimension added to the cube with the rule that stets, and to Payroll's
    readers' cube: every rule's cells keep their values (derived, nothing calculated again)."""
    return [
        ("create_sandbox", {}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULE}), ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {}), ("add_dimension", {"sandbox": "sb2", "dimension": {"name": "Plan", "elements": ["Only"]}}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("create_sandbox", {}), ("write_cells", {"sandbox": "sb3", "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": "E1"}, "value": "5"}]}),
        ("restructure_cube", {"sandbox": "sb3", "cube": "Payroll", "steps": [{"add": "Plan"}]}),
        read("sb3", Plan="Only"), read("sb3"), ("diff_sandbox", {"sandbox": "sb3"}),
        ("write_cells", {"sandbox": "sb3", "cube": "Payroll", "cells": [{"cell": {**AT, "Employee": "E3", "Plan": "Only"}, "value": "6"}]}),
        read("sb3", Plan="Only"), ("commit_sandbox", {"sandbox": "sb3"}), read(Plan="Only"), read(),
        ("explain_cell", {"cube": "Payroll", "cell": {**AT, "Employee": "E3", "Plan": "Only"}}),
        ("create_sandbox", {"revert_version": 3}), read("sb4"), ("commit_sandbox", {"sandbox": "sb4"}), read(),
    ]


def test_matches_the_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_one_element_add_matches_the_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), one_element_add(), guard=False)


def against_rebuild(binary, tmp_path, script):  # noqa: F811
    """Each call to a server on the incremental path and to one that always rebuilds: the same
    answers. Returns the incremental server's derive log."""
    engine = export_dir(model_dir(tmp_path / "m"))
    log = tmp_path / "derive.txt"
    fast = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "0", "NIISA_DERIVE_LOG": "1", "NIISA_CHECK_VIEWS": "1"}, stderr_path=log)
    slow = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "1"})
    try:
        for i, (tool, args) in enumerate(script, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            try:
                same(slow.handle(message), fast.handle(message))
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {args}\n{exc}") from None
    finally:
        fast.close()
        slow.close()
    return [x for x in log.read_text().splitlines() if x.startswith("derive:")]


def test_one_element_add_keeps_every_rule(binary, tmp_path):  # noqa: F811
    lines = against_rebuild(binary, tmp_path, one_element_add())
    assert "derive: 0/2 rules dirty" in lines, lines  # add_dimension, and the add to Payroll
    assert sum(x == "derive: 0/2 rules dirty" for x in lines) >= 2, lines


def test_derived_unless_a_rule_that_stets_changes(binary, tmp_path):  # noqa: F811
    lines = against_rebuild(binary, tmp_path, calls())
    derived = [x for x in lines if "rules dirty" in x]
    rebuilt = [x for x in lines if "stets changes" in x or "inputs under a rule that stets" in x]
    # add_dimension changes no rule: derived, every rule's cells kept. add_elements and
    # restructure_cube give the cube new leaves, which marks the rule that stets changed
    # (dirty_rules); since Dec 9 it is calculated again on the derive while every input its
    # companion holds stays under it (Engine::companions_stay), as does a save_rule that changes
    # it that way. The first save_rule puts inputs under it: they move to the companion, so it
    # rebuilds (every reply above matches the rebuild's).
    assert any(x == "derive: 0/2 rules dirty" for x in derived), lines
    assert sum(x == "derive: 2/2 rules dirty" for x in derived) >= 3, lines
    assert len(rebuilt) >= 1, lines
