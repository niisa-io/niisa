# SPDX-License-Identifier: AGPL-3.0-only
"""niisa compile into an engine directory holding commits (stage plan 8a.2, F10).

An additive change keeps every commit: the model compiles with the directory's ledger, so the
ids its data files and commit log use stay valid, and a restarted server serves the committed
values beside the new structure. Any other change is refused, naming each change, and leaves
the directory as it was; so is a rule that would calculate a committed input. The Python
exporter refuses such a directory and points at niisa compile."""

import hashlib
import json
import shutil
import subprocess

import pytest

from niisa_ref.errors import NiisaError
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import committed, dumped, message, run  # noqa: F401 (committed is a fixture)
from test_rust_server import RustServer, hand_built_model_dir
from test_rust_server_writes import body_of


def doc_of(model_dir):
    return json.loads((model_dir / "model.json").read_text())


def save(model_dir, doc):
    (model_dir / "model.json").write_text(json.dumps(doc))


def dim(doc, name):
    return next(d for d in doc["dimensions"] if d["name"] == name)


def files(engine_dir):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(engine_dir.iterdir()) if p.is_file()}


def compile_json(binary, model_dir, engine_dir, ok=True):
    r = run(binary, "compile", model_dir, "--out", engine_dir, ok=ok)
    return json.loads(r.stdout) if ok else json.loads(r.stderr.strip().splitlines()[-1])


def read(binary, engine_dir, tmp_path, cube, cells):
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "read-err.txt")
    try:
        return body_of(server.handle(message(1, "read_cells", {"cube": cube, "cells": cells})))
    finally:
        server.close()


def element_names(engine_dir):
    return {d["name"]: [e["name"] for e in d["elements"]] for d in json.loads((engine_dir / "model.json").read_text())["dims"]}


def test_unchanged_model_keeps_commits(binary, tmp_path, committed):
    model_dir, engine_dir, cell = committed
    report = compile_json(binary, model_dir, engine_dir)
    assert report["commits_kept"] == 2 and report["new_cubes"] == []
    assert float(dumped(binary, engine_dir, tmp_path, cell)) == 4321
    assert float(read(binary, engine_dir, tmp_path, "Finance", [cell])["cells"][0]["value"]) == 4321


def additive(doc):
    """Additions of every kind: an element in the middle of an outline, a new total over existing
    elements, a new dimension, attributes and a new cube with its data."""
    entity = dim(doc, "Entity")
    legal = entity["hierarchies"]["Legal"]
    legal.insert(legal.index("  AU01") + 1, "  SG01")
    entity["hierarchies"]["Regions"] = ["Asia Pacific", "  AU01", "  NZ01", "  SG01"]
    entity["attributes"] = {"Code": {"kind": "alias"}}
    entity["elements"] = {"SG01": {"attributes": {"Code": "SG"}}, "AU01": {"attributes": {"Code": "AU"}}}
    doc["dimensions"].insert(0, {"name": "Version", "elements": ["Base", "Stretch"]})
    doc["cubes"].insert(0, {"name": "Targets", "dimensions": ["Version", "Entity"]})
    return doc


def test_additive_change_keeps_commits(binary, tmp_path, committed):
    model_dir, engine_dir, cell = committed
    before = element_names(engine_dir)
    save(model_dir, additive(doc_of(model_dir)))
    (model_dir / "data" / "Targets.csv").write_text("Version,Entity,value\nBase,SG01,7\nStretch,AU01,9\n")
    report = compile_json(binary, model_dir, engine_dir)
    assert report["commits_kept"] == 2
    assert report["new_cubes"] == ["Targets", "#_Entity"]
    after = element_names(engine_dir)
    for name, elements in before.items():  # every name keeps its id; new ones follow
        assert after[name][:len(elements)] == elements, name
    assert after["Entity"][len(before["Entity"]):] == ["SG01", "Asia Pacific"]
    assert float(read(binary, engine_dir, tmp_path, "Finance", [cell])["cells"][0]["value"]) == 4321
    targets = read(binary, engine_dir, tmp_path, "Targets", [{"Version": "Base", "Entity": "SG"}, {"Version": "Stretch", "Entity": "Asia Pacific"}])
    assert [float(c["value"]) for c in targets["cells"]] == [7, 9]
    # New elements take writes, and the commit survives a restart beside the old ones.
    new_cell = dict(cell, Entity="SG01")
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "w.txt")
    body = body_of(server.handle(message(1, "write_cells", {"cube": "Finance", "cells": [{"cell": new_cell, "value": "55"}]})))
    assert body["committed_version"] == 3, body
    server.close()
    values = read(binary, engine_dir, tmp_path, "Finance", [cell, new_cell])["cells"]
    assert [float(c["value"]) for c in values] == [4321, 55]


def test_attribute_values_for_new_elements_are_added(binary, tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m", attributes=True)
    engine_dir = export_dir(model_dir)
    doc = doc_of(model_dir)
    attrs = {n: a for d in doc["dimensions"] for n, a in (d.get("attributes") or {}).items() if a.get("kind") == "alias"}
    owner = next(d for d in doc["dimensions"] if any(a.get("kind") == "alias" for a in (d.get("attributes") or {}).values()))
    alias = next(n for n, a in owner["attributes"].items() if a["kind"] == "alias")
    leaf = next(iter(json.loads((engine_dir / "model.json").read_text())["dims"][[d["name"] for d in doc["dimensions"]].index(owner["name"])]["elements"]))["name"]
    # Commit an alias change through the server: the compile must keep it, not the document's value.
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "a.txt")
    cube = "#_" + owner["name"]
    body = body_of(server.handle(message(1, "write_cells", {"cube": cube, "cells": [{"cell": {owner["name"]: leaf, cube + "_": alias}, "value": "Committed Alias"}]})))
    assert body.get("committed_version") == 1, body
    server.close()
    first = next(iter(owner["hierarchies"].values()))
    owner["hierarchies"][next(iter(owner["hierarchies"]))] = first + ["  Brand New"]
    owner.setdefault("elements", {})
    if isinstance(owner["elements"], list):
        owner["elements"] = {e: {} for e in owner["elements"]}
    owner["elements"]["Brand New"] = {"attributes": {alias: "BN"}}
    save(model_dir, doc)
    report = compile_json(binary, model_dir, engine_dir)
    assert any(d.get("attribute_cells_added") == 1 for d in report["data"]), report
    assert any("not applied again" in w for w in report.get("warnings", [])) or not attrs
    got = read(binary, engine_dir, tmp_path, cube, [{owner["name"]: "BN", cube + "_": alias}, {owner["name"]: "Committed Alias", cube + "_": alias}])
    assert [c["value"] for c in got["cells"]] == ["BN", "Committed Alias"]
    # An alias that clashes with a committed one is refused, and nothing is written.
    owner["elements"]["Another"] = {"attributes": {alias: "Committed Alias"}}
    owner["hierarchies"][next(iter(owner["hierarchies"]))].append("  Another")
    save(model_dir, doc)
    snapshot = files(engine_dir)
    err = compile_json(binary, model_dir, engine_dir, ok=False)
    assert err["error"] == "ModelError" and "Committed Alias" in err["problem"], err
    assert files(engine_dir) == snapshot


REFUSED = {
    "element removed": (lambda d: dim(d, "Account")["hierarchies"]["Statistics"].remove("  Visits"),
                        ["'Visits' is no longer under 'Statistics' in 'Account'.", "Element 'Visits' of 'Account' was removed."]),
    "leaf becomes a total": (lambda d: dim(d, "Time")["hierarchies"].update(Calendar=["FY", "  Jan", "    Jan W1", "  Feb"]),
                             ["Leaf 'Jan' of 'Time' became a total (of 'Jan W1')."]),
    "existing element moved": (lambda d: dim(d, "Entity")["hierarchies"].update(Legal=["Group", "  AU01", "  NZ01", "  Group 2"],
                                                                                  Other=["Group 2", "  AU01"]),
                               ["Existing element 'AU01' was placed under existing total 'Group' in 'Entity' (through new element 'Group 2')."]),
    "cube default type": (lambda d: next(c for c in d["cubes"] if c["name"] == "Finance").update(default_type="fixed(4)"),
                          ["Cube 'Finance' changed its default type from fixed(2) to fixed(4)."]),
}


@pytest.mark.parametrize("name", list(REFUSED))
def test_other_changes_are_refused_and_change_nothing(binary, tmp_path, committed, name):
    model_dir, engine_dir, cell = committed
    edit, expected = REFUSED[name]
    doc = doc_of(model_dir)
    edit(doc)
    save(model_dir, doc)
    snapshot = files(engine_dir)
    err = compile_json(binary, model_dir, engine_dir, ok=False)
    assert err["error"] == "StructureError", err
    assert err["valid_options"] == expected
    assert "8b" in err["suggestion"] and "--discard-commits" in err["suggestion"]
    assert files(engine_dir) == snapshot
    assert float(dumped(binary, engine_dir, tmp_path, cell)) == 4321


def test_rule_over_committed_input_is_refused(binary, tmp_path, committed):
    model_dir, engine_dir, cell = committed
    doc = doc_of(model_dir)
    finance = next(c for c in doc["cubes"] if c["name"] == "Finance")
    target = ", ".join(f"{k}:{v}" for k, v in cell.items() if k in ("Account", "Measure"))
    keyword = "for leaves" if doc.get("format") else "at leaf_only"
    finance["rules"] = list(finance.get("rules", [])) + [f"rule over_input {keyword}: [{target}] = 1"]
    save(model_dir, doc)
    snapshot = files(engine_dir)
    err = compile_json(binary, model_dir, engine_dir, ok=False)
    assert err["error"] == "StructureError" and "hold committed inputs" in err["problem"], err
    assert any("over_input" in o for o in err["valid_options"])
    assert files(engine_dir) == snapshot


def test_interrupted_compile_is_finished_by_compiling_again(binary, tmp_path, committed):
    model_dir, engine_dir, cell = committed
    run(binary, "checkpoint", engine_dir)  # the commits move into the data files and state.json
    state = (engine_dir / "state.json").read_bytes()
    save(model_dir, additive(doc_of(model_dir)))
    compile_json(binary, model_dir, engine_dir)
    (engine_dir / "state.json").write_bytes(state)  # as if it stopped after the model files, before the state's stamp
    r = subprocess.run([str(binary), "serve", str(engine_dir)], input="", capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "Compile the model into it again" in r.stderr
    compile_json(binary, model_dir, engine_dir)
    assert float(read(binary, engine_dir, tmp_path, "Finance", [cell])["cells"][0]["value"]) == 4321


def test_python_export_refuses_a_directory_holding_commits(committed):
    model_dir, engine_dir, _ = committed
    with pytest.raises(NiisaError) as exc:
        export_dir(model_dir, engine_dir)
    assert "niisa compile" in exc.value.to_dict()["suggestion"]


# ----- niisa model and niisa init ----------------------------------------------------------------

def sorted_lines(path):
    lines = path.read_text().splitlines()
    return [lines[0]] + sorted(lines[1:])


def test_model_round_trip(binary, tmp_path):
    """niisa model writes the current model and inputs (commits in the log and in the data files,
    attribute changes, saved subsets); compiling that gives the same model and cells again."""
    model_dir = hand_built_model_dir(tmp_path / "m", attributes=True)
    run(binary, "compile", model_dir)
    engine = model_dir / "engine"
    model = json.loads((engine / "model.json").read_text())
    cell = {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
    server = RustServer(binary, engine, durable=True, stderr_path=tmp_path / "s.txt")
    calls = [("write_cells", {"cube": "Finance", "cells": [{"cell": cell, "value": "1234.5"}]}),
             ("write_cells", {"cube": "#_Entity", "cells": [{"cell": {"Entity": "NZ01", "#_Entity_": "Code"}, "value": "Kiwi"}]}),
             ("create_sandbox", {"name": "s1"}),
             ("save_subset", {"sandbox": "s1", "dimension": "Entity", "name": "Saved One", "definition": {"hierarchy": {"below": "Group"}}}),
             ("commit_sandbox", {"sandbox": "s1"})]
    for i, (tool, args) in enumerate(calls):
        body = body_of(server.handle(message(i, tool, args)))
        assert not body.get("error"), (tool, body)
    server.close()
    run(binary, "checkpoint", engine)  # some commits in the data files, the next in the log
    server = RustServer(binary, engine, durable=True, stderr_path=tmp_path / "s2.txt")
    body = body_of(server.handle(message(9, "write_cells", {"cube": "Finance", "cells": [{"cell": dict(cell, Time="Feb"), "value": "-7"}]})))
    assert not body.get("error"), body
    server.close()

    out = tmp_path / "exported"
    report = json.loads(run(binary, "model", engine, "--out", out).stdout)
    assert report["subsets_applied"] == 1 and report["version"] == 4
    doc = json.loads((out / "model.json").read_text())
    entity = dim(doc, "Entity")
    assert entity["subsets"]["Saved One"] == {"hierarchy": {"below": "Group"}}
    assert all("attributes" not in (m or {}) for m in entity["elements"].values())  # they are in the attributes file
    assert "Kiwi" in (out / "data" / "Entity.attributes.csv").read_text()
    # Refuses to overwrite without --force.
    again = run(binary, "model", engine, "--out", out, ok=False)
    assert "--force" in json.loads(again.stderr)["suggestion"]

    run(binary, "compile", out)
    assert json.loads((out / "engine" / "model.json").read_text())["dims"] == model["dims"]
    values = read(binary, out / "engine", tmp_path, "Finance", [cell, dict(cell, Time="Feb")])["cells"]
    assert [float(c["value"]) for c in values] == [1234.5, -7]
    kiwi = read(binary, out / "engine", tmp_path, "#_Entity", [{"Entity": "Kiwi", "#_Entity_": "Code"}])["cells"]
    assert kiwi[0]["value"] == "Kiwi"
    # A fixed point: the compiled export writes the same files again.
    out2 = tmp_path / "exported2"
    run(binary, "model", out / "engine", "--out", out2)
    assert json.loads((out2 / "model.json").read_text()) == doc
    for f in sorted((out / "data").iterdir()):
        assert sorted_lines(out2 / "data" / f.name) == sorted_lines(f), f.name


def test_init_creates_an_empty_model_to_serve(binary, tmp_path):
    report = json.loads(run(binary, "init", tmp_path / "new", "--name", "Budget").stdout)
    assert json.loads((tmp_path / "new" / "model.json").read_text()) == {"format": 1, "name": "Budget", "dimensions": [], "cubes": []}
    server = RustServer(binary, tmp_path / "new" / "engine", durable=True, stderr_path=tmp_path / "i.txt")
    body = body_of(server.handle(message(1, "describe_model", {})))
    server.close()
    assert body["model"] == "Budget" and body["cubes"] == [], body
    assert report["next"].startswith("niisa serve")
    again = run(binary, "init", tmp_path / "new", ok=False)
    assert "already holds a model" in again.stderr
