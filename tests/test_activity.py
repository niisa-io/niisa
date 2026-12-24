# SPDX-License-Identifier: AGPL-3.0-only
"""Activity (docs/activity-design.md): each commit records who made it, through which call and
sandbox, and what a revert undid; the Explorer's activity lists commits by model, cube and
dimension, paged, and activity_cells gives one commit's cells old and new. The record survives a
restart and a checkpoint; the index kept by commits equals one counted afresh."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)

TOKEN = "0123456789abcdef0123456789abcdef"
PRODUCTS = [f"P{i:02d}" for i in range(40)]
MONTHS = ["Jan", "Feb", "Mar"]


def doc():
    lines = ["All Products"] + [f"  G{g}" for g in range(4)]
    for i, p in enumerate(PRODUCTS):
        lines.insert(lines.index(f"  G{i % 4}") + 1, f"    {p}")
    return {"format": 1, "name": "act",
            "dimensions": [{"name": "Product", "hierarchies": {"Main": lines}, "attributes": {"Code": {"kind": "alias"}}},
                           {"name": "Month", "hierarchies": {"Year": ["Year"] + [f"  {m}" for m in MONTHS]}},
                           {"name": "Measure", "elements": ["Units", "Price"]}],
            "cubes": [{"name": "Sales", "dimensions": ["Product", "Month", "Measure"], "default_type": "fixed(2)"},
                      {"name": "Plan", "dimensions": ["Product", "Measure"], "default_type": "fixed(2)"}]}


class Server:
    """`niisa serve DIR --ui 0`: tools over stdin as a named client, the Explorer's calls over HTTP."""

    def __init__(self, exe, engine, err, client="agent-a", durable=False, extra=()):
        args = [str(exe), "serve", str(engine), "--ui", "0"] + ([] if durable else ["--memory-only"]) + list(extra)
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(err, "w"), text=True,
                                     env={**os.environ, "NIISA_UI_TOKEN": TOKEN})
        for _ in range(300):
            line = next((x for x in err.read_text().splitlines() if x.startswith("niisa UI: ")), None)
            if line:
                self.base = line.split("niisa UI: ")[1].split("/?token=")[0]
                break
            time.sleep(0.1)
        else:
            raise AssertionError(err.read_text()[-2000:])
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": client, "version": "1.0"}})

    def rpc(self, method, params):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def tool(self, tool_name, **args):
        r = self.rpc("tools/call", {"name": tool_name, "arguments": args})["result"]
        out = json.loads(r["content"][0]["text"])
        assert not r.get("isError"), out
        return out

    def ui(self, ui_tool, **args):
        req = urllib.request.Request(self.base + "/call", data=json.dumps({"tool": ui_tool, "arguments": args}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Niisa-Token": TOKEN})
        with urllib.request.urlopen(req, timeout=30) as r:
            got = json.loads(r.read())
        assert got["ok"], got
        return got["result"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)


def compiled(exe, tmp_path):
    path = tmp_path / "m"
    path.mkdir()
    (path / "model.json").write_text(json.dumps(doc()))
    subprocess.run([str(exe), "compile", str(path)], check=True, capture_output=True)
    return path / "engine"


@pytest.fixture
def server(binary, tmp_path):  # noqa: F811
    s = Server(binary, compiled(binary, tmp_path), tmp_path / "serve.err")
    yield s
    s.close()


def sales(n, value, measure="Units"):
    return [{"cell": {"Product": PRODUCTS[i % 40], "Month": MONTHS[i // 40 % 3], "Measure": measure}, "value": value} for i in range(n)]


def commit_some(s):
    """Version 1: a sandbox 'q3' (60 Sales cells); 2: a direct write to Plan (5 cells); 3: a rule on
    Plan and an element in Product, through a sandbox; 4: the revert of version 1; 5: an alias value."""
    s.tool("create_sandbox", name="q3")
    s.tool("write_cells", sandbox="q3", cube="Sales", cells=sales(60, "2.5"))
    s.tool("commit_sandbox", sandbox="q3")
    s.tool("write_cells", cube="Plan", cells=[{"cell": {"Product": p, "Measure": "Units"}, "value": "7"} for p in PRODUCTS[:5]])
    s.tool("create_sandbox", name="shape")
    s.tool("save_rule", sandbox="shape", cube="Plan", rule="rule price for leaves: [Price] = 3")
    s.tool("add_elements", sandbox="shape", dimension="Product", under="G0", elements=["P99"])
    s.tool("commit_sandbox", sandbox="shape")
    s.tool("create_sandbox", revert_version=1, name="undo q3")
    s.tool("commit_sandbox", sandbox="undo q3")
    s.tool("write_cells", cube="#_Product", cells=[{"cell": {"Product": "P01", "#_Product_": "Code"}, "value": "X-1"}])


def by_version(r):
    return {c["version"]: c for c in r["commits"]}


def test_each_commit_says_who_how_and_from_which_sandbox(server):
    commit_some(server)
    rows = by_version(server.ui("activity", model="act"))
    assert sorted(rows) == [1, 2, 3, 4, 5]
    for v, row in rows.items():
        assert row["about"]["by"]["client"] == "agent-a" and row["about"]["by"]["kind"] == "stdio" and row["at"], (v, row)
    assert rows[1]["about"]["tool"] == "commit_sandbox" and rows[1]["about"]["sandbox"]["name"] == "q3"
    assert rows[2]["about"]["tool"] == "write_cells" and "sandbox" not in rows[2]["about"]
    assert rows[4]["about"]["reverts"] == "1" and rows[4]["about"]["sandbox"]["name"] == "undo q3"
    assert [(c["cube"], c["cells"]) for c in rows[1]["cells"]] == [("Sales", 60)]
    assert [(c["cube"], c["cells"]) for c in rows[2]["cells"]] == [("Plan", 5)]
    assert [(c["cube"], c["cells"]) for c in rows[4]["cells"]] == [("Sales", 60)]
    assert {o["op"] for o in rows[3]["structure"]} == {"save_rule", "add_elements"}


def test_a_cube_and_a_dimension_list_their_own_commits(server):
    commit_some(server)
    assert sorted(by_version(server.ui("activity", model="act", cube="Sales"))) == [1, 4]
    plan = by_version(server.ui("activity", model="act", cube="Plan"))
    assert sorted(plan) == [2, 3] and [o["op"] for o in plan[3]["structure"]] == ["save_rule"]
    product = by_version(server.ui("activity", model="act", dimension="Product"))
    assert sorted(product) == [3, 5]  # the element added, and an alias value
    assert [o["op"] for o in product[3]["structure"]] == ["add_elements"] and product[3]["cells"] == []
    assert [c["cube"] for c in product[5]["cells"]] == ["#_Product"]
    assert server.ui("activity", model="act", dimension="Month")["commits"] == []


def test_filters_and_pages(server):
    commit_some(server)
    assert sorted(by_version(server.ui("activity", model="act", tool="write_cells"))) == [2, 5]
    assert sorted(by_version(server.ui("activity", model="act", sandbox="Q3"))) == [1, 4]  # "q3" and "undo q3"
    assert server.ui("activity", model="act", by="someone else")["commits"] == []
    seen, offset = [], 0
    while True:
        page = server.ui("activity", model="act", limit=2, offset=offset)
        assert page["total"] == 5 and len(page["commits"]) <= 2
        seen += [c["version"] for c in page["commits"]]
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    assert seen == [5, 4, 3, 2, 1]


def test_a_commits_cells_old_and_new(server):
    commit_some(server)
    one = server.ui("activity_cells", model="act", version=1, cube="Sales", limit=200)
    assert one["total"] == 60 and len(one["cells"]) == 60
    assert all(c["old"] is None and c["new"] == "2.50" for c in one["cells"])
    # listed by cell (as a load's, and as history files hold them), not in the order written
    assert {"Product": "P00", "Month": "Jan", "Measure": "Units"} in [c["cell"] for c in one["cells"]]
    assert len({json.dumps(c["cell"], sort_keys=True) for c in one["cells"]}) == 60
    back = server.ui("activity_cells", model="act", version=4, cube="Sales", offset=50, limit=50)
    assert back["total"] == 60 and len(back["cells"]) == 10 and all(c["old"] == "2.50" and c["new"] is None for c in back["cells"])


def test_the_record_survives_a_restart_and_a_checkpoint(binary, tmp_path):  # noqa: F811
    engine = compiled(binary, tmp_path)
    s = Server(binary, engine, tmp_path / "a.err", durable=True)
    commit_some(s)
    before = s.ui("activity", model="act")
    s.close()
    s = Server(binary, engine, tmp_path / "b.err", client="agent-b", durable=True)
    assert s.ui("activity", model="act") == before  # from the log
    s.tool("write_cells", cube="Plan", cells=[{"cell": {"Product": "P10", "Measure": "Units"}, "value": "1"}])
    s.close()
    subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
    s = Server(binary, engine, tmp_path / "c.err", durable=True)
    after = s.ui("activity", model="act")
    assert after["commits"][1:] == before["commits"]  # from state.json
    assert after["commits"][0]["about"]["by"]["client"] == "agent-b"
    s.close()


def test_the_kept_index_equals_one_counted_afresh(binary, tmp_path):  # noqa: F811
    """Activity asked for early (the index is built), then more commits: the same answers as a
    server that counts its index after all of them."""
    engine = compiled(binary, tmp_path)
    s = Server(binary, engine, tmp_path / "a.err", durable=True)
    s.tool("write_cells", cube="Sales", cells=sales(30, "1"))
    s.ui("activity", model="act")
    commit_some(s)
    s.tool("write_cells", cube="Sales", cells=sales(80, "4", "Price"))
    kept = [s.ui("activity", model="act", **q) for q in ({}, {"cube": "Sales"}, {"cube": "Plan"}, {"dimension": "Product"})]
    s.close()
    s = Server(binary, engine, tmp_path / "b.err", durable=True)
    fresh = [s.ui("activity", model="act", **q) for q in ({}, {"cube": "Sales"}, {"cube": "Plan"}, {"dimension": "Product"})]
    s.close()
    strip = lambda r: [{k: v for k, v in c.items() if k != "about"} for c in r["commits"]]  # noqa: E731
    assert [strip(r) for r in kept] == [strip(r) for r in fresh]
    assert [c["cells"] for c in fresh[0]["commits"]][0] == [{"cube": "Sales", "cube_index": 0, "kind": "model", "deleted": False, "cells": 80, "text_cells": 0}]


def test_a_commit_from_the_explorer_says_so(server):
    """The Explorer's import goes through load_data with no agent session."""
    got = server.ui("import", model="act", cube="Plan", csv="Product,Measure,value\nP03,Units,11\nP04,Units,12\n", dry_run=False)
    assert got.get("committed_version") == 1, got
    [row] = server.ui("activity", model="act")["commits"]
    assert row["about"]["by"]["kind"] == "explorer" and row["about"]["tool"] == "import" and row["cells"][0]["cells"] == 2
    assert row["about"]["by"]["principal"] == __import__("getpass").getuser()  # the server's (milestone 10 step 1)
    cells = server.ui("activity_cells", model="act", version=1, cube="Plan")
    assert sorted((c["cell"]["Product"], c["new"]) for c in cells["cells"]) == [("P03", "11.00"), ("P04", "12.00")]


def test_activity_is_searchable_by_agents_and_people(server):
    """The activity tool gives agents what the Explorer shows; text finds commits by any words in
    their record: who, the call, the sandbox, the cubes, the structure changes."""
    commit_some(server)
    for words, want in [("q3", [1, 4]), ("UNDO Q3", [4]), ("save_rule price", [3]), ("p99", [3]), ("#_product", [5]),
                        ("agent-a write_cells", [2, 5]), ("no such words", [])]:
        assert sorted(by_version(server.ui("activity", model="act", text=words))) == want, words
    tool = server.tool("activity", model="act", text="q3")
    assert tool == server.ui("activity", model="act", text="q3")
    cells = server.tool("activity", model="act", version=2, cube="Plan")
    assert cells["total"] == 5 and cells == server.ui("activity_cells", model="act", version=2, cube="Plan")
    assert server.tool("activity", model="act", dimension="Product")["total"] == 2
    r = server.rpc("tools/call", {"name": "activity", "arguments": {"model": "act", "version": 2}})["result"]
    assert r.get("isError") and "name the cube" in r["content"][0]["text"]
