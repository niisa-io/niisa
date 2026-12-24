# SPDX-License-Identifier: AGPL-3.0-only
"""8b.2 type changes through set_metadata: an element's type and a cube's default type change in a
sandbox, values kept; a narrower type is refused where values have more decimals unless round is
true (half away from zero), and the commit carries the rounded values. Reverting puts the old
type back. The Rust server answers as the reference does."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir as payroll_dir
from test_rust_server import check_parity

CELLS = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"} for e in ("E1", "E2", "E3")]
ERRORS = [11, 18, 19, 20, 21, 22]


def model_dir(path):
    """The payroll model, its cell types taken from Payroll Measure."""
    path = payroll_dir(path)
    doc = json.loads((path / "model.json").read_text())
    doc["cubes"][0]["type_dimensions"] = ["Payroll Measure"]
    (path / "model.json").write_text(json.dumps(doc))
    return path


def fte(*values, sandbox="sb1"):
    return ("write_cells", {"sandbox": sandbox, "cube": "Payroll", "cells": [{"cell": c, "value": v} for c, v in zip(CELLS, values)]})


def read(sandbox=None):
    return ("read_cells", {"cube": "Payroll", "cells": CELLS, **({"sandbox": sandbox} if sandbox else {})})


def meta(sandbox, **a):
    return ("set_metadata", {"sandbox": sandbox, **a})


def calls():
    el = {"dimension": "Payroll Measure", "element": "FTE"}
    return [
        read(), ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "widen"}),
        meta("sb1", **el, type="fixed(4)"),
        fte("1.2345", "0.5", "2"),
        read("sb1"), ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        read(), ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "narrow"}),
        meta("sb2", **el, type="fixed(2)"),                # 1.2345 has more decimals: refused
        meta("sb2", **el, type="fixed(2)", round=True),
        read("sb2"), ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        read(),
        ("create_sandbox", {"name": "bad"}),
        meta("sb3", **el, type="fixed(x)"),
        meta("sb3", **el, type="text"),
        meta("sb3", cube="Payroll", default_type="float"),
        meta("sb3", **el, round=True),
        meta("sb3", **el, type="fixed(2)", round="yes"),
        meta("sb3", cube="Payroll", default_type="fixed(6)"),
        ("commit_sandbox", {"sandbox": "sb3"}),
        ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "undo", "revert_version": 2}),
        ("diff_sandbox", {"sandbox": "sb4"}),
        ("commit_sandbox", {"sandbox": "sb4"}),
        read(), ("describe_model", {"cube": "Payroll"}),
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
        out.append((tool, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    return out


def test_reference_answers(tmp_path):
    out = run_reference(model_dir(tmp_path / "m"))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == ERRORS, [(i, out[i][0], out[i][2].get("problem")) for i in range(len(out)) if out[i][1] != (i in ERRORS)]

    def values(i):
        return [c["value"] for c in out[i][2]["cells"]]

    assert values(0) == ["1.00", "1.00", "1.00"]
    assert values(8) == ["1.2345", "0.5000", "2.0000"]
    assert "more decimals" in out[11][2]["problem"] and "1.2345" in out[11][2]["valid_options"][0]
    assert values(13) == ["1.23", "0.50", "2.00"] and values(16) == values(13)
    assert values(29) == values(8)  # the narrowing reverted: four decimals again


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_a_type_change_survives_a_restart(binary, tmp_path):  # noqa: F811
    """Recovery replays the commits (and starts from a checkpoint): the widening keeps four
    decimals, the narrowing's roundings come back from the log, and the revert stays."""
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        reads = []
        for tool, args in calls()[:17]:
            got = run(s, tool, args)
            if tool == "read_cells" and "sandbox" not in args:
                reads.append([c["value"] for c in got["cells"]])
    finally:
        s.close()
    assert reads[-1] == ["1.23", "0.50", "2.00"]
    tool, args = read()
    four = ["1.2345", "0.5000", "2.0000"]
    # Restarted from the log; the narrowing (version 2) reverted; then restarted from a checkpoint.
    s = RustServer(binary, engine, durable=True)
    try:
        assert [c["value"] for c in run(s, tool, args)["cells"]] == reads[-1]
        sb = run(s, "create_sandbox", {"name": "undo", "revert_version": 2})["sandbox"]
        assert not run(s, "commit_sandbox", {"sandbox": sb}).get("error")
        assert [c["value"] for c in run(s, tool, args)["cells"]] == four
    finally:
        s.close()
    subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
    s = RustServer(binary, engine, durable=True)
    try:
        assert [c["value"] for c in run(s, tool, args)["cells"]] == four
        sb = run(s, "create_sandbox", {"name": "narrow again"})["sandbox"]
        run(s, "set_metadata", {"sandbox": sb, "dimension": "Payroll Measure", "element": "FTE", "type": "fixed(1)", "round": True})
        assert not run(s, "commit_sandbox", {"sandbox": sb}).get("error")
        assert [c["value"] for c in run(s, tool, args)["cells"]] == ["1.2", "0.5", "2.0"]
    finally:
        s.close()
    s = RustServer(binary, engine, durable=True)
    try:
        assert [c["value"] for c in run(s, tool, args)["cells"]] == ["1.2", "0.5", "2.0"]
    finally:
        s.close()


CODES = [{**c, "Payroll Measure": "Code"} for c in CELLS]


def codes(sandbox=None):
    return ("read_cells", {"cube": "Payroll", "cells": CODES, **({"sandbox": sandbox} if sandbox else {})})


def text_calls():
    """A standalone measure Code: numbers become text, text becomes numbers again (refused while
    one is not a number, unless clear)."""
    code = {"dimension": "Payroll Measure", "element": "Code"}
    return [
        ("create_sandbox", {"name": "add"}),
        ("add_elements", {"sandbox": "sb1", "dimension": "Payroll Measure", "elements": ["Code"], "metadata": {"Code": {"type": "fixed(0)"}}}),
        ("write_cells", {"sandbox": "sb1", "cube": "Payroll", "cells": [{"cell": CODES[0], "value": "12"}, {"cell": CODES[1], "value": "7"}]}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {"name": "text"}),
        meta("sb2", **code, type="text"),
        codes("sb2"), ("diff_sandbox", {"sandbox": "sb2"}),
        ("write_cells", {"sandbox": "sb2", "cube": "Payroll", "cells": [{"cell": CODES[2], "value": "abc"}]}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        codes(), ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "number"}),
        meta("sb3", **code, type="fixed(1)"),              # 'abc' is not a number: refused
        meta("sb3", **code, type="fixed(1)", clear="yes"),
        meta("sb3", **code, type="fixed(1)", clear=True),
        codes("sb3"), ("diff_sandbox", {"sandbox": "sb3"}),
        ("commit_sandbox", {"sandbox": "sb3"}),
        codes(),
    ]


TEXT_ERRORS = [13, 14]


def test_text_reference_answers(tmp_path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(text_calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((tool, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == TEXT_ERRORS, [(i, out[i][0], out[i][2].get("problem")) for i in range(len(out)) if out[i][1] != (i in TEXT_ERRORS)]

    def values(i):
        return [c["value"] for c in out[i][2]["cells"]]

    assert values(6) == ["12", "7", None]
    assert values(10) == ["12", "7", "abc"]
    assert "not a number" in out[13][2]["problem"]
    assert values(16) == ["12.0", "7.0", None] and values(19) == values(16)


def test_text_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), text_calls(), guard=False)


def test_text_changes_survive_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    calls_ = text_calls()
    s = RustServer(binary, engine, durable=True)
    try:
        for tool, args in calls_[:11]:
            run(s, tool, args)
    finally:
        s.close()
    tool, args = codes()
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in run(s, tool, args)["cells"]] == ["12", "7", "abc"], checkpoint
        finally:
            s.close()
    s = RustServer(binary, engine, durable=True)
    try:
        sb = None
        for t, a in calls_[12:]:
            got = run(s, t, {**a, "sandbox": sb} if "sandbox" in a else a)
            sb = got.get("sandbox", sb) if t == "create_sandbox" else sb
        assert [c["value"] for c in run(s, tool, args)["cells"]] == ["12.0", "7.0", None]
    finally:
        s.close()
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in run(s, tool, args)["cells"]] == ["12.0", "7.0", None], checkpoint
        finally:
            s.close()


SPLIT = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": m}
         for e in ("E1", "E2") for m in ("FTE", "FTE Perm", "FTE Temp")]


def split(sandbox=None):
    return ("read_cells", {"cube": "Payroll", "cells": SPLIT, **({"sandbox": sandbox} if sandbox else {})})


def grow_calls():
    """A leaf becomes a total (8b.2): FTE's inputs move to a new child; then E2 becomes a total
    and its inputs are cleared."""
    add = lambda sb, **a: ("add_elements", {"sandbox": sb, "dimension": "Payroll Measure", "under": "FTE", "elements": ["FTE Perm", "FTE Temp"], **a})  # noqa: E731
    return [
        read(), ("create_sandbox", {"name": "grow"}),
        add("sb1"),                                    # FTE holds inputs: refused
        add("sb1", move_to="Nope"),
        add("sb1", move_to="FTE Perm", clear=True),
        add("sb1", clear="yes"),
        ("add_elements", {"sandbox": "sb1", "dimension": "Payroll Measure", "elements": ["Spare"], "move_to": "Spare"}),
        add("sb1", move_to="FTE Perm"),
        split("sb1"), ("diff_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        split(), ("describe_model", {"dimension": "Payroll Measure"}),
        ("create_sandbox", {"name": "clear"}),
        ("add_elements", {"sandbox": "sb2", "dimension": "Employee", "under": "E2", "elements": ["E2a"], "clear": True}),
        ("read_cells", {"sandbox": "sb2", "cube": "Payroll", "cells": [{**SPLIT[4], "Employee": e} for e in ("E2", "E2a")]}),
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("read_cells", {"cube": "Payroll", "cells": [{**SPLIT[4], "Employee": e} for e in ("E2", "E2a")]}),
    ]


GROW_ERRORS = [2, 3, 4, 5, 6]


def test_grow_reference_answers(tmp_path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(grow_calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((tool, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == GROW_ERRORS, [(i, out[i][0], out[i][2].get("problem")) for i in range(len(out)) if out[i][1] != (i in GROW_ERRORS)]

    def values(i):
        return [c["value"] for c in out[i][2]["cells"]]

    assert "holds 3 inputs" in out[2][2]["problem"]
    assert values(8) == ["1.00", "1.00", None, "1.00", "1.00", None] and values(11) == values(8)
    assert values(18) == [None, None]


def test_grow_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), grow_calls(), guard=False)


def test_grown_leaves_survive_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        for tool, args in grow_calls():
            got = run(s, tool, args)
        last = [c["value"] for c in got["cells"]]
        tool, args = split()
        before = [c["value"] for c in run(s, tool, args)["cells"]]
    finally:
        s.close()
    assert before == ["1.00", "1.00", None, None, None, None] and last == [None, None]
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in run(s, tool, args)["cells"]] == before, checkpoint
        finally:
            s.close()
