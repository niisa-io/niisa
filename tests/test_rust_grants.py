# SPDX-License-Identifier: AGPL-3.0-only
"""Element grants, security step 1a (docs/security-model.md): save_grant in a sandbox, grants in
the document, renames that carry them, deletes that take them and undos that bring them back,
subsets that carry them, commits, reverts and refusals. Both servers alike. Nothing is filtered
by grants yet."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir


def grant(sb, **kw):
    return ("save_grant", {"sandbox": sb, **kw})


def doc(sb=None):
    return ("describe_model", {**({"sandbox": sb} if sb else {}), "document": True})


def test_grants_alike(binary, tmp_path):
    d = hand_built_model_dir(tmp_path / "m")
    calls = [
        ("create_sandbox", {}),
        grant("sb1", dimension="Entity", role="APAC planners", element="au01", right="write"),
        grant("sb1", dimension="entity", role="  APAC   planners ", element="Group", right="read"),
        grant("sb1", dimension="Entity", role="APAC planners", element="AU01", right="read"),  # replaces, was the write
        grant("sb1", dimension="Account", role="Auditors", subset="#_Leaves", right="none"),
        grant("sb1", dimension="Entity", role="R", subset="S0", right="none"),  # refused: a data stage
        grant("sb1", dimension="Entity", role="R", subset="Nope", right="none"),  # refused: no such subset
        grant("sb1", dimension="Entity", role="R", element="NZ01", delete=True),  # refused: no such grant
        grant("sb1", dimension="Entity", role="R", element="NZ01", right="read", delete=True),  # refused: both
        grant("sb1", dimension="Entity", role="R", right="read"),  # refused: no target
        grant("sb1", dimension="Entity", role="R", element="NZ01", subset="#_All", right="read"),  # refused: two targets
        grant("sb1", dimension="Entity", role="", element="NZ01", right="read"),  # refused: no role
        grant("sb1", dimension="Entity", role="R", element="NZ01", right="admin"),  # refused: not a right
        grant("sb1", dimension="Entity", role="R", element="NZ01"),  # refused: no right
        grant("sb1", dimension="Entity", role="R", element="Nowhere", right="read"),  # refused: no such element
        grant("sb1", dimension="Nope", role="R", element="NZ01", right="read"),  # refused: no such dimension
        ("save_grant", {"dimension": "Entity", "role": "R", "element": "NZ01", "right": "read"}),  # refused: no sandbox
        grant("sb1", dimension="Entity", role="R", element="NZ01", right="read", op_id="g1"),
        grant("sb1", dimension="Entity", role="R", element="NZ01", right="read", op_id="g1"),  # replayed
        ("add_elements", {"sandbox": "sb1", "dimension": "Entity", "under": "Group", "elements": ["FJ01"]}),
        grant("sb1", dimension="Entity", role="R", element="fj01", right="write"),
        doc("sb1"),
        ("diff_sandbox", {"sandbox": "sb1"}),
        ("validate_sandbox", {"sandbox": "sb1"}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        doc(),
        # a rename carries a grant; a delete takes it; the undo brings it back
        ("create_sandbox", {}),
        ("rename", {"sandbox": "sb2", "kind": "element", "dimension": "Entity", "from": "FJ01", "to": "FJ-01"}),
        doc("sb2"),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("create_sandbox", {}),
        ("delete_element", {"sandbox": "sb3", "dimension": "Entity", "element": "FJ-01"}),
        doc("sb3"),
        ("commit_sandbox", {"sandbox": "sb3"}),
        doc(),
        ("create_sandbox", {"revert_version": 3}),
        doc("sb4"),
        ("commit_sandbox", {"sandbox": "sb4"}),
        doc(),
        # a subset that carries a grant is not deleted, nor given a data stage
        ("create_sandbox", {}),
        ("save_subset", {"sandbox": "sb5", "dimension": "Entity", "name": "Kiwis", "definition": {"picklist": {"elements": ["NZ01"], "mode": "only"}}}),
        grant("sb5", dimension="Entity", role="R", subset="kiwis", right="read"),
        ("save_subset", {"sandbox": "sb5", "dimension": "Entity", "name": "Kiwis", "delete": True}),
        ("save_subset", {"sandbox": "sb5", "dimension": "Entity", "name": "Kiwis",
                         "definition": {"hierarchy": {"below": "Group", "leaves": True}, "data": {"cube": "Finance", "cell": {
                             "Account": "Sales", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}, "top": 1}}}),
        grant("sb5", dimension="Entity", role="R", subset="Kiwis", delete=True),
        ("save_subset", {"sandbox": "sb5", "dimension": "Entity", "name": "Kiwis", "delete": True}),
        doc("sb5"),
        ("commit_sandbox", {"sandbox": "sb5"}),
        doc(),
        ("create_sandbox", {"revert_version": 1}),
        doc("sb6"),
        ("discard_sandbox", {"sandbox": "sb6"}),
    ]
    check_parity(binary, d, calls, guard=False)


def test_grants_survive_a_restart(binary, tmp_path):
    import json
    import signal

    from niisa_ref.export import export_dir
    from test_rust_server import RustServer

    engine = export_dir(hand_built_model_dir(tmp_path / "m"))

    def call(s, tool, args, i=[0]):  # noqa: B006 (a counter)
        i[0] += 1
        r = s.handle({"jsonrpc": "2.0", "id": i[0], "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(r["result"]["content"][0]["text"])

    def grants(s):
        d = call(s, "describe_model", {"document": True})["document"]
        return {x["name"]: x.get("grants") for x in d["dimensions"] if x.get("grants")}

    s = RustServer(binary, engine, durable=True, stderr_path=tmp_path / "1.err")
    sb = call(s, "create_sandbox", {})["sandbox"]
    call(s, "save_grant", {"sandbox": sb, "dimension": "Entity", "role": "R", "element": "AU01", "right": "write"})
    call(s, "save_grant", {"sandbox": sb, "dimension": "Account", "role": "R", "subset": "#_Leaves", "right": "read"})
    assert call(s, "commit_sandbox", {"sandbox": sb})["version"] == 1
    sb = call(s, "create_sandbox", {})["sandbox"]
    call(s, "save_grant", {"sandbox": sb, "dimension": "Entity", "role": "R", "element": "AU01", "right": "none"})
    call(s, "save_grant", {"sandbox": sb, "dimension": "Account", "role": "R", "subset": "#_Leaves", "delete": True})
    assert call(s, "commit_sandbox", {"sandbox": sb})["version"] == 2
    before = grants(s)
    assert before == {"Entity": [{"role": "R", "element": "AU01", "right": "none"}]}
    s.proc.send_signal(signal.SIGKILL)
    s.proc.wait()
    s = RustServer(binary, engine, durable=True, stderr_path=tmp_path / "2.err")
    assert grants(s) == before
    s.close()
    s = RustServer(binary, engine, durable=True, stderr_path=tmp_path / "3.err")  # from the kept structure replay
    assert grants(s) == before
    sb = call(s, "create_sandbox", {"revert_version": 2})["sandbox"]
    call(s, "commit_sandbox", {"sandbox": sb})
    assert grants(s) == {"Entity": [{"role": "R", "element": "AU01", "right": "write"}], "Account": [{"role": "R", "subset": "#_Leaves", "right": "read"}]}
    s.close()


import pytest  # noqa: E402


@pytest.mark.parametrize("seed", range(6))
def test_rights_worked_out_alike(binary, tmp_path, seed):
    """Step 1b: each role's right per element, from random grants over dimensions where an element
    has several parents (graph): allow-lists, inheritance through any parent, the nearest granted
    ancestor, the highest at the same distance, subsets, roles with no grant. Both servers alike,
    in a sandbox and after the commit."""
    import random

    from niisa_ref.data import load_model_dir

    d = hand_built_model_dir(tmp_path / "m", graph=True)
    model, _ = load_model_dir(d)
    rng = random.Random(seed)
    calls = [("create_sandbox", {})]
    dims = {}
    for name in ("Time", "Department", "Entity"):
        dim = model.dimensions[name]
        names = [e.name for e in dim.elements if not e.deleted]
        dims[name] = names
        subsets = [n for n, x in model.dimensions[name].subsets.items() if getattr(x, "scope", "shared") == "shared" and getattr(x, "data", None) is None][:3]
        for role in ("A", "B", "C"):
            for _ in range(rng.randint(0, 6)):
                target = {"subset": rng.choice(subsets)} if subsets and rng.random() < 0.2 else {"element": rng.choice(names)}
                calls.append(grant("sb1", dimension=name, role=role, right=rng.choice(["none", "read", "write"]), **target))
    for name, names in dims.items():
        calls.append(("check_rights", {"sandbox": "sb1", "dimension": name, "roles": ["A", "b", " C ", "Nobody"], "elements": names}))
    calls.append(("commit_sandbox", {"sandbox": "sb1"}))
    for name, names in dims.items():
        calls.append(("check_rights", {"dimension": name, "roles": ["A", "B", "C"], "elements": names}))
        calls.append(("check_rights", {"dimension": name, "roles": ["A"]}))
    calls += [
        ("check_rights", {"dimension": "Time", "roles": []}),
        ("check_rights", {"dimension": "Time", "roles": "A"}),
        ("check_rights", {"dimension": "Time", "roles": ["A"] * 21}),
        ("check_rights", {"dimension": "Time", "roles": ["A"], "elements": "Jan"}),
        ("check_rights", {"dimension": "Time", "roles": ["A"], "elements": ["Nowhere"]}),
        ("check_rights", {"dimension": "Nope", "roles": ["A"]}),
        ("check_rights", {"sandbox": "sb9", "dimension": "Time", "roles": ["A"]}),
    ]
    check_parity(binary, d, calls, guard=False)


def test_rights_match_the_slow_way(tmp_path):
    """The reference's element_rights against the rules worked out the slow way, per element:
    every ancestor at every distance (breadth first), the nearest granted one, the highest at the
    same distance; named directly wins; no grant reached is none."""
    import random

    from niisa_ref.data import load_model_dir
    from niisa_ref.grants import LEVEL, element_rights

    model, _ = load_model_dir(hand_built_model_dir(tmp_path / "m", graph=True))
    for seed in range(200):
        rng = random.Random(seed)
        dim = model.dimensions[rng.choice(["Time", "Department", "Entity"])]
        live = [e for e in dim.elements if not e.deleted]
        grants = [{"role": rng.choice(["A", "B"]), "element": rng.choice(live).name, "right": rng.choice(["none", "read", "write"])}
                  for _ in range(rng.randint(1, 6))]
        got = element_rights(dim, grants, "A", lambda name: [])
        mine = [(i, g) for i, g in enumerate(grants) if g["role"] == "A"]
        if not mine:
            assert got is None
            continue
        direct = {}
        for i, g in mine:
            e = dim.resolve(g["element"]).id
            if e not in direct or LEVEL[g["right"]] > direct[e]:
                direct[e] = LEVEL[g["right"]]
        for el in live:
            want, frontier, seen = 0, [el.id], {el.id}
            while frontier:
                hits = [direct[e] for e in frontier if e in direct]
                if hits:
                    want = max(hits)
                    break
                nxt = []
                for e in frontier:
                    for p, _ in dim.elements[e].parents:
                        if p not in seen:
                            seen.add(p)
                            nxt.append(p)
                frontier = nxt
            assert got[el.id][0] == want, (seed, dim.name, el.name, grants)
