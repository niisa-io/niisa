# SPDX-License-Identifier: AGPL-3.0-only
"""G2 (docs/cube-restructure.md, Dec 5): move_element to a leaf that holds inputs. The leaf becomes
a total, as add_elements under it does: its inputs move to the element moved (move_to, a leaf) or
are cleared (clear), else the move is refused with the cells listed. Where the element already
holds a committed value the move is refused, never added or overwritten; move_to over the
sandbox's own earlier writes to the element is refused; a write to the element after the move
stays through a refresh; a commit since that wrote the element where the inputs would go makes
the refresh refuse. The Rust server answers as the reference does, and keeps it through a restart."""

from __future__ import annotations

import json

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity
from test_type_changes_8b2 import model_dir


def fte(*employees, sandbox=None):
    cells = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"} for e in employees]
    return ("read_cells", {"cube": "Payroll", "cells": cells, **({"sandbox": sandbox} if sandbox else {})})


def write(sandbox, employee, value):
    cell = {"Version": "Budget", "Month": "Jul-26", "Employee": employee, "Cost Centre": "CC1", "Payroll Measure": "FTE"}
    return ("write_cells", {"sandbox": sandbox, "cube": "Payroll", "cells": [{"cell": cell, "value": value}]})


def move(sandbox, element, **a):
    return ("move_element", {"sandbox": sandbox, "dimension": "Employee", "element": element, **a})


def add(sandbox, name):
    return ("add_elements", {"sandbox": sandbox, "dimension": "Employee", "elements": [name]})


def calls():
    return [
        fte("E1", "E2", "E3"),                                         # 0
        ("create_sandbox", {"name": "new"}), add("sb1", "E4"), ("commit_sandbox", {"sandbox": "sb1"}),
        ("create_sandbox", {"name": "move"}),                          # 4: sb2
        move("sb2", "E4", to="E3"),                                    # 5 E3 holds an input: refused
        move("sb2", "E4", to="E3", move_to="E1"),                      # 6 not the element moved
        move("sb2", "E4", to="E3", move_to="E4", clear=True),          # 7 both
        move("sb2", "E4", to="Team B", move_to="E4"),                  # 8 a total already
        move("sb2", "E1", **{"from": "Team A"}, move_to="E1"),        # 9 no to
        move("sb2", "Team A", to="E3", move_to="Team A"),              # 10 a total cannot hold them
        move("sb2", "E1", to="E3", move_to="E1"),                      # 11 E1 holds a value there
        move("sb2", "E4", to="E3", clear="yes"),                       # 12
        move("sb2", "E4", to="E3", move_to="E4"),                      # 13 moved
        fte("E3", "E4", "Team B", sandbox="sb2"),                      # 14
        write("sb2", "E4", "3"),                                       # 15 an edit after the move
        ("refresh_sandbox", {"sandbox": "sb2"}),                       # 16 the edit stays
        fte("E3", "E4", "Team B", sandbox="sb2"),                      # 17
        ("diff_sandbox", {"sandbox": "sb2"}),
        ("commit_sandbox", {"sandbox": "sb2"}),                        # 19
        fte("E3", "E4", "Team B"),                                     # 20
        ("create_sandbox", {"name": "written"}),                       # 21: sb3
        write("sb3", "E1", "2"),
        move("sb3", "E1", **{"from": "Team A"}, to="E2", move_to="E1"),  # 23 sb3 wrote E1: refused
        move("sb3", "E1", **{"from": "Team A"}, to="E2", clear=True),    # 24 E2's input cleared
        fte("E1", "E2", "Team A", sandbox="sb3"),                      # 25
        ("commit_sandbox", {"sandbox": "sb3"}),                        # 26
        fte("E1", "E2", "Team A"),                                     # 27
        ("create_sandbox", {"name": "new2"}), add("sb4", "E6"), ("commit_sandbox", {"sandbox": "sb4"}),
        ("create_sandbox", {"name": "late"}),                          # 31: sb5
        move("sb5", "E6", to="E4", move_to="E6"),                      # 32
        ("create_sandbox", {"name": "other"}), write("sb6", "E6", "7"), ("commit_sandbox", {"sandbox": "sb6"}),
        ("refresh_sandbox", {"sandbox": "sb5"}),                       # 36 E6 holds a value now: refused
        ("discard_sandbox", {"sandbox": "sb5"}),
        ("create_sandbox", {"name": "undo", "revert_version": 3}),     # 38: sb7 reverts sb3's commit
        ("commit_sandbox", {"sandbox": "sb7"}),
        fte("E1", "E2", "Team A"),                                     # 40
        ("describe_model", {"dimension": "Employee"}),
    ]


ERRORS = [5, 6, 7, 8, 9, 10, 11, 12, 23, 36]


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

    def problem(i):
        return out[i][2]["problem"]

    assert values(0) == ["1.00", "1.00", "1.00"]
    assert "holds 1 input" in problem(5) and out[5][2]["valid_options"] == ["Payroll: Budget, Jul-26, E3, CC1, FTE"]
    assert "not the element moved" in problem(6) and out[6][2]["valid_options"] == ["E4"]
    assert "not both" in problem(7)
    assert "a total already" in problem(8)
    assert "go with to" in problem(9)
    assert "'Team A' is a total" in problem(10)
    assert "'E1' already holds 1 value" in problem(11) and out[11][2]["valid_options"] == ["Payroll: Budget, Jul-26, E1, CC1, FTE"]
    assert "clear must be true or false" in problem(12)
    assert out[13][2]["totals_changed"] == ["All Employees", "Team B", "E3"]
    assert values(14) == ["1.00", "1.00", "1.00"]
    assert values(17) == ["3.00", "3.00", "3.00"]
    assert out[19][2]["version"] == 2
    assert values(20) == values(17)
    assert "has written 1 cell of 'E1'" in problem(23)
    assert values(25) == ["2.00", "2.00", "2.00"]
    assert out[26][2]["version"] == 3
    assert values(27) == values(25)
    assert "'E6' already holds 1 value" in problem(36)
    assert values(40) == ["1.00", "1.00", "2.00"]  # E1 back under Team A beside E2, both 1, E2 a leaf again


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_kept_through_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    s = RustServer(binary, engine, durable=True)
    try:
        for tool, args in calls()[:21]:
            run(s, tool, args)
        tool, args = fte("E3", "E4", "Team B")
        before = [c["value"] for c in run(s, tool, args)["cells"]]
    finally:
        s.close()
    assert before == ["3.00", "3.00", "3.00"]
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in run(s, tool, args)["cells"]] == before, checkpoint
        finally:
            s.close()


# ----- G3: a total made a leaf keeps its values (keep_value) -------------------------------------

def teams(*employees, sandbox=None, measure="FTE"):
    cells = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": measure} for e in employees]
    return ("read_cells", {"cube": "Payroll", "cells": cells, **({"sandbox": sandbox} if sandbox else {})})


def keep_calls():
    out = move("sb1", "E3", **{"from": "Team B"}, to="Team A")
    return [
        teams("Team B", "Team A", "All Employees"),                     # 0
        ("create_sandbox", {"name": "keep"}),                          # 1: sb1
        (out[0], {**out[1], "keep_value": "yes"}),                     # 2
        move("sb1", "E3", to="Team A", keep_value=True),               # 3 no from
        move("sb1", "E1", **{"from": "Team A"}, to="Team B", keep_value=True),  # 4 Team A keeps E2
        move("sb1", "E3", **{"from": "Team B"}, to="Team B", weight=2, keep_value=True),  # 5 a reweight
        (out[0], {**out[1], "keep_value": True}),                      # 6 kept
        teams("Team B", "Team A", "All Employees", sandbox="sb1"),     # 7
        teams("Team B", sandbox="sb1", measure="Gross Salary"),        # 8 the rule's, left to it
        ("diff_sandbox", {"sandbox": "sb1"}),
        ("undo_structure", {"sandbox": "sb1"}),                        # 10 the kept value goes with the move
        teams("Team B", "Team A", "All Employees", sandbox="sb1"),     # 11
        ("diff_sandbox", {"sandbox": "sb1"}),                          # 12
        (out[0], {**out[1], "keep_value": True}),
        ("commit_sandbox", {"sandbox": "sb1"}),                        # 14
        teams("Team B", "Team A", "All Employees"),                    # 15
        ("create_sandbox", {"name": "undo", "revert_version": 1}),     # 16: sb2
        teams("Team B", "Team A", "All Employees", sandbox="sb2"),     # 17
        ("commit_sandbox", {"sandbox": "sb2"}),                        # 18
        teams("Team B", "Team A", "All Employees", "E3"),              # 19
        ("create_sandbox", {"name": "again"}),                         # 20: sb3
        (move("sb3", "E3", **{"from": "Team B"}, to="Team A")[0], {**move("sb3", "E3", **{"from": "Team B"}, to="Team A")[1], "keep_value": True}),
        ("create_sandbox", {"name": "other"}), write("sb4", "E3", "5"), ("commit_sandbox", {"sandbox": "sb4"}),
        ("refresh_sandbox", {"sandbox": "sb3"}),                       # 25
        teams("Team B", "Team A", "E3", sandbox="sb3"),                # 26 the kept value as read at the move
        ("commit_sandbox", {"sandbox": "sb3"}),                        # 27
        teams("Team B", "Team A", "All Employees", "E3"),              # 28
        ("describe_model", {"dimension": "Employee"}),
    ]


KEEP_ERRORS = [2, 3, 4, 5]


def test_keep_reference_answers(tmp_path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(keep_calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((tool, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == KEEP_ERRORS, [(i, out[i][0], out[i][2].get("problem")) for i in range(len(out)) if out[i][1] != (i in KEEP_ERRORS)]

    def values(i):
        return [c["value"] for c in out[i][2]["cells"]]

    assert values(0) == ["1.00", "2.00", "3.00"]
    assert "keep_value must be true or false" in out[2][2]["problem"]
    assert "goes with from" in out[3][2]["problem"]
    assert "'Team A' stays a total (it has E2)" in out[4][2]["problem"]
    assert "'Team B' stays a total." in out[5][2]["problem"]
    assert out[6][2]["values_kept"] == 1 and out[6][2]["values_left_to_rules"] == 1
    assert values(7) == ["1.00", "3.00", "4.00"] and values(8) == [None]
    assert values(11) == values(0) and out[12][2]["changed_inputs"] == 0
    assert out[14][2]["version"] == 1 and out[14][2]["cells_changed"] == 1  # the kept input is recorded, so the revert takes it back
    assert values(15) == values(7)
    assert values(17) == values(0) and out[18][2]["version"] == 2
    assert values(19) == ["1.00", "2.00", "3.00", "1.00"]
    assert values(26) == ["1.00", "7.00", "5.00"]
    assert values(28) == ["1.00", "7.00", "8.00", "5.00"]


def test_keep_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), keep_calls(), guard=False)


def test_keep_kept_through_a_restart(binary, tmp_path):  # noqa: F811
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path / "m"))

    def run(server, tool, args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(out["result"]["content"][0]["text"])

    tool, args = teams("Team B", "Team A", "All Employees", "E3")
    s = RustServer(binary, engine, durable=True)
    try:
        for t, a in keep_calls():
            run(s, t, a)
        before = [c["value"] for c in run(s, tool, args)["cells"]]
    finally:
        s.close()
    assert before == ["1.00", "7.00", "8.00", "5.00"]
    for checkpoint in (False, True):
        if checkpoint:
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        s = RustServer(binary, engine, durable=True)
        try:
            assert [c["value"] for c in run(s, tool, args)["cells"]] == before, checkpoint
        finally:
            s.close()


# ----- G4: a leaf that becomes a total twice in one sandbox --------------------------------------

def under(sandbox, leaf, name, **a):
    return ("add_elements", {"sandbox": sandbox, "dimension": "Employee", "elements": [name], "under": leaf, **a})


def twice_calls():
    return [
        teams("E3", "Team B", "All Employees"),                        # 0
        ("create_sandbox", {"name": "twice"}),                         # 1: sb1
        under("sb1", "E3", "E3a", move_to="E3a"),                      # 2 E3 a total, its inputs on E3a
        under("sb1", "E3a", "E3b"),                                    # 3 E3a (new here) holds them: refused
        under("sb1", "E3a", "E3b", move_to="E3b"),                     # 4 on to E3b
        teams("E3", "E3a", "E3b", "Team B", "All Employees", sandbox="sb1"),  # 5
        ("diff_sandbox", {"sandbox": "sb1"}),                          # 6
        ("undo_structure", {"sandbox": "sb1"}),                        # 7 back on E3a
        teams("E3a", "Team B", sandbox="sb1"),                         # 8
        under("sb1", "E3a", "E3b", clear=True),                        # 9 cleared instead
        teams("E3a", "E3b", "Team B", sandbox="sb1"),                  # 10
        ("undo_structure", {"sandbox": "sb1"}), under("sb1", "E3a", "E3b", move_to="E3b"),
        ("commit_sandbox", {"sandbox": "sb1"}),                        # 13 v1
        teams("E3", "E3a", "E3b", "Team B", "All Employees"),          # 14
        # a leaf new in the sandbox that holds a write
        ("create_sandbox", {"name": "fresh"}),                         # 15: sb2
        ("add_elements", {"sandbox": "sb2", "dimension": "Employee", "elements": ["E6"], "under": "Team A"}),
        write("sb2", "E6", "4"),                                       # 17
        under("sb2", "E6", "E6a"),                                     # 18 refused
        under("sb2", "E6", "E6a", move_to="E6a"),                      # 19
        teams("E6", "E6a", "Team A", sandbox="sb2"),                   # 20
        ("commit_sandbox", {"sandbox": "sb2"}),                        # 21 v2
        teams("E6", "E6a", "Team A"),                                  # 22
        # a total keep_value made a leaf, grown again in the same sandbox
        ("create_sandbox", {"name": "kept"}),                          # 23: sb3
        (move("sb3", "E3", **{"from": "Team B"}, to="Team A")[0], {**move("sb3", "E3", **{"from": "Team B"}, to="Team A")[1], "keep_value": True}),
        teams("Team B", sandbox="sb3"),                                # 25
        under("sb3", "Team B", "B1"),                                  # 26 refused: the kept value
        under("sb3", "Team B", "B1", move_to="B1"),                    # 27
        teams("Team B", "B1", "Team A", "All Employees", sandbox="sb3"),  # 28
        ("commit_sandbox", {"sandbox": "sb3"}),                        # 29 v3
        teams("Team B", "B1", "Team A", "All Employees"),              # 30
        ("create_sandbox", {"name": "back", "revert_version": 1}),     # 31: sb4
        teams("E3", "Team B", "All Employees", sandbox="sb4"),         # 32
        ("commit_sandbox", {"sandbox": "sb4"}),                        # 33
        teams("E3", "Team B", "All Employees"),                        # 34
        # the sandbox's own write on a leaf it grows: kept through later operations and the commit
        ("create_sandbox", {"name": "mine"}),                          # 35: sb5
        write("sb5", "E1", "9"),
        under("sb5", "E1", "E1a", move_to="E1a"),                      # 37
        ("add_elements", {"sandbox": "sb5", "dimension": "Employee", "elements": ["Z"], "under": "Team A"}),  # 38 a replay
        teams("E1", "E1a", sandbox="sb5"),                             # 39
        ("diff_sandbox", {"sandbox": "sb5"}),                          # 40
        ("commit_sandbox", {"sandbox": "sb5"}),                        # 41
        teams("E1", "E1a", "Team A"),                                  # 42
        ("describe_model", {"dimension": "Employee"}),
    ]


TWICE_ERRORS = [3, 18, 26]


def test_twice_reference_answers(tmp_path):
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m"))
    server = mcp_server.Server(Api(model, data))
    out = []
    for i, (tool, args) in enumerate(twice_calls()):
        r = json.loads(mcp_server._dumps(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})))
        out.append((tool, r["result"]["isError"], json.loads(r["result"]["content"][0]["text"])))
    errors = [i for i, (_, e, _) in enumerate(out) if e]
    assert errors == TWICE_ERRORS, [(i, out[i][0], out[i][2].get("problem")) for i in range(len(out)) if out[i][1] != (i in TWICE_ERRORS)]

    def values(i):
        return [c["value"] for c in out[i][2]["cells"]]

    e3, team_b, total = values(0)
    assert e3 is not None
    for i in (3, 18, 26):
        assert "a total cannot hold input" in out[i][2]["problem"], out[i][2]
    assert values(5) == [e3, e3, e3, team_b, total]
    assert values(8) == [e3, team_b]
    assert values(10)[:2] == [None, None]
    assert out[13][2]["version"] == 1 and values(14) == values(5)
    assert values(20)[:2] == ["4.00", "4.00"] and values(22) == values(20)
    assert values(25) == [team_b] and values(28)[:2] == [team_b, team_b]
    assert values(30) == values(28)
    assert out[33][2]["version"] == 4
    assert values(39) == ["9.00", "9.00"] and values(42)[:2] == ["9.00", "9.00"]


def test_twice_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), twice_calls(), guard=False)


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("mix", ["all", "adds and moves"])
def test_outlines_follow_a_rebuild(tmp_path, seed, mix):
    """_Outlines (G4) answers, at every step of random structure operations, what building the
    dimension from the document at that step answers, for every element."""
    import random
    from niisa_ref.api import Api, _Outlines
    from niisa_ref.data import load_model_dir
    from niisa_ref.model import normalise, outline_dimension
    from niisa_ref.structure import document_with
    rng = random.Random(seed)
    api = Api(*load_model_dir(model_dir(tmp_path / "m")))
    sb = api.create_sandbox()["sandbox"]
    made = 0
    kinds = ["add", "add", "move", "move", "share", "out", "delete", "rename"] if mix == "all" else ["add", "move", "move", "move", "share", "out"]
    for _ in range(60):
        dim = api._model(sb).dimensions["Employee"]
        names = [e.name for e in dim.elements if not e.deleted]
        kind = rng.choice(kinds)
        a, b = rng.choice(names), rng.choice(names)
        parents = [dim.elements[p].name for p, _ in dim.resolve(a).parents] or names
        leaf_b = dim.resolve(b).is_leaf
        clear = True if leaf_b else None
        try:
            if kind == "add":
                made += 1
                lines = [f"N{made}"] + ([f"  N{made}k"] if rng.random() < 0.3 else [])
                api.add_elements("Employee", lines, sandbox=sb, under=a if rng.random() < 0.8 else None, clear=True if rng.random() < 0.5 else None)
            elif kind == "move":
                api.move_element("Employee", a, sandbox=sb, from_parent=rng.choice(parents), to_parent=b, clear=clear)
            elif kind == "share":
                api.move_element("Employee", a, sandbox=sb, to_parent=b, clear=clear)
            elif kind == "out":
                api.move_element("Employee", a, sandbox=sb, from_parent=rng.choice(parents))
            elif kind == "delete":
                api.delete_element("Employee", a, sandbox=sb)
            else:
                made += 1
                api.rename("element", a, f"R{made}", sandbox=sb, dimension="Employee")
        except Exception:
            continue  # refused: nothing changed
    ops = list(api.sandboxes[sb].structure)
    outlines = _Outlines(api.model, api.document, ops)
    for i, op in enumerate(ops + [{"op": "end"}]):
        doc = document_with(api.document, [{k: v for k, v in o.items() if k != "was"} for o in ops[:i]])
        spec = next(d for d in doc["dimensions"] if normalise(d["name"]) == "employee")
        dim = outline_dimension(spec)
        for e in dim.elements:
            if not e.deleted:
                assert outlines.is_leaf(i, "Employee", e.name) == e.is_leaf, (seed, i, e.name, ops[:i])
        outlines.step(op)


def random_calls(tmp_path, seed, steps=50):
    """Random adds and moves through the reference (with writes on leaves first), as the calls
    made, for both engines: whatever grows, is refused or moves inputs must match."""
    import random
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    rng = random.Random(seed)
    api = Api(*load_model_dir(model_dir(tmp_path / "ref")))
    calls = [("create_sandbox", {"name": "rnd"})]
    sb = api.create_sandbox(name="rnd")["sandbox"]
    made = 0
    for _ in range(steps):
        dim = api._model(sb).dimensions["Employee"]
        names = [e.name for e in dim.elements if not e.deleted]
        leaves = [e.name for e in dim.elements if not e.deleted and e.is_leaf]
        a, b = rng.choice(names), rng.choice(names)
        parents = [dim.elements[p].name for p, _ in dim.resolve(a).parents] or names
        kind = rng.choice(["write", "add", "move", "share", "out"])
        if kind == "write":
            call = write(sb, rng.choice(leaves), str(rng.randint(1, 9)))
        elif kind == "add":
            made += 1
            how = rng.choice([{"move_to": f"N{made}"}, {"clear": True}, {}])
            call = ("add_elements", {"sandbox": sb, "dimension": "Employee", "elements": [f"N{made}"], "under": b, **how})
        elif kind == "move":
            call = move(sb, a, **{"from": rng.choice(parents)}, to=b, **({"move_to": a} if rng.random() < 0.5 else {"clear": True}))
        elif kind == "share":
            call = move(sb, a, to=b, **({"move_to": a} if rng.random() < 0.5 else {}))
        else:
            call = move(sb, a, **{"from": rng.choice(parents)})
        calls.append(call)
        tool, args = call
        try:
            if tool == "write_cells":
                api.write_cells(cube="Payroll", cells=args["cells"], sandbox=sb)
            elif tool == "add_elements":
                api.add_elements("Employee", args["elements"], sandbox=sb, under=args["under"], move_to=args.get("move_to"), clear=args.get("clear"))
            else:
                api.move_element("Employee", args["element"], from_parent=args.get("from"), to_parent=args.get("to"), sandbox=sb,
                                 move_to=args.get("move_to"), clear=args.get("clear"))
        except Exception:
            pass
    everyone = [e.name for e in api._model(sb).dimensions["Employee"].elements if not e.deleted]
    return calls + [fte(*everyone, sandbox=sb), ("diff_sandbox", {"sandbox": sb}), ("commit_sandbox", {"sandbox": sb}), fte(*everyone)]


@pytest.mark.parametrize("seed", range(16))
def test_random_grows_rust_matches(binary, tmp_path, seed):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), random_calls(tmp_path, seed), guard=False)
