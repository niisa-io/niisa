# SPDX-License-Identifier: AGPL-3.0-only
"""The rule-area report (docs/cube-restructure.md, Dec 5): a leaf that becomes a total, or a total
that becomes a leaf, moves rules' areas without a word of their text changing: a rule for leaves
now calculates the new leaves and no longer the new total, and the reverse. add_elements and
move_element list each rule and element whose area changed (rules_area_changed), with the cells
it covers at the element before and after; additions and moves among totals list nothing. A rule
that would now calculate cells holding inputs is refused, as for a new rule. The Rust server
answers as the reference does."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity

CELL = {"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1"}


def rule(sandbox, text):
    return ("save_rule", {"sandbox": sandbox, "cube": "Payroll", "rule": text})


def move(sandbox, element, **a):
    return ("move_element", {"sandbox": sandbox, "dimension": "Employee", "element": element, **a})


def add(sandbox, name, **a):
    return ("add_elements", {"sandbox": sandbox, "dimension": "Employee", "elements": [name], **a})


def read(sandbox, *employees, measure="Gross Salary"):
    cells = [dict(CELL, Employee=e, **{"Payroll Measure": measure}) for e in employees]
    return ("read_cells", {"cube": "Payroll", "cells": cells, **({"sandbox": sandbox} if sandbox else {})})


def calls():
    return [
        ("create_sandbox", {"name": "rules"}),                                                   # 0: sb1
        rule("sb1", "rule e3 for leaves: [Employee:E3, Gross Salary] = 5"),                     # names a leaf
        rule("sb1", "rule teamb for totals: [Employee:Team B, FTE] = 9"),                       # a total, totals only
        rule("sb1", "rule e2 for all: [Employee:E2, Gross Salary] = 1"),                        # a leaf, all levels
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {"name": "grow"}),                                                    # 5: sb2
        add("sb2", "E8", under="Team B"),                                                        # 6 under a total: nothing listed
        add("sb2", "E7", under="E3", move_to="E7"),                                              # 7 E3 a total: gross, e3
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("create_sandbox", {"name": "remodel"}),                                                 # 9: sb3
        move("sb3", "E2", **{"from": "Team A"}, to="E7", clear=True),                            # 10 E7 a total: gross, e3 (E2 now under E3)
        move("sb3", "E1", **{"from": "Team A"}, keep_value=True),                                # 11 Team A a leaf: gross
        move("sb3", "E1", to="E8"),                                                              # 12 E8 a leaf with no inputs: gross
        move("sb3", "E3", **{"from": "Team B"}, to="All Employees"),                             # 13 among totals: nothing listed
        read("sb3", "E2", "E3", "E7", "Team A"), read("sb3", "Team A", measure="FTE"),          # 14, 15
        ("diff_sandbox", {"sandbox": "sb3"}),
        ("commit_sandbox", {"sandbox": "sb3"}),                                                  # 17
        ("create_sandbox", {"name": "refused"}),                                                 # 18: sb4
        move("sb4", "E1", **{"from": "E8"}, to="Team A"),                                        # 19 Team A holds inputs: refused
        move("sb4", "E1", **{"from": "E8"}, to="Team A", clear=True),                              # 20 E8 a leaf again, Team A a total
        ("describe_model", {"dimension": "Employee"}),
    ]


ERRORS = [19]


def run_reference(path):
    return run_reference_calls(path, calls())


def run_reference_calls(path, script):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(path)
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(script):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((tool, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    return out


def areas(answer):
    return [(a["rule"], a["element"], a["cells_before"], a["cells_after"]) for a in answer.get("rules_area_changed", [])]


def test_reference_answers(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == ERRORS, [(i, out[i][0], out[i][2].get("problem")) for i in errors]
    # Payroll: Version 3 x Month 3 leaves x Cost Centre 2 = 18 cells at an employee for a rule on one measure.
    assert "rules_area_changed" not in out[6][2]
    assert areas(out[7][2]) == [("gross", "E3", 18, 0), ("gross", "E7", 0, 18), ("e3", "E3", 18, 0), ("e3", "E7", 0, 18)]
    assert "The area of 2 rules changed with it" in out[7][2]["note"]
    assert areas(out[10][2]) == [("gross", "E7", 18, 0), ("e3", "E7", 18, 0), ("e3", "E2", 0, 18)]
    assert areas(out[11][2]) == [("gross", "Team A", 0, 18)]
    assert "The area of 1 rule changed with it" in out[11][2]["note"]
    assert out[11][2]["values_kept"] == 1 and out[11][2]["values_left_to_rules"] == 1
    assert areas(out[12][2]) == [("gross", "E8", 18, 0)]
    assert "rules_area_changed" not in out[13][2]
    assert "holds 1 input" in out[19][2]["problem"] and "rules_area_changed" not in out[19][2]
    assert areas(out[20][2]) == [("gross", "Team A", 18, 0), ("gross", "E8", 0, 18)]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def deleted_calls():
    return [
        ("create_sandbox", {"name": "drop"}),                                                    # 0: sb1
        ("delete_cube", {"sandbox": "sb1", "cube": "Copy"}),                                     # 1 its rule covers Employee
        add("sb1", "E9", under="E2"),                                                            # 2 in the sandbox: Copy not listed
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {"name": "again"}),                                                   # 4: sb2
        add("sb2", "E8", under="E3"),                                                            # 5 committed: Copy not listed
    ]


def test_a_deleted_cube_is_not_reported(binary, tmp_path):  # noqa: F811
    """A deleted cube keeps its rules and id, but no name reaches it: its rules are not listed,
    in the sandbox that deleted it or after the commit."""
    from test_rust_delete_objects_8b import model_dir as copy_model_dir
    out = run_reference_calls(copy_model_dir(tmp_path / "ref"), deleted_calls())
    assert not [i for i, (_, e, _) in enumerate(out) if e], out
    for i in (2, 5):
        assert {a["cube"] for a in out[i][2]["rules_area_changed"]} == {"Payroll"}, out[i][2]
    check_parity(binary, copy_model_dir(tmp_path / "m"), deleted_calls(), guard=False)
