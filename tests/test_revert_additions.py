# SPDX-License-Identifier: AGPL-3.0-only
"""Undoing a commit deletes what it added (docs/cube-restructure.md, Dec 5): cubes, dimensions,
elements and attributes, through the delete tools in the revert's sandbox, so their checks
apply. An addition a later version changed or wrote to stays, listed with that version (the
user, Dec 5). The Rust server answers as the reference does. Also: a sandbox opened before an
element was deleted drops its cells on it when its model is rebuilt (the reference failed)."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import F, model_dir
from test_rust_server import check_parity

AT = {**F, "Account": "Sales", "Department": "Sales Dept", "Time": "Jan", "Measure": "Local Amt"}


def write(sandbox, value, **at):
    return ("write_cells", {"sandbox": sandbox, "cube": "Finance", "cells": [{"cell": {**AT, **at}, "value": value}]})


def read(sandbox, **at):
    return ("read_cells", {"cube": "Finance", "cells": [{**AT, **at}], **({"sandbox": sandbox} if sandbox else {})})


def stale_calls():
    return [
        ("create_sandbox", {"name": "a"}),
        ("add_elements", {"sandbox": "sb1", "dimension": "Entity", "elements": ["NE1"], "under": "Group"}),
        write("sb1", "5", Entity="NE1"),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {"name": "stale"}),                                                   # sb2, sees NE1
        ("create_sandbox", {"name": "d"}),
        ("delete_element", {"sandbox": "sb3", "dimension": "Entity", "element": "NE1"}),
        ("commit_sandbox", {"sandbox": "sb3"}),
        ("add_elements", {"sandbox": "sb2", "dimension": "Account", "elements": ["X1"], "under": "Opex"}),
        read("sb2", Entity="Group"), read("sb2", Entity="AU01"),
        ("refresh_sandbox", {"sandbox": "sb2"}), read("sb2", Entity="Group"),
        ("commit_sandbox", {"sandbox": "sb2"}), read(None, Entity="Group"),
    ]


def test_a_stale_sandbox_drops_cells_on_deleted_elements(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), stale_calls(), guard=False)


DRIVER = {"name": "Driver", "elements": {"Uplift": {"type": "fixed(2)"}, "Note": {"type": "text"}}, "description": "Planning drivers"}
DRIVERS = {"name": "Drivers", "dimensions": ["Entity", "Time", "Driver"], "type_dimensions": ["Driver"], "description": "Inputs for rules"}
UPLIFT = "rule uplift for leaves: [Reporting Amt, Account:Salaries] = [Local Amt] * Drivers![Driver:Uplift]"


def add(sandbox, elements, **kw):
    return ("add_elements", {"sandbox": sandbox, "dimension": "Account", "elements": elements, **kw})


def region(sandbox, entity, value):
    return ("write_cells", {"sandbox": sandbox, "cube": "#_Entity", "cells": [{"cell": {"Entity": entity, "#_Entity_": "Region"}, "value": value}]})


def reads(sandbox):
    return [read(sandbox, Account=a) for a in ("Revenue", "Sales", "Salaries")] + \
           [read(sandbox, Account="Salaries", Measure="Reporting Amt"), ("describe_model", {**({"sandbox": sandbox} if sandbox else {})})]


def calls():
    c = [("create_sandbox", {"name": "v1"}),                                                     # sb1 -> v1: one of each kind
         add("sb1", ["Consulting"], under="Revenue"), write("sb1", "60", Account="Consulting"),
         ("add_dimension", {"sandbox": "sb1", "dimension": DRIVER}), ("add_cube", {"sandbox": "sb1", "cube": DRIVERS}),
         ("write_cells", {"sandbox": "sb1", "cube": "Drivers", "cells": [{"cell": {"Entity": "AU01", "Time": "Jan", "Driver": "Uplift"}, "value": "1.10"}]}),
         ("save_rule", {"sandbox": "sb1", "cube": "Finance", "rule": UPLIFT, "before": "fx_reporting"}),
         ("add_attribute", {"sandbox": "sb1", "dimension": "Entity", "name": "Region", "kind": "text"}), region("sb1", "AU01", "APAC"),
         ("commit_sandbox", {"sandbox": "sb1"}), *reads(None),
         ("create_sandbox", {"revert_version": 1}),                                              # sb2: deletes all five
         *reads("sb2"), ("diff_sandbox", {"sandbox": "sb2"}), ("discard_sandbox", {"sandbox": "sb2"}),
         ("create_sandbox", {"name": "v2"}),                                                     # sb3 -> v2: writes to two additions
         write("sb3", "70", Account="Consulting"), region("sb3", "NZ01", "APAC"), ("commit_sandbox", {"sandbox": "sb3"}),
         ("create_sandbox", {"revert_version": 1}),                                              # sb4: keeps those two
         *reads("sb4"), ("diff_sandbox", {"sandbox": "sb4"}), ("commit_sandbox", {"sandbox": "sb4"}), *reads(None),  # v3
         ("create_sandbox", {"name": "v4"}), add("sb5", ["X1"], under="Opex"), ("commit_sandbox", {"sandbox": "sb5"}),
         ("create_sandbox", {"name": "v5"}),
         ("save_rule", {"sandbox": "sb6", "cube": "Finance", "rule": "rule x1 for leaves: [Reporting Amt, Account:X1] = [Local Amt] * 3", "before": "fx_reporting"}),
         ("commit_sandbox", {"sandbox": "sb6"}),
         ("create_sandbox", {"revert_version": 4}),                                              # refused: rule x1 names X1 (sb7 used up)
         ("create_sandbox", {"name": "v6"}),                                                     # sb8 -> v6: a leaf becomes a total
         add("sb8", ["Sales A"], under="Sales", move_to="Sales A"), ("commit_sandbox", {"sandbox": "sb8"}), *reads(None),
         ("create_sandbox", {"revert_version": 6}), *reads("sb9"), ("commit_sandbox", {"sandbox": "sb9"}), *reads(None),  # v7
         ("create_sandbox", {"name": "v8"}),                                                     # sb10 -> v8: added, then renamed in the same commit
         add("sb10", ["Y1"], under="Opex"), ("rename", {"sandbox": "sb10", "kind": "element", "dimension": "Account", "from": "Y1", "to": "Y2"}),
         ("commit_sandbox", {"sandbox": "sb10"}),
         ("create_sandbox", {"revert_version": 8}), ("commit_sandbox", {"sandbox": "sb11"}), ("describe_model", {}),  # v9
         ("create_sandbox", {"revert_version": 3}), ("create_sandbox", {"revert_version": 9})]  # undos of undos: refused
    return c


def test_reference_answers(tmp_path):
    """What the reference says, checked here; Rust is compared against it below."""
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    import json
    model, data = load_model_dir(model_dir(tmp_path))
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((tool, args, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    by = {}
    for tool, args, error, answer in out:
        if tool == "create_sandbox" and args.get("revert_version"):
            by.setdefault(args["revert_version"], []).append((error, answer))
    (e1, first), (e2, second) = by[1]
    assert not e1 and first["structure_deleted"] == [{"dimension": "Account", "element": "Consulting"}, {"dimension": "Driver"},
                                                     {"cube": "Drivers"}, {"dimension": "Entity", "attribute": "Region"}]
    assert "structure_kept" not in first and "Puts back 1 definitions" in first["note"]
    assert not e2 and second["structure_kept"] == [{"dimension": "Account", "element": "Consulting", "changed_again_in": 2},
                                                   {"dimension": "Entity", "attribute": "Region", "changed_again_in": 2}]
    assert second["structure_deleted"] == [{"dimension": "Driver"}, {"cube": "Drivers"}]
    (e4, refused), = by[4]
    assert e4 and refused["error"] == "StructureError" and refused["valid_options"] == ["rule 'x1' of cube 'Finance'"]
    assert refused["problem"].startswith("Undoing version 4 deletes the element 'X1' of 'Account' it added, but 1 thing names 'X1'")
    (e6, sales), = by[6]
    assert not e6 and sales["structure_deleted"] == [{"dimension": "Account", "element": "Sales A"}]
    (e8, renamed), = by[8]
    assert not e8 and renamed["structure_deleted"] == [{"dimension": "Account", "element": "Y1"}]  # its rename in that version is undone first
    assert [args for tool, args, e, _ in out if e] == [{"revert_version": 4}, {"revert_version": 3}, {"revert_version": 9}]
    (e3, again), = by[3]
    assert e3 and again["problem"].startswith("Version 3 undid version 1; undoing it would make version 1's changes again")
    assert again["valid_options"] == ["restore_version 2"]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), calls(), guard=False)


def test_deleting_an_attribute_with_a_text_subset_on_names(binary, tmp_path):  # noqa: F811
    """Dec 5: deleting an attribute renames it out of every subset of its dimension; a text subset
    on element names has no "on", and the Rust server panicked reading it (the model reopened,
    its sandboxes lost). Found by the undo of an add_attribute."""
    calls = [("create_sandbox", {}), ("add_attribute", {"sandbox": "sb1", "dimension": "Entity", "name": "Region", "kind": "text"}),
             ("save_subset", {"sandbox": "sb1", "dimension": "Entity", "name": "Named", "definition": {"text": {"contains": "U"}}}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             ("create_sandbox", {}), ("delete_attribute", {"sandbox": "sb2", "dimension": "Entity", "attribute": "Region"}),
             ("diff_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}), ("describe_model", {"dimension": "Entity"})]
    check_parity(binary, model_dir(tmp_path), calls, guard=False)


def test_a_stale_sandbox_after_deletes_by_an_undo(binary, tmp_path):  # noqa: F811
    """Undos now delete, so a sandbox opened before one can hold writes to a cube or element
    deleted since: diff_sandbox names them, refresh drops and lists them (writes_dropped). The
    reference failed on both (found by the random parity runs, seeds 6 and 11)."""
    cell = {"cell": {"Entity": "NZ01", "Time": "Jan"}, "value": "7"}
    calls = [("create_sandbox", {}), ("add_cube", {"sandbox": "sb1", "cube": {"name": "Extra", "dimensions": ["Entity", "Time"]}}),
             add("sb1", ["N1"], under="Opex"), ("commit_sandbox", {"sandbox": "sb1"}),                     # v1
             ("create_sandbox", {"name": "stale"}),                                                         # sb2
             ("write_cells", {"sandbox": "sb2", "cube": "Extra", "cells": [cell]}), write("sb2", "5", Account="N1"),
             ("create_sandbox", {"revert_version": 1}), ("commit_sandbox", {"sandbox": "sb3"}),            # v2 deletes both
             ("diff_sandbox", {"sandbox": "sb2"}), read("sb2", Account="Opex"),
             ("refresh_sandbox", {"sandbox": "sb2"}), ("diff_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}),
             read(None, Account="Opex"), ("describe_model", {})]
    check_parity(binary, model_dir(tmp_path), calls, guard=False)


def test_an_undo_of_an_undo_is_refused_after_a_restart(binary, tmp_path):  # noqa: F811
    """Which version undid which survives a restart (Rust keeps it with each commit's record)."""
    import json
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(model_dir(tmp_path))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return out["result"]["isError"], json.loads(out["result"]["content"][0]["text"])

    s = durable(binary, engine, tmp_path, "1")
    try:
        sid = call(s, "create_sandbox")[1]["sandbox"]
        call(s, "add_elements", sandbox=sid, dimension="Account", elements=["N1"], under="Opex")
        assert call(s, "commit_sandbox", sandbox=sid)[1]["version"] == 1
        undo = call(s, "create_sandbox", revert_version=1)[1]["sandbox"]
        assert call(s, "commit_sandbox", sandbox=undo)[1]["version"] == 2
    finally:
        s.close()
    s = durable(binary, engine, tmp_path, "2")
    try:
        error, out = call(s, "create_sandbox", revert_version=2)
        assert error and out["problem"].startswith("Version 2 undid version 1"), out
    finally:
        s.close()


def later_values_calls():
    widen = {"dimension": "Measure", "element": "Local Amt"}
    return [("create_sandbox", {}), ("set_metadata", {"sandbox": "sb1", **widen, "type": "fixed(4)"}), ("commit_sandbox", {"sandbox": "sb1"}),  # v1
            ("create_sandbox", {}), write("sb2", "1.2345"), write("sb2", "2.5", Account="Salaries"), ("commit_sandbox", {"sandbox": "sb2"}),  # v2
            ("create_sandbox", {"revert_version": 1}), ("diff_sandbox", {"sandbox": "sb3"}),  # rounds 1.2345 (v2), not 2.5
            ("create_sandbox", {"revert_version": 2}),  # undoing v2 itself: its own values go back, none named
            ("commit_sandbox", {"sandbox": "sb3"}), read(None)]


def test_an_undo_names_later_values_it_rounds(tmp_path):
    """Dec 5, fix (b): undoing a widening to 4 decimals rounds a value a later version wrote; the
    answer names it (later_values_changed, with that version), not only diff_sandbox."""
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    api = Api(*load_model_dir(model_dir(tmp_path)))
    for tool, args in later_values_calls()[:7]:
        getattr(api, tool)(**args)
    out = api.create_sandbox(revert_version=1)
    assert out["later_values_changed"] == [{"cube": "Finance", "cell": AT,
                                            "now": "1.2345", "after_undo": "1.23", "written_in": 2}]
    assert "Rounds, moves or clears 1 value written after that version" in out["note"]
    assert "later_values_changed" not in api.create_sandbox(revert_version=2)


def test_rust_names_later_values_as_the_reference_does(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), later_values_calls(), guard=False)


def stale_copy_calls():
    """Dec 5 (random parity seeds 2, 10, 13): a sandbox opened before a delete holds a write to the
    deleted element; a copy of it leaves the write out (listed), and a diff against it shows the
    write on its side only."""
    return [("create_sandbox", {}), add("sb1", ["N1"], under="Opex"), ("commit_sandbox", {"sandbox": "sb1"}),  # v1
            ("create_sandbox", {}), write("sb2", "5", Account="N1"),
            ("create_sandbox", {}), ("delete_element", {"sandbox": "sb3", "dimension": "Account", "element": "N1"}),
            ("commit_sandbox", {"sandbox": "sb3"}),  # v2
            ("create_sandbox", {"from_sandbox": "sb2"}),
            ("diff_sandbox", {"sandbox": "sb4", "against": "sb2"}), ("diff_sandbox", {"sandbox": "sb2", "against": "sb4"}),
            ("commit_sandbox", {"sandbox": "sb4"}), ("refresh_sandbox", {"sandbox": "sb2"})]


def test_a_copy_leaves_out_writes_to_objects_deleted_since(tmp_path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    srv = mcp_server.Server(Api(*load_model_dir(model_dir(tmp_path))))
    out = [json.loads(srv.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}})["result"]["content"][0]["text"])
           for i, (t, a) in enumerate(stale_copy_calls())]
    copy, mine, theirs, commit = out[8], out[9], out[10], out[11]
    assert copy["writes"] == 0 and copy["writes_dropped"][0]["deleted"] == "element 'N1' of 'Account' was deleted in version 2", copy
    assert (mine["changes"][0]["sandbox"], mine["changes"][0]["against"]) == (None, "5.00"), mine
    assert (theirs["changes"][0]["sandbox"], theirs["changes"][0]["against"]) == ("5.00", None), theirs
    assert commit["cells_changed"] == 0, commit


def test_rust_leaves_out_the_same_writes(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), stale_copy_calls(), guard=False)


def copy_clash_calls():
    """Dec 6 (random parity seeds 4, 33): a copy of a stale sandbox rebases its changes over the
    current base. A change that clashes with a commit since (a delete of what was deleted) is
    refused, as a refresh refuses it: let through, the element was listed as deleted twice, and
    Rust stopped. A write to a cube deleted since is left out of the copy's cells too, so a
    commit of the copy does not put it on the deleted cube's hidden cells (reverting the delete
    brings the cube back as it was)."""
    copy_cell = {"Currency": "NZD", "Time": "Jan"}
    return [("create_sandbox", {}), add("sb1", ["N1"], under="Opex"),
            ("add_cube", {"sandbox": "sb1", "cube": {"name": "Copy", "dimensions": ["Currency", "Time"]}}),
            ("commit_sandbox", {"sandbox": "sb1"}),  # v1
            ("create_sandbox", {}),
            ("write_cells", {"sandbox": "sb2", "cube": "Copy", "cells": [{"cell": copy_cell, "value": "5"}]}),
            ("delete_element", {"sandbox": "sb2", "dimension": "Account", "element": "N1"}),
            ("create_sandbox", {}), ("delete_cube", {"sandbox": "sb3", "cube": "Copy"}),
            ("delete_element", {"sandbox": "sb3", "dimension": "Account", "element": "N1"}),
            ("commit_sandbox", {"sandbox": "sb3"}),  # v2
            ("create_sandbox", {"from_sandbox": "sb2"}),  # refused: N1 was deleted in version 2
            ("undo_structure", {"sandbox": "sb2", "steps": 1}),
            ("create_sandbox", {"from_sandbox": "sb2"}),  # sb5, without the write to Copy
            add("sb5", ["N2"], under="Opex"), ("commit_sandbox", {"sandbox": "sb5"}),  # v3
            ("create_sandbox", {"revert_version": 2}),
            ("read_cells", {"sandbox": "sb6", "cube": "Copy", "cells": [copy_cell]}),
            ("describe_model", {"document": True})]


def test_a_copy_refuses_clashes_and_leaves_deleted_cubes_alone(tmp_path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    srv = mcp_server.Server(Api(*load_model_dir(model_dir(tmp_path))))
    out = [json.loads(srv.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}})["result"]["content"][0]["text"])
           for i, (t, a) in enumerate(copy_clash_calls())]
    refused, copy, commit, back, doc = out[11], out[13], out[15], out[17], out[18]
    assert refused["error"] == "StructureError" and "N1" in refused["valid_options"][0], refused
    assert copy["writes"] == 0 and copy["writes_dropped"][0]["deleted"] == "cube 'Copy' was deleted in version 2", copy
    assert commit["version"] == 3, commit
    assert back["cells"][0]["value"] is None, back
    account = next(d for d in doc["document"]["dimensions"] if d["name"] == "Account")
    assert account["deleted_elements"] == ["N1"], account


def test_rust_refuses_and_leaves_alone_as_the_reference_does(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path), copy_clash_calls(), guard=False)
