# SPDX-License-Identifier: AGPL-3.0-only
"""An element rename is a label (Dec 10; the user: structure changes that touch nothing else
should cost nothing): the element keeps its id, so no cell, total or rule value changes, and the
sandbox takes it without a rebuild, the commit without a new engine. At full size (87M cells) a
rename took 18 to 29 s and its commit 22 to 25 s, the model compiled again and every cell copied.

A rename still takes the rebuild where a name is read as a value: a rule looks an element of the
dimension up by a text or a number's digits, a rule or a subset names the element (its text is
rewritten), or a link cube has the dimension.

Each case runs on two durable servers, one with NIISA_REBUILD=1 (the rebuild, as before), and
every reply must match: the rename's own, reads in the sandbox and the base, describe_model,
search, explain_cell, export, diff_sandbox, other open sandboxes (they keep the names they
branched with until they refresh), undo, commits, and everything again after a restart. The fast
server must make no engine for a rename taken as a label (no derive or build in its log)."""

from __future__ import annotations

import json
import os

from niisa_ref.export import export_dir
from test_rules_4b3a import DATA as FX_DATA, doc as fx_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, hand_built_model_dir, same

RESTART = ("RESTART", {})
os.environ.setdefault("NIISA_CHECK_RENAME_FILTER", "1")  # every rule rewritten and compared with the filter


def run_both(binary, tmp_path, make_dir, calls):
    """The calls on a fast and a rebuilding durable server, every reply compared (refusals too:
    a read by an old name); the fast one's derive log lines."""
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
            assert not expected["result"].get("isError") or tool in ("read_cells", "explain_cell"), (tool, expected)
    finally:
        fast.close()
        slow.close()
    logs.append(log.read_text())
    return "".join(logs)


def plain_dir(path):
    """The hand-built model without its random subsets (some name the elements renamed here)."""
    d = hand_built_model_dir(path)
    doc = json.loads((d / "model.json").read_text())
    for dim in doc["dimensions"]:
        dim.pop("subsets", None)
    (d / "model.json").write_text(json.dumps(doc))
    return d


def rename(sb, element, to, dim="Department"):
    return ("rename", {"sandbox": sb, "kind": "element", "dimension": dim, "from": element, "to": to})


def dept_reads(sb=None, *names):
    s = {"sandbox": sb} if sb else {}
    flt = {"Account": "EBITDA", "Measure": "Reporting Amt", "Time": "FY", "Scenario": "Actual", "Currency": "All Currencies"}
    out = [
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Department"}, "columns": {"dimension": "Entity"},
                        "filter": flt, "include_empty": True, "limit": 200, **s}),
        ("read_slice", {"cube": "Finance", "rows": {"dimension": "Department", "hierarchy": "Function"}, "columns": {"dimension": "Account"},
                        "filter": {"Entity": "Group", "Measure": "Reporting Amt", "Time": "FY", "Scenario": "Actual", "Currency": "All Currencies"},
                        "include_empty": True, "limit": 200, **s}),
        ("describe_model", {**s}),
        ("search_elements", {"dimension": "Department", "query": "o", "limit": 50, **s}),
        *([] if sb else [("export", {"what": "dimension", "name": "Department"})]),  # export reads the base
    ]
    for n in names:  # by name: the new one answers, the old one is refused alike
        cell = {**flt, "Entity": "Group", "Department": n}
        out += [("read_cells", {"cube": "Finance", "cells": [cell], **s}),
                ("explain_cell", {"cube": "Finance", "cell": {**cell, "Account": "Allocated Overhead", "Time": "Jan", "Entity": "AU01"}, **s})]
    return out


def no_engine(log):
    assert "rules dirty" not in log and "phase side" not in log, log


def test_a_rename_commits_and_survives_a_restart(binary, tmp_path):
    calls = [("create_sandbox", {}), rename("sb1", "Ops", "Operations"), *dept_reads("sb1", "Operations", "Ops"), *dept_reads(None, "Ops"),
             rename("sb1", "Back Office", "Support"), *dept_reads("sb1", "Support"),
             ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": {"Entity": "AU01", "Account": "Salaries", "Department": "Operations", "Time": "Jan",
                                                                                       "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}, "value": "1234"}]}),
             *dept_reads("sb1", "Operations"),
             ("diff_sandbox", {"sandbox": "sb1"}), ("validate_sandbox", {"sandbox": "sb1"}),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(None, "Operations", "Ops", "Support"), RESTART, *dept_reads(None, "Operations", "Support")]
    no_engine(run_both(binary, tmp_path, plain_dir, calls))


def test_rename_back_and_again_and_undo(binary, tmp_path):
    calls = [("create_sandbox", {}), rename("sb1", "Ops", "Operations"), rename("sb1", "Operations", "Ops"), *dept_reads("sb1", "Ops"),
             rename("sb1", "Ops", "OPS2"), rename("sb1", "Sales Dept", "Selling"), *dept_reads("sb1", "OPS2", "Selling"),
             ("undo_structure", {"sandbox": "sb1"}), *dept_reads("sb1", "Sales Dept", "Selling"),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(None, "OPS2"), RESTART, *dept_reads(None, "OPS2")]
    run_both(binary, tmp_path, plain_dir, calls)


def test_open_sandboxes_keep_their_names_until_they_refresh(binary, tmp_path):
    w = {"Entity": "NZ01", "Account": "Sales", "Department": "Ops", "Time": "Feb", "Scenario": "Actual", "Currency": "NZD", "Measure": "Local Amt"}
    calls = [("create_sandbox", {}), ("create_sandbox", {}), rename("sb1", "Ops", "Operations"),
             ("write_cells", {"sandbox": "sb2", "cube": "Finance", "cells": [{"cell": w, "value": "77"}]}),
             ("set_metadata", {"sandbox": "sb2", "dimension": "Department", "element": "Ops", "description": "ops"}),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads("sb2", "Ops", "Operations"), *dept_reads(None, "Operations"),
             ("refresh_sandbox", {"sandbox": "sb2"}), *dept_reads("sb2", "Ops", "Operations"),
             rename("sb2", "Operations", "Ops Again"), *dept_reads("sb2", "Ops Again"),
             ("commit_sandbox", {"sandbox": "sb2"}), RESTART, *dept_reads(None, "Ops Again")]
    run_both(binary, tmp_path, plain_dir, calls)


def test_a_rename_in_a_sandbox_with_its_own_engine(binary, tmp_path):
    """After an add (the sandbox's own engine) the rename changes that engine's names; a later
    add rebuilds with it; undo takes it back."""
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Department", "elements": ["New"], "under": "All Departments"}),
             rename("sb1", "New", "Newer"), rename("sb1", "Ops", "Operations"), *dept_reads("sb1", "Newer", "Operations"),
             ("undo_structure", {"sandbox": "sb1"}), *dept_reads("sb1", "Ops", "Operations"),
             rename("sb1", "Ops", "Operations"),
             ("add_elements", {"sandbox": "sb1", "dimension": "Department", "elements": ["Newest"], "under": "Back Office"}),
             rename("sb1", "Newest", "Latest"), *dept_reads("sb1", "Latest", "Operations"),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(None, "Latest", "Operations"), RESTART, *dept_reads(None, "Latest", "Operations")]
    run_both(binary, tmp_path, plain_dir, calls)


def test_a_rename_a_subset_names_rebuilds(binary, tmp_path):
    """The hand-built model's random subsets name Ops: rewritten, so the rename rebuilds."""
    calls = [("create_sandbox", {}), rename("sb1", "Ops", "Operations"), *dept_reads("sb1", "Operations"),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(None, "Operations"), RESTART, *dept_reads(None, "Operations")]
    log = run_both(binary, tmp_path, hand_built_model_dir, calls)
    assert "a subset names it" in log, log


def test_a_rename_a_rule_names_rebuilds(binary, tmp_path):
    """Corporate and All Departments are in alloc_overhead's text: rewritten, so compiled again."""
    calls = [("create_sandbox", {}), rename("sb1", "Corporate", "Head Office"), *dept_reads("sb1", "Head Office"),
             rename("sb1", "All Departments", "Everyone"), *dept_reads("sb1", "Head Office"),
             ("commit_sandbox", {"sandbox": "sb1"}), *dept_reads(None, "Head Office"), RESTART, *dept_reads(None, "Head Office")]
    log = run_both(binary, tmp_path, hand_built_model_dir, calls)
    assert "rules dirty" in log or "phase side" in log, log


def fx_model_dir(path, d=None):
    path.mkdir(parents=True, exist_ok=True)
    (path / "data").mkdir(exist_ok=True)
    (path / "model.json").write_text(json.dumps(d or fx_doc()))
    for cube, csv in FX_DATA.items():
        (path / "data" / f"{cube}.csv").write_text(csv)
    return path


def fx_reads(sb=None):
    s = {"sandbox": sb} if sb else {}
    return [("read_slice", {"cube": "Fin", "rows": {"dimension": "Entity"}, "columns": {"dimension": "Measure"}, "include_empty": True, **s}),
            ("read_slice", {"cube": "Loc", "rows": {"dimension": "Entity"}, "columns": {"dimension": "Currency"}, "filter": {"Measure": "Home"}, "include_empty": True, **s}),
            ("describe_model", {**s})]


def test_names_read_as_values_rebuild(binary, tmp_path):
    """Currency is looked up by the Entity Currency attribute and Set's text cells, Year by Plan
    Year's digits: a rename there changes values (the rebuild path). Entity is read only through
    parent(): a label."""
    calls = [("create_sandbox", {}), rename("sb1", "USD", "US", "Currency"), *fx_reads("sb1"),
             ("commit_sandbox", {"sandbox": "sb1"}), *fx_reads(),
             ("create_sandbox", {}), rename("sb2", "2024", "Y2024", "Year"), *fx_reads("sb2"), ("discard_sandbox", {"sandbox": "sb2"}),
             RESTART, *fx_reads()]
    log = run_both(binary, tmp_path, fx_model_dir, calls)
    assert "rules dirty" in log or "phase side" in log, log


def test_a_rename_where_names_are_not_read_is_a_label(binary, tmp_path):
    calls = [("create_sandbox", {}), rename("sb1", "E3", "E3 Renamed", "Entity"), rename("sb1", "South", "Southern", "Entity"), *fx_reads("sb1"),
             ("commit_sandbox", {"sandbox": "sb1"}), *fx_reads(), RESTART, *fx_reads()]
    no_engine(run_both(binary, tmp_path, fx_model_dir, calls))


def test_a_lookup_follows_a_rename_only_where_a_text_names_it(binary, tmp_path):
    """Dec 10: a rename where rules look elements up by name recalculated nothing on the derive (a
    bug): a text naming the old name kept its element. Now the rules that look the dimension up
    are worked out again when a text they read names the old or the new name (the sandbox's own
    writes too); when none does, nothing is (a currency no entity names)."""
    attr = lambda sb, e, v: ("write_cells", {"sandbox": sb, "cube": "#_Entity", "cells": [{"cell": {"Entity": e, "#_Entity_": "Currency"}, "value": v}]})
    calls = [("create_sandbox", {}),
             ("add_elements", {"sandbox": "sb1", "dimension": "Currency", "elements": ["JPY"], "under": "All Currencies"}),
             ("write_cells", {"sandbox": "sb1", "cube": "FX", "cells": [{"cell": {"Currency": "JPY", "FXM": "Rate"}, "value": "0.006"}]}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             ("create_sandbox", {}), rename("sb2", "JPY", "Yen", "Currency"), *fx_reads("sb2"),  # no text names JPY or Yen
             attr("sb2", "E3", "Yen"), *fx_reads("sb2"),  # now E3 names Yen
             rename("sb2", "Yen", "JPY", "Currency"), *fx_reads("sb2"),  # E3's text names the old name
             attr("sb2", "E5", "jpy"), rename("sb2", "JPY", "Japanese Yen", "Currency"), *fx_reads("sb2"),
             ("commit_sandbox", {"sandbox": "sb2"}), *fx_reads(), RESTART, *fx_reads()]
    log = run_both(binary, tmp_path, fx_model_dir, calls)
    # the first rename of the second sandbox worked nothing out; a later one did
    assert "derive: 0/6 rules dirty" in log and any(line.startswith("derive: ") and "rules dirty" in line and not line.startswith("derive: 0/")
                                                    for line in log.splitlines()), log


def test_a_commit_of_renames_keeps_the_base_parse(binary, tmp_path, monkeypatch):
    """Dec 25: a commit whose every operation is a rename taken as a label renames the base's
    kept parse in place (2 s at 1M elements to parse again); the next structure change uses it.
    NIISA_CHECK_BASE_PARSE parses again there and compares (on here)."""
    monkeypatch.setenv("NIISA_CHECK_BASE_PARSE", "1")
    add = lambda sb, name: ("add_elements", {"sandbox": sb, "dimension": "Department", "elements": [name]})  # noqa: E731
    calls = [("create_sandbox", {}), add("sb1", "Legal"), ("commit_sandbox", {"sandbox": "sb1"}),  # the base parse is kept
             ("create_sandbox", {}), rename("sb2", "Ops", "Operations"), rename("sb2", "Legal", "Law"), ("commit_sandbox", {"sandbox": "sb2"}),
             ("create_sandbox", {}), add("sb3", "Tax"), *dept_reads("sb3", "Operations", "Law", "Tax"),
             ("commit_sandbox", {"sandbox": "sb3"}), *dept_reads(None, "Operations", "Law", "Tax", "Ops"), RESTART, *dept_reads(None, "Law", "Tax")]
    log = run_both(binary, tmp_path, plain_dir, calls)
    assert "base parse: renamed in place" in log, log
    after = log.split("base parse: renamed in place", 1)[1]
    assert after.split("phase compile_ops", 1)[0].count("base parse: kept") >= 1, after[:2000]
