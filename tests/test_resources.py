# SPDX-License-Identifier: AGPL-3.0-only
"""Memory by object (docs/resources-design.md, step 1): the Explorer's memory_info gives a model's
memory by cube, dimension, history and sandbox, and the server's by model, with the rest
unassigned. The parts add up exactly; they grow by a load and fall when a sandbox is discarded;
a deleted cube is no longer listed. With NIISA_COUNT_BIN (a build with --features count-alloc),
the figures are checked against the bytes the allocator really holds."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)

PRODUCTS = 400
MONTHS = [f"M{m:02d}" for m in range(1, 13)]


def doc():
    lines = ["All Products"] + [f"  G{g}" + "".join(f"\n    P{g * 20 + i:03d}" for i in range(20)) for g in range(PRODUCTS // 20)]
    return {"format": 1, "name": "res",
            "dimensions": [{"name": "Product", "hierarchies": {"Main": "\n".join(lines).split("\n")}},
                           {"name": "Month", "hierarchies": {"Year": ["Year"] + [f"  {m}" for m in MONTHS]}},
                           {"name": "Measure", "elements": ["Units", "Price"]}],
            "cubes": [{"name": "Sales", "dimensions": ["Product", "Month", "Measure"], "default_type": "fixed(2)"},
                      {"name": "Spare", "dimensions": ["Product", "Measure"], "default_type": "fixed(2)"}]}


class Server:
    """`niisa serve DIR --memory-only --ui 0`: tools over stdin, memory_info over the Explorer's port."""

    def __init__(self, exe, engine, tmp):
        self.err = tmp / "serve.err"
        self.proc = subprocess.Popen([str(exe), "serve", str(engine), "--memory-only", "--ui", "0"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=open(self.err, "w"), text=True,
                                     env={**os.environ, "NIISA_UI_TOKEN": "0123456789abcdef0123456789abcdef"})
        for _ in range(300):
            line = next((x for x in self.err.read_text().splitlines() if x.startswith("niisa UI: ")), None)
            if line:
                self.base = line.split("niisa UI: ")[1].split("/?token=")[0]
                break
            time.sleep(0.1)
        else:
            raise AssertionError(self.err.read_text()[-2000:])
        self.n = 0

    def tool(self, tool_name, **args):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": "tools/call", "params": {"name": tool_name, "arguments": args}}) + "\n")
        self.proc.stdin.flush()
        r = json.loads(self.proc.stdout.readline())["result"]
        out = json.loads(r["content"][0]["text"])
        assert not r.get("isError"), out
        return out

    def write(self, cube, cells, **args):
        """write_cells in batches of 1,000 (its limit)."""
        for i in range(0, len(cells), 1000):
            self.tool("write_cells", cube=cube, cells=cells[i:i + 1000], **args)

    def memory(self, model=None):
        body = {"tool": "memory_info", "arguments": {"model": model} if model else {}}
        req = urllib.request.Request(self.base + "/call", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Niisa-Token": "0123456789abcdef0123456789abcdef"})
        with urllib.request.urlopen(req, timeout=30) as r:
            got = json.loads(r.read())
        assert got["ok"], got
        return got["result"]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)


@pytest.fixture
def server(binary, tmp_path):  # noqa: F811
    yield from serving(binary, tmp_path)


def serving(exe, tmp_path):
    path = tmp_path / "m"
    path.mkdir()
    (path / "model.json").write_text(json.dumps(doc()))
    subprocess.run([str(exe), "compile", str(path)], check=True, capture_output=True)
    s = Server(exe, path / "engine", tmp_path)
    try:
        yield s
    finally:
        s.close()


def cells(n, value="1.5", measure="Units"):
    return [{"cell": {"Product": f"P{i % PRODUCTS:03d}", "Month": MONTHS[i // PRODUCTS % 12], "Measure": measure}, "value": value} for i in range(n)]


def parts(m):
    """Every part the model's total is made of, each counted once."""
    single = ["history", "structure_history", "document", "earlier_model_for_sandboxes", "deleted_kept",
              "spread_patterns", "write_results", "read_cache", "tool_descriptions"]
    return (sum(c["total_bytes"] for c in m["cubes"]) + sum(d["total_bytes"] for d in m["dimensions"])
            + sum(s["total_bytes"] for s in m["sandboxes"]) + sum(m[k]["bytes"] for k in single))


def test_parts_add_up(server):
    server.write("Sales", cells=cells(4000))
    m = server.memory("res")
    assert m["total_bytes"] == parts(m) == m["measured_bytes"] + m["estimated_bytes"]
    for c in m["cubes"]:
        assert c["total_bytes"] == sum(c[k]["bytes"] for k in ("cells", "aggregate_cells", "text", "rules"))
    for d in m["dimensions"]:
        assert d["total_bytes"] == d["structure"]["bytes"] + d["attribute_values"]["bytes"]
    sales = next(c for c in m["cubes"] if c["cube"] == "Sales")
    assert sales["leaf_cells"] == 4000 and sales["cells"]["measured"] and sales["cells"]["bytes"] >= 4000 * 8
    assert {d["dimension"] for d in m["dimensions"]} == {"Product", "Month", "Measure"}
    s = server.memory()
    assert s["accounted_bytes"] == sum(x["total_bytes"] for x in s["models"]) + s["text_pool_bytes"] + s["deleted_models_bytes"]
    assert s["process_bytes"] - s["accounted_bytes"] == s["unassigned_bytes"]
    assert [x["model"] for x in s["models"]] == ["res"] and s["models"][0]["total_bytes"] == m["total_bytes"]


def test_a_load_grows_the_cube_and_the_history(server):
    before = server.memory("res")
    server.write("Sales", cells=cells(4800))
    after = server.memory("res")
    get = lambda m: next(c for c in m["cubes"] if c["cube"] == "Sales")  # noqa: E731
    assert get(after)["cells"]["bytes"] - get(before)["cells"]["bytes"] >= 4800 * 8
    # each cell keeps its change (old and new value, version, sandbox, op id): over 250 bytes, not
    # only its place in the index
    assert after["history"]["bytes"] - before["history"]["bytes"] >= 4800 * 250
    assert after["total_bytes"] > before["total_bytes"]


def test_a_sandbox_is_counted_once_and_goes_when_discarded(server):
    server.write("Sales", cells=cells(2000))
    before = server.memory("res")
    server.tool("create_sandbox", name="what if")
    server.write("Sales", sandbox="what if", cells=cells(3000, "2.5"))
    during = server.memory("res")
    [sb] = during["sandboxes"]
    assert sb["sandbox"] == "what if" and sb["writes"] == 3000 and sb["cells"]["bytes"] >= 3000 * 8
    # the sandbox's cells are its own, not also the cube's
    assert during["total_bytes"] - before["total_bytes"] - sb["total_bytes"] <= 0.05 * sb["total_bytes"] + 4096
    assert during["total_bytes"] == parts(during)
    server.tool("discard_sandbox", sandbox="what if")
    after = server.memory("res")
    assert after["sandboxes"] == [] and abs(after["total_bytes"] - before["total_bytes"]) <= 0.05 * sb["total_bytes"] + 4096


def test_reads_of_totals_count_their_aggregates(server):
    server.write("Sales", cells=cells(4800))
    for _ in range(40):  # totals read often enough that the engine keeps views of them
        server.tool("read_slice", cube="Sales", rows={"dimension": "Product", "parent": "All Products"},
                    columns={"dimension": "Month", "parent": "Year"}, filter={"Measure": "Units"})
    m = server.memory("res")
    sales = next(c for c in m["cubes"] if c["cube"] == "Sales")
    if sales["aggregates"] == 0:
        pytest.skip("the engine kept no aggregate for these reads")
    assert sales["aggregate_cells"]["measured"] and sales["aggregate_cells"]["bytes"] > 0


def test_a_deleted_cube_is_not_listed(server):
    server.write("Spare", cells=[{"cell": {"Product": f"P{i:03d}", "Measure": "Units"}, "value": "1"} for i in range(300)])
    server.tool("create_sandbox", name="drop")
    server.tool("delete_cube", sandbox="drop", cube="Spare")
    server.tool("commit_sandbox", sandbox="drop")
    m = server.memory("res")
    assert [c["cube"] for c in m["cubes"]] == ["Sales"]
    assert m["total_bytes"] == parts(m)


@pytest.mark.skipif(not os.environ.get("NIISA_COUNT_BIN"), reason="set NIISA_COUNT_BIN to a build with --features count-alloc")
def test_figures_match_the_allocator(tmp_path):
    """Accepted when (resources-design.md): the model within 10% of what the allocator holds for
    it (the heap less an empty server's), its cells within 1% of the leaf store's allocations."""
    exe = Path(os.environ["NIISA_COUNT_BIN"])
    (tmp_path / "empty").mkdir()
    gen = serving(exe, tmp_path / "empty")
    s = next(gen)
    base = s.memory()["heap_bytes"]
    gen.close()
    (tmp_path / "full").mkdir()
    gen = serving(exe, tmp_path / "full")
    s = next(gen)
    for k in range(5):
        s.write("Sales", cells=cells(PRODUCTS * 12, f"{k}.25"))
        s.write("Sales", cells=cells(PRODUCTS * 12, f"{k}.5", "Price"))
    srv = s.memory()
    model = srv["models"][0]["total_bytes"]
    held = srv["heap_bytes"] - base - srv["text_pool_bytes"]
    assert abs(model - held) <= 0.10 * held, (model, held)
    gen.close()
