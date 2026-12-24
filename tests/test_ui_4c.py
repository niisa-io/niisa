# SPDX-License-Identifier: AGPL-3.0-only
"""Niisa Explorer (stage plan 4c, first slice): `niisa ui` serves its page on 127.0.0.1, runs
read-only tools for a caller holding the printed token, and answers as the MCP tools do."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request

import pytest

from test_rules_4b2c import all_cells, model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)


@pytest.fixture
def ui(binary, tmp_path):
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    url = json.loads(proc.stdout.readline())["ui"]
    yield url.split("/?token=")
    proc.terminate()
    proc.wait(timeout=10)


def post(base, body, token=None):
    req = urllib.request.Request(base + "/call", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"X-Niisa-Token": token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_page_and_calls(ui):
    base, token = ui
    assert base.startswith("http://127.0.0.1:")
    with urllib.request.urlopen(base + "/", timeout=10) as r:
        page = r.read()
        assert r.status == 200 and b"Niisa Explorer" in page and b"Refresh" in page and b"/ui.js" in page
    with urllib.request.urlopen(base + "/ui.js", timeout=10) as r:
        assert r.status == 200 and b"Cell properties" in r.read() and "javascript" in r.headers["Content-Type"]
    with urllib.request.urlopen(base + "/ui.css", timeout=10) as r:
        assert r.status == 200 and "css" in r.headers["Content-Type"]
    assert post(base, {"tool": "describe_model"})[0] == 403  # no token
    assert post(base, {"tool": "describe_model"}, "wrong")[0] == 403
    assert post(base, {"tool": "list_models"}, token) == (200, {"models": ["stet"]})
    status, r = post(base, {"tool": "describe_model"}, token)
    assert status == 200 and r["ok"] and [c["name"] for c in r["result"]["cubes"]] == ["C"]
    # Read-only: a write is refused before it reaches the model.
    status, r = post(base, {"tool": "write_cells", "arguments": {"cube": "C", "cells": []}}, token)
    assert "read-only" in r["error"]
    # Reads answer as the tools do, errors included.
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    import tempfile, pathlib
    model, data = load_model_dir(model_dir(pathlib.Path(tempfile.mkdtemp()) / "m"))
    api = Api(model, data)
    _, r = post(base, {"tool": "read_cells", "arguments": {"cube": "C", "cells": all_cells()}}, token)
    assert [c["value"] for c in r["result"]["cells"]] == [c["value"] for c in api.read_cells("C", all_cells())["cells"]]
    _, r = post(base, {"tool": "explain_cell", "arguments": {"cube": "C", "cell": {"Version": "Actual", "Product": "P1", "Measure": "Sales"}}}, token)
    assert r["ok"] and r["result"]["stet_rule"] == "sales"
    _, r = post(base, {"tool": "read_slice", "arguments": {"cube": "C", "rows": {"dimension": "Nope"}}}, token)
    assert not r["ok"] and "Nope" in r["result"]["problem"]


def test_server_info_and_dimension_children(ui):
    base, token = ui
    status, r = post(base, {"tool": "server_info"}, token)
    assert status == 200 and r["name"] == "Niisa" and r["engine"].startswith("niisa ") and r["open_sandboxes"] == 0
    assert [m["name"] for m in r["models"]] == ["stet"] and r["uptime_seconds"] >= 0 and r["memory_mb"] > 0
    d = r["details"]  # the server page: build, saving, memory against its limit, each model's folder and log
    assert d["pid"] > 0 and d["binary"] and d["built"] and d["saves"].startswith("memory only") and d["memory_limit_mb"] > 0
    assert [m["name"] for m in d["models"]] == ["stet"] and d["models"][0]["folder"].endswith("engine") and d["models"][0]["sandboxes"] == []
    assert post(base, {"tool": "server_info"})[0] == 403
    # the Explorer's tree: top elements, then one page of a parent's children
    _, top = post(base, {"tool": "dimension_children", "arguments": {"dimension": "Product"}}, token)
    assert top["ok"] and top["result"]["total"] >= 1
    parent = next(e for e in top["result"]["elements"] if e["children"])
    _, kids = post(base, {"tool": "dimension_children", "arguments": {"dimension": "Product", "parent": parent["name"], "limit": 1}}, token)
    assert kids["ok"] and len(kids["result"]["elements"]) == 1 and kids["result"]["total"] == parent["children"]
    # levels: 0 for a leaf, one more than the highest child for a total
    assert parent["level"] >= 1 and all(e["level"] == 0 for e in kids["result"]["elements"] if not e["children"])
    _, bad = post(base, {"tool": "dimension_children", "arguments": {"dimension": "Nope"}}, token)
    assert not bad["ok"] and "Nope" in bad["result"]["problem"]
    # cube_info: the cells a cube holds
    _, info = post(base, {"tool": "cube_info", "arguments": {"cube": "C"}}, token)
    assert info["ok"] and info["result"]["cube"] == "C" and info["result"]["leaf_cells"] > 0
    _, bad = post(base, {"tool": "cube_info", "arguments": {"cube": "Nope"}}, token)
    assert not bad["ok"] and "Nope" in bad["result"]["problem"]


def test_display_name_and_allowed_origins(binary, tmp_path):
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only", "--name", "Production",
                             "--ui-allow-origin", "http://127.0.0.1:9999"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        assert post(base, {"tool": "server_info"}, token)[1]["name"] == "Production"
        def call(origin, method="POST"):
            req = urllib.request.Request(base + "/call", data=json.dumps({"tool": "server_info"}).encode() if method == "POST" else None, method=method,
                                         headers={"Content-Type": "application/json", "X-Niisa-Token": token, "Origin": origin})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Access-Control-Allow-Origin")
        assert call("http://127.0.0.1:9999") == (200, "http://127.0.0.1:9999")
        assert call("http://127.0.0.1:9999", "OPTIONS") == (204, "http://127.0.0.1:9999")
        assert call("http://evil.example") == (200, None)  # answered, but a browser keeps it from that page
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_read_grid_and_element_lookup(ui):
    base, token = ui
    cells = all_cells()
    _, grid = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": cells}}, token)
    _, read = post(base, {"tool": "read_cells", "arguments": {"cube": "C", "cells": cells}}, token)
    assert grid["ok"] and [c["value"] for c in grid["result"]["cells"]] == [c["value"] for c in read["result"]["cells"]]
    kinds = {(c["Version"], c["Product"], c["Measure"]): g["kind"] for c, g in zip(cells, grid["result"]["cells"])}
    assert kinds[("Budget", "P1", "Units")] == "input" and kinds[("Actual", "All Products", "Units")] == "total"
    # a rule that stets: a rule cell where it calculates, an input (or a total) where it stets
    assert kinds[("Budget", "All Products", "Units")] == "rule"  # cap: 100 on Budget
    assert kinds[("Budget", "P1", "Sales")] == "rule" and kinds[("Actual", "P1", "Sales")] == "input"  # sales stets on Actual
    assert set(kinds.values()) <= {"input", "total", "rule"}
    # a bad cell is answered in its place, the others still read
    _, r = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": [{**cells[0], "Product": "Nope"}, cells[0]]}}, token)
    assert r["result"]["cells"][0]["kind"] == "error" and "Nope" in r["result"]["cells"][0]["problem"]
    assert r["result"]["cells"][1]["value"] == grid["result"]["cells"][0]["value"]
    for bad in ([], [cells[0]] * 501):
        _, r = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": bad}}, token)
        assert not r["ok"] and "1 to 500" in r["result"]["problem"]
    # elements by name, in the order given, unknown names left out
    _, r = post(base, {"tool": "dimension_children", "arguments": {"dimension": "Product", "elements": ["P2", "Nope", "P1"]}}, token)
    assert [e["name"] for e in r["result"]["elements"]] == ["P2", "P1"] and r["result"]["total"] == 2


def test_link_map(binary, tmp_path):
    from test_links_4b5 import gearshop_doc, hr_doc
    from test_rust_links_4b5 import FTE
    root = tmp_path / "models"
    for name, d in [("gearshop", gearshop_doc()), ("hr", hr_doc())]:
        (root / name / "data").mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(d))
    rows = "".join(f"{v},{m},{e},{c},FTE,{f}\n" for v, m, e, c, f in FTE)
    (root / "hr" / "data" / "Payroll.csv").write_text("Version,Month,Employee,Cost Centre,Payroll Measure,value\n" + rows)
    for name in ("gearshop", "hr"):
        subprocess.run([str(binary), "compile", str(root / name)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(root), "--models", "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        _, r = post(base, {"tool": "link_map", "arguments": {"model": "Gearshop", "link": "payroll link"}}, token)
        assert r["ok"], r
        m = r["result"]
        assert (m["link"], m["model"], m["cube"], m["pins"]) == ("Payroll Link", "HR", "Payroll", {"Payroll Measure": "Gross Salary"})
        assert m["total"] == len(m["rows"]) > 0 and m["offset"] == 0
        assert sum(float(x["value"]) for x in m["rows"]) == 8000 + 3000 + 8000 + 6000 + 8000
        assert all(set(x["into"]) == {"Versions", "Years", "Months"} for x in m["rows"])
        jul = [x for x in m["rows"] if x["into"] == {"Versions": "Budget", "Years": "2026", "Months": "Jul"}]
        assert sum(float(x["value"]) for x in jul) == 11000
        _, page = post(base, {"tool": "link_map", "arguments": {"model": "Gearshop", "link": "Payroll Link", "offset": 1, "limit": 1}}, token)
        assert page["result"]["total"] == m["total"] and page["result"]["rows"] == m["rows"][1:2]
        _, bad = post(base, {"tool": "link_map", "arguments": {"model": "Gearshop", "link": "Nope"}}, token)
        assert not bad["ok"] and "Nope" in bad["result"]["problem"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_export(ui):
    base, token = ui
    _, r = post(base, {"tool": "export", "arguments": {"what": "cube", "name": "c"}}, token)
    assert r["ok"] and r["result"]["file"] == "stet - C.csv"
    lines = r["result"]["csv"].splitlines()
    assert lines[0] == "Version,Product,Measure,value" and len(lines) - 1 == r["result"]["rows"]
    assert "Actual,P1,Units,2.00" in lines and not any(",All Products," in x for x in lines)  # inputs only
    # with rule values: every leaf cell with a value, the inputs among them
    _, rr = post(base, {"tool": "export", "arguments": {"what": "cube", "name": "C", "rules": True}}, token)
    with_rules = rr["result"]["csv"].splitlines()
    assert rr["ok"] and rr["result"]["file"] == "stet - C with rule values.csv" and with_rules[0] == lines[0]
    assert set(lines) < set(with_rules) and not any(",All Products," in x for x in with_rules)
    _, read = post(base, {"tool": "read_cells", "arguments": {"cube": "C", "cells": [{"Version": "Budget", "Product": "P2", "Measure": "Sales"}]}}, token)
    assert f"Budget,P2,Sales,{read['result']['cells'][0]['value']}" in with_rules  # a value only a rule gives
    _, r = post(base, {"tool": "export", "arguments": {"what": "dimension", "name": "Product"}}, token)
    assert r["result"]["csv"].splitlines() == ["element,parent,weight,type", "All Products,,,total", "P1,All Products,1,numeric", "P2,All Products,1,numeric"]
    for args, word in [({"what": "cube", "name": "Nope"}, "Nope"), ({"what": "dimension", "name": "Nope"}, "Nope"), ({"what": "model", "name": "x"}, "model")]:
        _, r = post(base, {"tool": "export", "arguments": args}, token)
        assert not r["ok"] and word in r["result"]["problem"]


def test_import_dry_run_load_and_reload(binary, tmp_path):
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        cell = {"Version": "Actual", "Product": "P1", "Measure": "Units"}
        value = lambda: post(base, {"tool": "read_cells", "arguments": {"cube": "C", "cells": [cell]}}, token)[1]["result"]["cells"][0]["value"]
        before = value()
        csv = "Version,Product,Measure,value\nActual,P1,Units,7\n"
        _, r = post(base, {"tool": "import", "arguments": {"cube": "C", "csv": csv, "dry_run": True}}, token)
        assert r["ok"], r
        assert value() == before  # a dry run changes nothing
        _, r = post(base, {"tool": "import", "arguments": {"cube": "C", "csv": csv, "dry_run": False}}, token)
        assert r["ok"], r
        assert float(value()) == 7
        assert not list((path / "import").glob("explorer-*.csv"))  # the uploaded file is removed again
        _, bad = post(base, {"tool": "import", "arguments": {"cube": "C", "csv": "Version,Nope,value\nActual,x,1\n", "dry_run": True}}, token)
        assert not bad["ok"]
        _, empty = post(base, {"tool": "import", "arguments": {"cube": "C", "csv": " ", "dry_run": True}}, token)
        assert not empty["ok"] and "empty" in empty["result"]["problem"]
        # --memory-only: the load was never saved, so reloading from disk brings the old value back
        _, r = post(base, {"tool": "reload_models"}, token)
        assert r["ok"] and r["result"]["reloaded"] == ["stet"]
        assert value() == before
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_reload_is_refused_while_a_sandbox_is_open(binary, tmp_path):
    import os, socket
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = "t" * 32
    proc = subprocess.Popen([str(binary), "serve", str(path / "engine"), "--memory-only", "--ui", str(port)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, "NIISA_UI_TOKEN": token})
    try:
        def mcp(tool, args):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())
        mcp("create_sandbox", {"name": "open"})
        base = f"http://127.0.0.1:{port}"
        _, r = post(base, {"tool": "reload_models"}, token)
        assert not r["ok"] and "open" in r["result"]["problem"] and "sandbox" in r["result"]["problem"]
        mcp("discard_sandbox", {"sandbox": "open"})
        _, r = post(base, {"tool": "reload_models"}, token)
        assert r["ok"], r
        # the MCP side still answers after the reload
        assert "result" in mcp("describe_model", {})
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=10)


def test_import_dimension_dry_run_then_load(binary, tmp_path):  # noqa: F811
    """Import elements (CSV) and a new dimension through load_dimension: a dry run changes
    nothing, the load commits, the uploaded file is removed."""
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")

        def found(dimension, name):
            _, r = post(base, {"tool": "search_elements", "arguments": {"dimension": dimension, "query": name}}, token)
            return r["ok"] and any(m["element"] == name for m in r["result"]["matches"])

        csv = "element,parent\nP9,All Products\n"
        _, r = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Product", "csv": csv, "dry_run": True}}, token)
        assert r["ok"], r
        assert not found("Product", "P9")  # a dry run changes nothing
        _, r = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Product", "csv": csv, "dry_run": False}}, token)
        assert r["ok"], r
        assert found("Product", "P9")
        _, r = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Region", "csv": "element,parent\nWorld,\nNorth,World\n", "dry_run": False}}, token)
        assert r["ok"], r
        assert found("Region", "North")
        assert not list((path / "import").glob("explorer-*.csv"))
        _, bad = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Product", "csv": "nope\nx\n", "dry_run": True}}, token)
        assert not bad["ok"]
        _, empty = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Product", "csv": "", "dry_run": True}}, token)
        assert not empty["ok"] and "empty" in empty["result"]["problem"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_the_last_structure_change_of_a_big_load_is_one_short_line(binary, tmp_path):  # noqa: F811
    """dimension_info names a big load's first few elements and counts them, rather than sending
    every name; a small change is listed whole. Each says when it was committed."""
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")

        def last(dimension):
            _, r = post(base, {"tool": "dimension_info", "arguments": {"dimension": dimension}}, token)
            assert r["ok"], r
            return r["result"]["last_structure_change"]

        _, r = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Region", "csv": "element,parent\nWorld,\n", "dry_run": False}}, token)
        assert r["ok"], r
        rows = "element,parent\n" + "".join(f"N{i:05d},World\n" for i in range(2000))
        _, r = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Region", "csv": rows, "dry_run": False}}, token)
        assert r["ok"], r
        big = last("Region")
        assert big["change"]["elements"] == ["N00000", "N00001", "N00002"] and big["change"]["elements_count"] == 2000, big
        assert big["at"].endswith("Z") and big["at"][:2] == "20"
        _, r = post(base, {"tool": "import_dimension", "arguments": {"dimension": "Product", "csv": "element,parent\nP9,All Products\n",
                                                                    "dry_run": False}}, token)
        small = last("Product")
        assert small["change"]["elements"] == ["P9"] and "elements_count" not in small["change"], small
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_undo_a_commit_from_activity(ui):
    """Activity's Undo: the preview changes nothing and shows the cells; the undo commits as a new
    version with the old values; a preview that no longer holds is refused (the user, Nov 29)."""
    base, token = ui
    cell = {"Version": "Actual", "Product": "P1", "Measure": "Units"}
    call = lambda tool, args: post(base, {"tool": tool, "arguments": args}, token)[1]
    value = lambda: call("read_cells", {"cube": "C", "cells": [cell]})["result"]["cells"][0]["value"]
    version = lambda: call("describe_model", {})["result"]["context"]["base_version"]
    before = value()
    r = call("import", {"cube": "C", "csv": "Version,Product,Measure,value\nActual,P1,Units,7\n", "dry_run": False})
    assert r["ok"], r
    v = version()
    pre = call("undo_commit", {"version": v})
    assert pre["ok"], pre
    assert pre["result"]["expect_writes"] == 1 and pre["result"]["diff"]["changes"][0]["cell"]["Product"] == "P1"
    assert float(value()) == 7 and version() == v  # a preview changes nothing
    assert call("describe_model", {})["result"]["open_sandboxes"] == []  # and leaves no sandbox open
    stale = call("undo_commit", {"version": v, "confirm": True, "expect_writes": 2, "expect_structure": 0})
    assert not stale["ok"] and "changed since" in stale["result"]["problem"] and float(value()) == 7
    done = call("undo_commit", {"version": v, "confirm": True, "expect_writes": 1, "expect_structure": 0})
    assert done["ok"], done
    assert done["result"]["commit"]["version"] == v + 1 == version()
    assert value() == before
    assert not call("undo_commit", {"version": "x"})["ok"]


def test_a_dimension_description_set_from_its_properties(ui):
    """The dimension's Properties show its description and set it (the user, Dec 2): a commit of
    its own, so describe_model, dimension_info and Activity show it, and "" clears it."""
    base, token = ui
    call = lambda tool, args: post(base, {"tool": tool, "arguments": args}, token)[1]
    version = lambda: call("describe_model", {})["result"]["context"]["base_version"]
    info = lambda: call("dimension_info", {"dimension": "Product"})["result"]
    assert "description" in info()
    v = version()
    r = call("set_description", {"dimension": "Product", "description": "What we sell"})
    assert r["ok"], r
    assert version() == v + 1 and info()["description"] == "What we sell"
    dims = call("describe_model", {"dimension": "Product"})["result"]
    assert "What we sell" in json.dumps(dims)
    assert call("describe_model", {})["result"]["open_sandboxes"] == []
    assert call("set_description", {"dimension": "Product", "description": ""})["ok"]
    assert info()["description"] == ""
    bad = call("set_description", {"dimension": "Nope", "description": "x"})
    assert not bad["ok"] and call("describe_model", {})["result"]["open_sandboxes"] == []


def test_model_and_cube_descriptions_set_from_their_properties(ui):
    """The same Edit on the model's and a cube's Properties (the user, Dec 2)."""
    base, token = ui
    call = lambda tool, args: post(base, {"tool": tool, "arguments": args}, token)[1]
    described = lambda: call("describe_model", {})["result"]
    v = described()["context"]["base_version"]
    assert call("set_description", {"description": "The test model"})["ok"]
    assert call("set_description", {"cube": "C", "description": "Units by product"})["ok"]
    d = described()
    assert d["context"]["base_version"] == v + 2 and d["open_sandboxes"] == []
    assert "The test model" in json.dumps(d) and "Units by product" in json.dumps(d)
    both = call("set_description", {"cube": "C", "dimension": "Product", "description": "x"})
    assert not both["ok"] and described()["open_sandboxes"] == []


def test_undo_shows_the_totals_a_spread_typed(binary, tmp_path):
    """A spread commits leaves; its undo shows the total that was typed and the cube's grand total,
    now and after (the user, Nov 29), and the commit's summary names the spread total."""
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    total = {"Version": "Actual", "Product": "All Products", "Measure": "Units"}
    msgs = [{"name": "create_sandbox", "arguments": {"name": "s"}},
            {"name": "write_cells", "arguments": {"sandbox": "s", "cube": "C", "spread": "equal", "cells": [{"cell": total, "value": "100"}]}},
            {"name": "commit_sandbox", "arguments": {"sandbox": "s"}}]
    lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i + 1, "method": "tools/call", "params": m}) + "\n" for i, m in enumerate(msgs))
    out = subprocess.run([str(binary), "serve", str(path / "engine")], input=lines, capture_output=True, text=True, timeout=60).stdout.splitlines()
    commit = json.loads(json.loads(out[-1])["result"]["content"][0]["text"])
    v = commit["version"]
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        base, token = json.loads(proc.stdout.readline())["ui"].split("/?token=")
        act = post(base, {"tool": "activity", "arguments": {}}, token)[1]["result"]
        about = next(c for c in act["commits"] if c["version"] == v)["about"]
        assert about["spread"] == [{"cube": "C", "cell": total}]
        r = post(base, {"tool": "undo_commit", "arguments": {"version": v}}, token)[1]
        assert r["ok"], r
        kinds = {t["kind"]: t for t in r["result"]["totals"]}
        assert float(kinds["spread"]["now"]) == 100 and kinds["spread"]["cell"] == total
        assert kinds["spread"]["after"] != kinds["spread"]["now"]
        assert "cube total" in kinds, r["result"]["diff"]["changes"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_open_sandboxes_listed_then_committed_or_discarded(binary, tmp_path):  # noqa: F811
    """The server page's open sandboxes (the user, Nov 30): each with who opened it and when and
    what it holds; its changes; commit (as the Explorer) and discard, for sandboxes agents left open."""
    import os, socket
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = "t" * 32
    proc = subprocess.Popen([str(binary), "serve", str(path / "engine"), "--memory-only", "--ui", str(port)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, "NIISA_UI_TOKEN": token})
    try:
        def mcp(method, params):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())
        tool = lambda name, args: json.loads(mcp("tools/call", {"name": name, "arguments": args})["result"]["content"][0]["text"])
        mcp("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "left-it-open", "version": "1.2"}})
        cell = {"Version": "Actual", "Product": "P1", "Measure": "Units"}
        a = tool("create_sandbox", {"name": "A"})["sandbox"]
        tool("write_cells", {"sandbox": a, "cube": "C", "cells": [{"cell": cell, "value": "42"}]})
        b = tool("create_sandbox", {"name": "B"})["sandbox"]
        base = f"http://127.0.0.1:{port}"
        call = lambda name, args: post(base, {"tool": name, "arguments": args}, token)[1]
        listed = {s["id"]: s for s in call("sandboxes", {})["result"]["sandboxes"]}
        assert set(listed) == {a, b}
        assert listed[a]["writes"] == 1 and listed[a]["name"] == "A" and listed[a]["opened"] > 0
        assert listed[a]["by"]["client"] == "left-it-open" and listed[a]["connected"]
        diff = call("sandbox_action", {"sandbox": a, "action": "diff"})
        assert diff["ok"] and diff["result"]["changes"][0]["cell"]["Product"] == "P1"
        assert not call("sandbox_action", {"sandbox": a, "action": "publish"})["ok"]
        done = call("sandbox_action", {"sandbox": a, "action": "commit"})
        assert done["ok"], done
        assert float(tool("read_cells", {"cube": "C", "cells": [cell]})["cells"][0]["value"]) == 42
        act = tool("activity", {"limit": 1}); assert "explorer" in json.dumps(act).lower(), act
        assert call("sandbox_action", {"sandbox": b, "action": "discard"})["ok"]
        assert call("sandboxes", {})["result"]["sandboxes"] == []
        assert not call("sandbox_action", {"sandbox": b, "action": "discard"})["ok"]  # gone
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=10)
