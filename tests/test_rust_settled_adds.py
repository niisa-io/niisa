# SPDX-License-Identifier: AGPL-3.0-only
"""A sandbox whose only structure changes are new dimensions and one-element dimensions added to
cubes keeps every cell's value, so its derived engine is not settled again and takes the text
cells its rules read without working those rules out again (Dec 6: both changed nothing, at
the cost of propagating from every stored cell and every text cell). On a roll-forward along
prev() with a typed opening (stet), the model settling is for, and on rules looking up text
attributes and text cells: the reference, and a server that always rebuilds, give the same
answers."""

from __future__ import annotations

import os

import pytest

from niisa_ref.export import export_dir
import test_rules_4b3a as tx
from test_recursion_smoke import ENTITIES, MONTHS, model_dir, two_rule_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, check_parity, same


def read(sb=None, **more):
    cells = [{"Entity": e, "Time": t, "Account": a, **more} for e in (ENTITIES[1], "All Entities") for t in MONTHS for a in ("Opening", "Closing")]
    return ("read_cells", {"cube": "Bal", "cells": cells, **({"sandbox": sb} if sb else {})})


def move(sb, month, value, **more):
    return ("write_cells", {"sandbox": sb, "cube": "Bal", "cells": [{"cell": {"Entity": ENTITIES[1], "Time": month, "Account": "Movement", **more}, "value": value}]})


def script():
    return [
        ("create_sandbox", {}), move("sb1", "M03", "250"),
        ("add_dimension", {"sandbox": "sb1", "dimension": {"name": "Plan", "elements": ["Only"]}}),
        read("sb1"), move("sb1", "M05", "-40"), read("sb1"),
        ("restructure_cube", {"sandbox": "sb1", "cube": "Bal", "steps": [{"add": "Plan"}]}),
        read("sb1", Plan="Only"), move("sb1", "M07", "75", Plan="Only"), read("sb1", Plan="Only"),
        ("commit_sandbox", {"sandbox": "sb1"}), read(Plan="Only"), read(),
        ("create_sandbox", {}), ("add_dimension", {"sandbox": "sb2", "dimension": {"name": "Scenario", "elements": ["Base"]}}),
        ("restructure_cube", {"sandbox": "sb2", "cube": "Bal", "steps": [{"add": "Scenario"}]}),
        move("sb2", "M02", "10", Plan="Only", Scenario="Base"), read("sb2", Plan="Only", Scenario="Base"),
        ("commit_sandbox", {"sandbox": "sb2"}), read(Plan="Only", Scenario="Base"),
    ]


FIN = [{"Entity": e, "Measure": m} for e in tx.ALL_ENTITIES for m in tx.MEASURES]


def read_fin(sb=None, **more):
    return ("read_cells", {"cube": "Fin", "cells": [{**c, **more} for c in FIN], **({"sandbox": sb} if sb else {})})


def text_script():
    """Text written, then a new dimension; the text cube the rules read given it (they pin it),
    written at its new shape; then the cube with the rules given another."""
    text = lambda sb, **more: ("write_cells", {"sandbox": sb, "cube": "Set", "cells": [
        {"cell": {"Entity": "E4", "SetM": "Entity Currency", **more}, "value": "EUR"},
        {"cell": {"Entity": "E1", "SetM": "Entity Currency", **more}, "value": ""}]})
    return [
        ("create_sandbox", {}),
        ("write_cells", {"sandbox": "sb1", "cube": "#_Entity", "cells": [{"cell": {"Entity": "E3", "#_Entity_": "Currency"}, "value": "GBP"}]}),
        text("sb1"),
        ("add_dimension", {"sandbox": "sb1", "dimension": {"name": "Plan", "elements": ["Only"]}}), read_fin("sb1"),
        ("restructure_cube", {"sandbox": "sb1", "cube": "Set", "steps": [{"add": "Plan"}]}), read_fin("sb1"),
        ("write_cells", {"sandbox": "sb1", "cube": "Set", "cells": [{"cell": {"Entity": "E2", "SetM": "Entity Currency", "Plan": "Only"}, "value": "EUR"}]}),
        read_fin("sb1"), ("commit_sandbox", {"sandbox": "sb1"}), read_fin(),
        ("create_sandbox", {}), ("restructure_cube", {"sandbox": "sb2", "cube": "Fin", "steps": [{"add": "Plan"}]}),
        read_fin("sb2", Plan="Only"), ("write_cells", {"sandbox": "sb2", "cube": "Fin", "cells": [{"cell": {"Entity": "E5", "Measure": "Sales", "Plan": "Only"}, "value": "50"}]}),
        read_fin("sb2", Plan="Only"), ("commit_sandbox", {"sandbox": "sb2"}), read_fin(Plan="Only"),
    ]


def against_rebuild(binary, engine, log, script):  # noqa: F811
    """Each call to a server on the incremental path and to one that always rebuilds: the same
    answers. Returns the incremental server's log lines."""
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
    return log.read_text().splitlines()


def restored(script, version, reads):
    """`script`, then the model restored to `version`: the adds taken back (one-element
    dimensions taken from cubes, the dimensions deleted), read and committed."""
    sb = f"sb{sum(tool == 'create_sandbox' for tool, _ in script) + 1}"
    return script + [("create_sandbox", {"restore_version": version}), *[(t, {**a, "sandbox": sb}) for t, a in reads],
                     ("diff_sandbox", {"sandbox": sb}), ("commit_sandbox", {"sandbox": sb}), *reads]


def text_restored():
    return restored(text_script(), 1, [read_fin()]) + [("create_sandbox", {"restore_version": 0}), read_fin("sb5"),
                                                       ("commit_sandbox", {"sandbox": "sb5"}), read_fin()]


def bal_restored():
    return restored(script(), 0, [read()])


def test_text_matches_the_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, tx.model_dir(tmp_path / "m"), text_script(), guard=False)


def test_text_derived_and_kept(binary, tmp_path):  # noqa: F811
    lines = against_rebuild(binary, export_dir(tx.model_dir(tmp_path / "m")), tmp_path / "log.txt", text_script())
    derived = [x for x in lines if x.startswith("derive:") and "rules dirty" in x]
    assert len(derived) >= 3 and all(x.startswith("derive: 0/") for x in derived), lines


def test_matches_the_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path, two_rule_doc), script(), guard=False)


def test_derived_without_settling_again(binary, tmp_path):  # noqa: F811
    lines = against_rebuild(binary, export_dir(model_dir(tmp_path, two_rule_doc)), tmp_path / "derive.txt", script())
    derived = [x for x in lines if x.startswith("derive:") and "rules dirty" in x]
    assert derived and all(x == "derive: 0/2 rules dirty" for x in derived), lines
    assert len(derived) >= 4, lines  # two new dimensions, two adds
    after = lines[lines.index(derived[0]):]  # the server's own load settles
    assert not any(x.startswith("phase settle recursive rules") for x in after), lines


def test_text_after_a_restart_is_as_before(binary, tmp_path):  # noqa: F811
    """The base's text cells of a cube the commit reshaped, as the commit left them in memory,
    are what a restart loads (Dec 6: they stayed at the old shape until a restart)."""
    from test_rust_rules_8a3 import durable
    engine = export_dir(tx.model_dir(tmp_path / "m"))
    cells = [{"Entity": e, "SetM": "Entity Currency", "Plan": "Only"} for e in tx.ENTITIES]

    def call(server, i, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return out["result"]["content"][0]["text"]

    def reads(server):
        return [call(server, 900, *read_fin(Plan="Only")), call(server, 901, "read_cells", {"cube": "Set", "cells": cells})]

    s = durable(binary, engine, tmp_path, "1")
    try:
        for i, (tool, args) in enumerate(text_script(), start=1):
            call(s, i, tool, args)
        before = reads(s)
    finally:
        s.close()
    s = durable(binary, engine, tmp_path, "2")
    try:
        assert reads(s) == before
    finally:
        s.close()
    assert '"value":"EUR"' in before[1] and '"USD"' not in before[1], before[1]  # E1 cleared, E2 and E4 EUR


def test_restored_match_the_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, tx.model_dir(tmp_path / "t"), text_restored(), guard=False)
    check_parity(binary, model_dir(tmp_path / "b", two_rule_doc), bal_restored(), guard=False)


def test_restored_derived_and_kept(binary, tmp_path):  # noqa: F811
    """restore_version takes the adds back without calculating any rule again, as against a
    server that always rebuilds."""
    for name, d, calls in (("t", tx.model_dir(tmp_path / "t"), text_restored()), ("b", model_dir(tmp_path / "b", two_rule_doc), bal_restored())):
        lines = against_rebuild(binary, export_dir(d), tmp_path / f"{name}.txt", calls)
        derived = [x for x in lines if x.startswith("derive:") and ("rules dirty" in x or "stets" in x)]
        assert derived and all(x.startswith("derive: 0/") for x in derived), (name, derived)


def structure_only():
    """Only structure committed and then restored (no value written): the restored sandbox
    starts from the base with no writes, so its engine is derived; the dimension is deleted
    with the cube and its companion (#_input_Bal, the rule that stets) giving it up."""
    return [
        ("create_sandbox", {}), ("add_dimension", {"sandbox": "sb1", "dimension": {"name": "Plan", "elements": ["Only"]}}),
        ("restructure_cube", {"sandbox": "sb1", "cube": "Bal", "steps": [{"add": "Plan"}]}), ("commit_sandbox", {"sandbox": "sb1"}),
        read(Plan="Only"),
        ("create_sandbox", {"restore_version": 0}), read("sb2"), ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}), read(), ("describe_model", {}),
    ]


def test_structure_only_restore_matches_the_reference(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path, two_rule_doc), structure_only(), guard=False)


def test_structure_only_restore_is_derived(binary, tmp_path):  # noqa: F811
    lines = against_rebuild(binary, export_dir(model_dir(tmp_path, two_rule_doc)), tmp_path / "log.txt", structure_only())
    derived = [x for x in lines if x.startswith("derive:") and ("rules dirty" in x or "stets" in x)]
    assert len(derived) >= 4 and all(x == "derive: 0/2 rules dirty" for x in derived), derived
    after = lines[lines.index(derived[0]):]
    assert not any(x.startswith("phase settle recursive rules") for x in after), lines
