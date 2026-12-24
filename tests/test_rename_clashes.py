# SPDX-License-Identifier: AGPL-3.0-only
"""Two sandboxes changing one object by name (Dec 5, docs/cube-restructure.md B1). Sandbox a
renames or deletes an element, dimension or cube and commits; sandbox b, opened before, renamed
or deleted the same object. b's change can no longer apply: it was silently lost while b's
commit said done. Now b's refresh and commit refuse it, naming the version and what it did;
undo_structure takes b's change back and b goes on. Changes to other objects still refresh as
before. The Rust server answers as the reference does."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity


def ren(sb, kind, old, new, dim=None):
    return ("rename", {"sandbox": sb, "kind": kind, "from": old, "to": new, **({"dimension": dim} if dim else {})})


def calls():
    return [
        # rename against rename, and a rename of another element beside it
        ("create_sandbox", {"name": "a"}), ("create_sandbox", {"name": "b"}),
        ren("a", "element", "E1", "G1", "Employee"),
        ren("b", "element", "E1", "G2", "Employee"),
        ren("b", "element", "E2", "Bea", "Employee"),
        ("commit_sandbox", {"sandbox": "a"}),
        ("refresh_sandbox", {"sandbox": "b"}),                          # 6: refused
        ("commit_sandbox", {"sandbox": "b"}),                           # 7: refused
        ("undo_structure", {"sandbox": "b", "steps": 2}),
        ren("b", "element", "E2", "Bea", "Employee"),
        ("refresh_sandbox", {"sandbox": "b"}),
        ("commit_sandbox", {"sandbox": "b"}),
        ("search_elements", {"dimension": "Employee", "query": "G"}),
        ("search_elements", {"dimension": "Employee", "query": "Bea"}),
        # a rename against a delete, and two deletes of one cube
        ("create_sandbox", {"name": "c"}), ("create_sandbox", {"name": "d"}),
        ("delete_element", {"sandbox": "c", "dimension": "Employee", "element": "E3"}),
        ren("d", "element", "E3", "Cy", "Employee"),
        ("commit_sandbox", {"sandbox": "c"}),
        ("commit_sandbox", {"sandbox": "d"}),                           # 19: refused
        ("discard_sandbox", {"sandbox": "d"}),
        # a dimension renamed in both
        ("create_sandbox", {"name": "e"}), ("create_sandbox", {"name": "f"}),
        ren("e", "dimension", "Cost Centre", "CC"),
        ren("f", "dimension", "Cost Centre", "Centre"),
        ("commit_sandbox", {"sandbox": "e"}),
        ("commit_sandbox", {"sandbox": "f"}),                           # 26: refused
        ("discard_sandbox", {"sandbox": "f"}),
        ("describe_model", {}),
    ]


def run_reference(path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(path)
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    return out


def test_reference_answers(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"))
    errors = [i for i, (e, _) in enumerate(out) if e]
    assert errors == [6, 7, 19, 26], [(i, out[i][1].get("problem")) for i in errors]
    assert out[6][1]["valid_options"] == ["Element 'E1' of 'Employee': this sandbox renamed it to 'G2', but version 1 renamed it to 'G1'."]
    assert out[19][1]["valid_options"] == ["Element 'E3' of 'Employee': this sandbox renamed it to 'Cy', but version 3 deleted it."]
    assert out[26][1]["valid_options"] == ["Dimension 'Cost Centre': this sandbox renamed it to 'Centre', but version 4 renamed it to 'CC'."]
    assert [m["element"] for m in out[12][1]["matches"]] == ["G1"]
    assert [m["element"] for m in out[13][1]["matches"]] == ["Bea"]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)
