# SPDX-License-Identifier: AGPL-3.0-only
"""A delete of a leaf that holds data, fast (the user, Dec 25, option 1): its stored inputs and
text cells are cleared through the write path (empty, not zero), then the element, now empty, is
deleted as an empty delete is, on the derive. Before, such a delete rebuilt the sandbox's engine
from every cell (14 s at 1M elements).

Each session runs on two durable Rust servers, one with NIISA_REBUILD=1 (every change a rebuild,
as before), and every reply must be the same: reads in the sandbox and the base, diff_sandbox,
validate, explain_cell, history, the commit, a restart, an undo and a revert that puts the
element back. The fast one's log shows the delete took the derive."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_fast_structure import reads
from test_rust_rename_label import RESTART, run_both
from test_rust_server import hand_built_model_dir

AT = {"Entity": "AU01", "Account": "Salaries", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}


def model_dir(path, allocation=False):
    """The hand-built model with attributes and text, without its subsets (some name the
    elements deleted here, and a delete is refused while anything names it), and without the
    overhead allocation, which reads Department totals (a delete there then rebuilds), unless
    `allocation`."""
    d = hand_built_model_dir(path, attributes=True, text=True)
    doc = json.loads((d / "model.json").read_text())
    for dim in doc["dimensions"]:
        dim.pop("subsets", None)
    if not allocation:
        for cube in doc["cubes"]:
            cube["rules"] = [r for r in cube.get("rules", []) if "alloc_overhead" not in json.dumps(r)]
    (d / "model.json").write_text(json.dumps(doc))
    return d


def write(sb, dept, value, **more):
    return ("write_cells", {"sandbox": sb, "cube": "Finance", "cells": [{"cell": {**AT, "Department": dept, **more}, "value": value}]})


def looks(sb=None):
    s = {"sandbox": sb} if sb else {}
    total = {**AT, "Department": "All Departments"}
    return [*reads(sb),
            ("read_cells", {"cube": "Finance", "cells": [total, {**total, "Department": "Back Office"}, {**total, "Measure": "Reporting Amt"}], **s}),
            ("explain_cell", {"cube": "Finance", "cell": total, **s}),
            ("describe_model", {**s})]


def test_a_delete_of_a_leaf_holding_data_matches_the_rebuild(binary, tmp_path):
    calls = [("create_sandbox", {"name": "add"}), ("add_elements", {"sandbox": "add", "dimension": "Department", "elements": ["Legal"], "under": "Back Office"}),
             ("commit_sandbox", {"sandbox": "add"}),
             ("create_sandbox", {"name": "load"}), write("load", "Ops", "1000"), write("load", "Ops", "250", Time="Feb"), write("load", "Corporate", "40"), write("load", "Legal", "9"),
             ("commit_sandbox", {"sandbox": "load"}), *looks(),
             # a sandbox: the delete clears Ops' cells first, then deletes it
             ("create_sandbox", {"name": "del"}), ("delete_element", {"sandbox": "del", "dimension": "Department", "element": "Ops"}),
             *looks("del"), ("diff_sandbox", {"sandbox": "del"}), ("validate_sandbox", {"sandbox": "del"}),
             write("del", "Corporate", "55"), *looks("del"),
             ("commit_sandbox", {"sandbox": "del"}), *looks(),
             ("explain_cell", {"cube": "Finance", "cell": {**AT, "Department": "Corporate"}}),
             RESTART, *looks(),
             # a delete taken back, then made again and discarded
             ("create_sandbox", {"name": "undo"}), ("delete_element", {"sandbox": "undo", "dimension": "Department", "element": "Legal"}), *looks("undo"),
             ("undo_structure", {"sandbox": "undo"}), *looks("undo"),
             ("delete_element", {"sandbox": "undo", "dimension": "Department", "element": "Legal"}), *looks("undo"),
             ("discard_sandbox", {"sandbox": "undo"}), *looks(),
             # the first delete reverted: Ops and its values back
             ("create_sandbox", {"name": "back", "revert_version": 3}), *looks("back"), ("diff_sandbox", {"sandbox": "back"}),
             ("validate_sandbox", {"sandbox": "back"}), ("commit_sandbox", {"sandbox": "back"}), *looks(),
             RESTART, *looks()]
    log = run_both(binary, tmp_path, model_dir, calls)
    keep = [x for x in log.splitlines() if "derive: delete" in x or "rules dirty" in x]
    # Ops and the first Legal cleared first, then derived (not rebuilt); the delete after
    # the undo rebuilds, as before (the sandbox has an engine of its own by then)
    assert sum("write path first" in x for x in keep) == 2, keep
    assert sum(" rebuilds:" in x for x in keep) == 1, keep
    for i, x in enumerate(keep):
        if "write path first" in x:
            assert "rules dirty" in keep[i + 1], keep
    # Ops put back empty on the derive path, its values then written (Dec 26)
    assert "put back: 12 values written through the write path" in log, log


def test_an_entity_with_attribute_values_and_data(binary, tmp_path):
    """An entity holding data and text attribute values: both cleared, then deleted."""
    calls = [("create_sandbox", {"name": "load"}),
             ("write_cells", {"sandbox": "load", "cube": "Finance", "cells": [{"cell": {**AT, "Entity": "NZ01", "Department": "Ops"}, "value": "77"}]}),
             ("commit_sandbox", {"sandbox": "load"}),
             ("create_sandbox", {"name": "del"}), ("delete_element", {"sandbox": "del", "dimension": "Entity", "element": "NZ01"}), *looks("del"),
             ("diff_sandbox", {"sandbox": "del"}), ("commit_sandbox", {"sandbox": "del"}), *looks(), RESTART, *looks(),
             ("create_sandbox", {"name": "back", "revert_version": 2}), ("diff_sandbox", {"sandbox": "back"}), ("commit_sandbox", {"sandbox": "back"}), *looks(),
             RESTART, *looks()]
    log = run_both(binary, tmp_path, model_dir, calls)
    assert "cells cleared through the write path first" in log, log
    assert "values written through the write path" in log, log


def test_a_delete_under_totals_a_rule_reads_rebuilds(binary, tmp_path):
    """The overhead allocation reads Department totals: deleting a department holding data
    would have the derive work it out again cell by cell (on the user's sales model 101 s where
    the rebuild takes 30 s), so the delete rebuilds, with nothing cleared first."""
    calls = [("create_sandbox", {"name": "add"}), ("add_elements", {"sandbox": "add", "dimension": "Department", "elements": ["Legal"], "under": "Back Office"}),
             ("commit_sandbox", {"sandbox": "add"}),
             ("create_sandbox", {"name": "load"}), write("load", "Ops", "1000"), ("commit_sandbox", {"sandbox": "load"}),
             ("create_sandbox", {"name": "del"}), ("delete_element", {"sandbox": "del", "dimension": "Department", "element": "Ops"}),
             *looks("del"), ("diff_sandbox", {"sandbox": "del"}), ("commit_sandbox", {"sandbox": "del"}), *looks(),
             ("create_sandbox", {"name": "back", "revert_version": 3}), *looks("back"), ("diff_sandbox", {"sandbox": "back"}),
             ("commit_sandbox", {"sandbox": "back"}), *looks()]
    log = run_both(binary, tmp_path, lambda p: model_dir(p, allocation=True), calls)
    assert "would be calculated again" in log and "write path first" not in log, log
    # and its put back rebuilds too
    assert "put back rebuilds, rule" in log and "written through the write path" not in log, log
