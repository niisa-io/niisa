# SPDX-License-Identifier: AGPL-3.0-only
"""Model packages (roadmap, Nov 30): export_model writes a model's structure and committed input
cells as one file in the models folder's packages folder, and import_model makes a new model from
one. The Rust server answers as the reference does; a package on disk brings back every cell
exactly, on another server too; a package holding anything else is refused."""

from __future__ import annotations

import io
import json
import shutil
import tarfile

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import FTE, fte, wages

PL = {"model": "Gearshop", "cube": "P_L"}


def payroll(model="HR"):
    return ("read_slice", {"model": model, "cube": "Payroll", "rows": {"dimension": "Employee"}, "columns": {"dimension": "Month"},
                           "filter": {"Version": "Budget", "Payroll Measure": "FTE"}})


def calls():
    return [
        ("export_model", {}),  # two models: which?
        ("export_model", {"model": "HR", "file": "hr.zip"}),
        ("export_model", {"model": "HR", "file": "../hr.niisa.tar.gz"}),
        ("export_model", {"model": "HR", "file": 5}),
        ("export_model", {"model": "Nope"}),
        ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
        ("write_cells", {"model": "HR", "cube": "#_Month", "cells": [{"cell": {"Month": "Jan-27", "#_Month_": "Year"}, "value": "2026"}]}),
        ("create_sandbox", {"model": "HR", "name": "left open"}),  # not in the package
        ("write_cells", {"model": "HR", "sandbox": "sb1", "cube": "Payroll", "cells": [fte("Budget", "Aug-26", "E2", "CC2", "9")]}),
        ("export_model", {"model": "HR"}),
        ("export_model", {"model": "hr"}),  # the same file again
        ("export_model", {"model": "HR", "file": "HR plan.niisa.tar.gz"}),
        ("export_model", {"model": "Gearshop", "file": "Gearshop.niisa.tar.gz"}),  # its link reads HR
        ("import_model", {}),
        ("import_model", {"file": "Nope.niisa.tar.gz"}),
        ("import_model", {"file": "HR v2.niisa.tar.gz"}),  # HR is there
        ("import_model", {"file": "HR v2.niisa.tar.gz", "name": "../x"}),
        ("import_model", {"file": "HR v2.niisa.tar.gz", "name": "hr"}),
        ("import_model", {"file": "HR v2.niisa.tar.gz", "name": "HR copy"}),
        payroll("HR"), payroll("HR copy"),
        ("describe_model", {"model": "HR copy", "document": True}),
        ("read_cells", {"model": "HR copy", "cube": "#_Month", "cells": [{"Month": "Jan-27", "#_Month_": "Year"}]}),
        ("diff_sandbox", {"model": "HR copy", "sandbox": "sb1"}),  # sandboxes stay behind
        ("import_model", {"file": "Gearshop.niisa.tar.gz", "name": "Gearshop 2"}),
        wages(), ("read_cells", {"model": "Gearshop 2", "cube": "P_L", "cells": wages()[1]["cells"]}),
        ("describe_model", {}),
        ("discard_sandbox", {"model": "HR", "sandbox": "sb1"}),
    ]


def test_packages_match_reference(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, calls())
    finally:
        rust.close()


def call(server, tool, **args):
    out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    text = json.loads(out["result"]["content"][0]["text"])
    assert not out["result"]["isError"], text
    return text


def every_cell(server, model):
    """Every input and rule cell of every cube, by name: what a package must bring back."""
    doc = call(server, "describe_model", model=model, document=True)["document"]
    out = {}
    for cube in doc["cubes"]:
        got = call(server, "export", model=model, what="cube", name=cube["name"], rule_values=True)
        out[cube["name"]] = sorted(got["content"].splitlines()[1:])
    for dim in doc["dimensions"]:
        if dim.get("attributes"):
            got = call(server, "export", model=model, what="attributes", name=dim["name"])
            out["#_" + dim["name"]] = sorted(got["content"].splitlines()[1:])
    return doc, out


def without_attribute_values(doc):
    doc = json.loads(json.dumps(doc))
    for dim in doc["dimensions"]:
        if dim.get("attributes") and isinstance(dim.get("elements"), dict):
            for meta in dim["elements"].values():
                if isinstance(meta, dict):
                    meta.pop("attributes", None)
    return doc


def test_a_package_on_disk_brings_every_cell_back_on_another_server(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path / "a")
    s = FolderServer(binary, root, durable=True)
    try:
        call(s, "write_cells", model="HR", cube="Payroll", cells=[fte(*f) for f in FTE])
        call(s, "write_cells", model="HR", cube="#_Month", cells=[{"cell": {"Month": "Jan-27", "#_Month_": "Year"}, "value": "2026"}])
        hr_doc, hr = every_cell(s, "HR")
        gearshop = every_cell(s, "Gearshop")[1]
        assert call(s, "export_model", model="HR")["file"] == "HR v2.niisa.tar.gz"
        assert call(s, "export_model", model="Gearshop", file="Gearshop.niisa.tar.gz")["links_read"] == ["HR"]
    finally:
        s.close()
    package = root / "packages" / "HR v2.niisa.tar.gz"
    with tarfile.open(package) as t:
        names = t.getnames()
        manifest = json.loads(t.extractfile("niisa-package.json").read())
    assert names[:2] == ["niisa-package.json", "model.json"] and all(n.startswith("data/") and n.endswith(".csv") for n in names[2:])
    assert manifest["format"] == 1 and manifest["model"] == "HR" and manifest["version"] == 2 and manifest["history"] is False
    assert not [p for p in (root / "packages").iterdir() if p.name.startswith(".")]  # no temporary files left

    # another server: only a model of its own, and the packages copied in
    other, _ = folder(tmp_path / "b")
    shutil.rmtree(other / "hr")
    (other / "packages").mkdir()
    shutil.copy(package, other / "packages")
    shutil.copy(root / "packages" / "Gearshop.niisa.tar.gz", other / "packages")
    s = FolderServer(binary, other, durable=True)
    try:
        got = call(s, "import_model", file="HR v2.niisa.tar.gz")
        assert got["model"] == "HR" and got["from_version"] == 2 and "links_without_source" not in got
        doc, cells = every_cell(s, "HR")
        assert cells == hr
        assert doc == without_attribute_values(hr_doc)  # they are the attribute cube's cells, compared above
        b = call(s, "import_model", file="Gearshop.niisa.tar.gz", name="Gearshop 2")
        assert "links_without_source" not in b
        assert every_cell(s, "Gearshop 2")[1] == gearshop
    finally:
        s.close()
    # and it survives a restart
    s = FolderServer(binary, other, durable=True)
    try:
        assert every_cell(s, "HR")[1] == hr
    finally:
        s.close()


def test_a_package_alone_keeps_its_link_values(binary, tmp_path):  # noqa: F811
    """A package whose links read a model the server lacks: imported, the link cubes keep the
    values they were exported with, and the answer says which models are missing."""
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path / "a")
    s = FolderServer(binary, root, durable=True)
    try:
        call(s, "write_cells", model="HR", cube="Payroll", cells=[fte(*f) for f in FTE])
        want = call(s, "read_cells", **wages()[1])
        call(s, "export_model", model="Gearshop", file="Gearshop.niisa.tar.gz")
    finally:
        s.close()
    other, _ = folder(tmp_path / "b")
    shutil.rmtree(other / "hr")
    shutil.rmtree(other / "gearshop")
    (other / "lonely").mkdir()
    (other / "packages").mkdir()
    shutil.copytree(root / "hr", other / "lonely", dirs_exist_ok=True)  # a server needs one model to start
    shutil.copy(root / "packages" / "Gearshop.niisa.tar.gz", other / "packages")
    s = FolderServer(binary, other, durable=True)
    try:
        call(s, "rename_model", model="HR", name="Not HR")
        got = call(s, "import_model", file="Gearshop.niisa.tar.gz")
        assert got["links_without_source"] == ["HR"]
        assert call(s, "read_cells", **wages()[1])["cells"] == want["cells"]
    finally:
        s.close()


def evil(path, entries):
    with tarfile.open(path, "w:gz") as t:
        for name, body in entries:
            info = tarfile.TarInfo(name)
            info.size = len(body)
            t.addfile(info, io.BytesIO(body))


def test_a_package_holding_anything_else_is_refused(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path)
    (root / "packages").mkdir()
    manifest = json.dumps({"format": 1, "model": "Evil", "version": 1}).encode()
    model = json.dumps({"format": 1, "name": "Evil", "dimensions": [], "cubes": []}).encode()
    evil(root / "packages" / "up.niisa.tar.gz", [("niisa-package.json", manifest), ("model.json", model), ("../../escaped.csv", b"x")])
    evil(root / "packages" / "deep.niisa.tar.gz", [("niisa-package.json", manifest), ("model.json", model), ("data/a/b.csv", b"x")])
    evil(root / "packages" / "sh.niisa.tar.gz", [("niisa-package.json", manifest), ("model.json", model), ("run.sh", b"x")])
    evil(root / "packages" / "none.niisa.tar.gz", [("model.json", model)])
    evil(root / "packages" / "new.niisa.tar.gz", [("niisa-package.json", manifest.replace(b'"format": 1', b'"format": 9')), ("model.json", model)])
    (root / "packages" / "junk.niisa.tar.gz").write_bytes(b"not a package")
    evil(root / "packages" / "bit.niisa.tar.gz", [("niisa-package.json", manifest), ("model.json", model)])
    damaged = bytearray((root / "packages" / "bit.niisa.tar.gz").read_bytes())
    damaged[-6] ^= 1  # gzip's checksum of the whole no longer matches
    (root / "packages" / "bit.niisa.tar.gz").write_bytes(damaged)
    s = FolderServer(binary, root, durable=True)
    try:
        for f, why in [("up", "../../escaped.csv"), ("deep", "data/a/b.csv"), ("sh", "run.sh"), ("none", "no niisa-package.json"),
                       ("new", "package format 9"), ("junk", "not a package"), ("bit", "the package is damaged")]:
            out = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "import_model", "arguments": {"file": f"{f}.niisa.tar.gz"}}})
            assert out["result"]["isError"], f
            assert why in json.loads(out["result"]["content"][0]["text"])["problem"], (f, out)
        assert sorted(m["name"] for m in call(s, "describe_model")["models"]) == ["Gearshop", "HR"]
    finally:
        s.close()
    assert not (tmp_path / "escaped.csv").exists() and not (root.parent / "escaped.csv").exists()
    assert not (root / "Evil").exists() and not [p for p in root.iterdir() if p.name.startswith(".import")]


def raw(base, path, data, token, kind="application/json"):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(base + path, data=data, method="POST", headers={"Content-Type": kind, "X-Niisa-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_the_explorer_downloads_and_uploads_packages(binary, tmp_path):  # noqa: F811
    """The server page's Package… and Import package… (Nov 30): export_model, then the file comes
    down whole; a file goes up into the packages folder (never replacing one: a second gets
    '(2)'), then import_model makes the model. Only package names, and the token, are taken."""
    import os
    import socket
    import subprocess
    import urllib.parse
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = "p" * 32
    proc = subprocess.Popen([str(binary), "serve", str(root), "--models", "--ui", str(port)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, "NIISA_UI_TOKEN": token})
    base = f"http://127.0.0.1:{port}"
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}) + "\n")
        proc.stdin.flush()
        proc.stdout.readline()  # the server answers: the UI is up
        ui = lambda tool, args: json.loads(raw(base, "/call", json.dumps({"tool": tool, "arguments": args}).encode(), token)[1])
        made = ui("export_model", {"model": "HR"})
        assert made["ok"], made
        file = made["result"]["file"]
        status, body = raw(base, "/package/download", json.dumps({"file": file}).encode(), token)
        assert status == 200 and body == (root / "packages" / file).read_bytes()
        assert raw(base, "/package/download", json.dumps({"file": "../hr/model.json"}).encode(), token)[0] == 400
        assert raw(base, "/package/download", json.dumps({"file": "none.niisa.tar.gz"}).encode(), token)[0] == 404
        assert raw(base, "/package/download", json.dumps({"file": file}).encode(), "wrong" * 8)[0] == 403
        up = lambda name, data, tok=token: raw(base, "/package/upload?file=" + urllib.parse.quote(name), data, tok, "application/gzip")
        assert up("evil.sh", body)[0] == 400
        assert up("../x.niisa.tar.gz", body)[0] == 400
        assert up("HR given.niisa.tar.gz", body, "wrong" * 8)[0] == 403
        s1, r1 = up("HR given.niisa.tar.gz", body)
        s2, r2 = up("HR given.niisa.tar.gz", body)
        assert (s1, s2) == (200, 200)
        assert json.loads(r1)["file"] == "HR given.niisa.tar.gz" and json.loads(r2)["file"] == "HR given (2).niisa.tar.gz"
        assert (root / "packages" / "HR given (2).niisa.tar.gz").read_bytes() == body
        assert not [p for p in (root / "packages").iterdir() if p.name.startswith(".")]
        got = ui("import_model", {"file": "HR given.niisa.tar.gz", "name": "HR here"})
        assert got["ok"] and got["result"]["model"] == "HR here", got
        assert "HR here" in ui("list_models", {})["models"]
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=10)


def test_importing_the_source_later_reconnects_the_links(binary, tmp_path):  # noqa: F811
    """A model imported before the model its links read keeps its exported link values; once the
    source is imported under its own name, the links read it again (the user asked, Nov 30)."""
    from test_models_8a6b import FolderServer
    from test_rust_links_4b5 import folder
    root, _ = folder(tmp_path / "a")
    s = FolderServer(binary, root, durable=True)
    try:
        call(s, "write_cells", model="HR", cube="Payroll", cells=[fte(*f) for f in FTE])
        exported = call(s, "read_cells", **wages()[1])["cells"]
        call(s, "export_model", model="Gearshop", file="Gearshop.niisa.tar.gz")
        call(s, "write_cells", model="HR", cube="Payroll", cells=[fte("Budget", "Jul-26", "E1", "CC1", "2")])  # after the export
        call(s, "export_model", model="HR", file="HR.niisa.tar.gz")
        live = call(s, "read_cells", **wages()[1])["cells"]
    finally:
        s.close()
    assert exported != live
    other, _ = folder(tmp_path / "b")
    shutil.rmtree(other / "gearshop")
    (other / "packages").mkdir()
    for f in ("Gearshop.niisa.tar.gz", "HR.niisa.tar.gz"):
        shutil.copy(root / "packages" / f, other / "packages")
    s = FolderServer(binary, other, durable=True)
    try:
        call(s, "rename_model", model="HR", name="Old HR")  # the server's own model, not the source
        got = call(s, "import_model", file="Gearshop.niisa.tar.gz")
        assert got["links_without_source"] == ["HR"]
        assert call(s, "read_cells", **wages()[1])["cells"] == exported
        assert "links_without_source" not in call(s, "import_model", file="HR.niisa.tar.gz")
        assert call(s, "read_cells", **wages()[1])["cells"] == live  # read from the imported HR now
    finally:
        s.close()
