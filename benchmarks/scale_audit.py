# SPDX-License-Identifier: AGPL-3.0-only
"""Scale audit (Nov 26): the import paths at 10k to 1M elements and 1M to 10M cells, against the
targets agreed for a cloud machine: 1M elements under 30 s, 1M elements with 8 attributes under
60 s, 10M cells under 10 s (1,000,000 cells a second for a plain load, set Nov 27). Each test runs in a fresh durable server on a model of its own, so
one test's memory does not weigh on the next. Prints a line per step and appends it, as JSON, to
OUT_DIR/results.jsonl: seconds, the server's memory (resident now and at most, Linux), and the
answer's counts. A step that fails is recorded and the audit goes on.

    .venv/bin/python benchmarks/scale_audit.py OUT_DIR [--binary PATH] [--sizes 10000,100000,1000000] [--cells 1000000,10000000]

Steps, per size N:
  elements    load_dimension: N elements into an existing dimension (--element-groups parents,
              default 1,000), from a CSV file
  move        load_dimension move: true: every element to a new parent (N moves), then a restart
  attributes  load_dimension: a new dimension of N elements with 8 text attributes, in one load
Parents (--parents): 3,000 elements into an existing dimension under 10 to 1,000 parents: a
load makes one step per parent, which is what this measures.
Per cell count C:
  cells       load_data: C cells into an empty cube (Item x Month), the same file again (nothing
              changes), a restart, then reading one leaf, one group total, the grand total and a
              1,000 x 12 grid of totals, writing one leaf (written and committed in one call) and
              spreading a new value over one group's leaves (items / 1,000 x 12 cells).
Per size N of --wide (default 1,000,000):
  wide        one dimension of N elements in a cube that holds data: two hierarchies, two attributes,
              a price rule and 10 input cells an element. Loads, reads, writes, then changes to the
              dimension while the cube is full (add, move, rename, delete, put back, a new attribute),
              a restart, and a kill -9 in the middle of a load. After each change every group's,
              brand's and month's totals are compared with sums this script keeps itself; a
              difference is recorded as an error.
Each step with a limit (FIXED, SCALED) gets "limit" and "verdict" (ok, OVER or error); the audit
ends with a list of the steps over their limits and exits 1 when there are any."""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GROUPS = 1000
# Time limits agreed with the user (Nov 27). Reads, writes and structure calls hold at every size;
# loads and restarts are given at a size and scale with it (never under 1 s). A step over its
# limit is recorded as over: it counts as a break, the same as a crash or a wrong number.
FIXED = {"cells read leaf": 0.1, "cells read total": 0.1, "cells read group": 0.1, "cells read 1000x12": 1.0,
         "cells write one": 0.2, "cells write spread": 5.0,
         "wide read leaf": 0.1, "wide read group": 0.1, "wide read total": 0.1, "wide read 1000 groups": 1.0,
         "wide write one": 0.2, "wide write spread": 5.0, "wide add one": 5.0, "wide add one commit": 5.0,
         "wide move one": 5.0, "wide move one commit": 5.0, "wide rename": 5.0, "wide rename commit": 5.0,
         "wide delete one": 5.0, "wide delete one commit": 5.0, "wide put back": 5.0, "wide put back commit": 5.0,
         "wide add attribute": 5.0, "wide add attribute commit": 5.0}
SCALED = {"elements": (1_000_000, 30), "move": (1_000_000, 30), "attributes (new dim)": (1_000_000, 60),
          # plain cell loads (existing elements, no rules): 1,000,000 cells a second (the user, Nov 27)
          "cells load": (10_000_000, 10), "cells same again": (10_000_000, 10),
          # a month's cells (a twelfth) into the full cube: the time follows the cells loaded,
          # not the cube's size (incremental cube files, Nov 28)
          "cells load a month": (120_000_000, 10),
          "elements restart": (1_000_000, 60), "attributes restart": (1_000_000, 60), "cells restart": (10_000_000, 60),
          "wide elements": (1_000_000, 60), "wide cells load": (1_000_000, 10), "wide restart": (1_000_000, 60),
          "wide restart after kill": (1_000_000, 60)}


def limit(step: str, size: int):
    """The step's limit in seconds, or None."""
    if step in FIXED:
        return FIXED[step]
    key = "elements" if step.startswith("elements (") else step
    if key in SCALED:
        at, secs = SCALED[key]
        return max(1.0, secs * size / at)
    return None
ATTRS = [f"A{i}" for i in range(1, 9)]


def memory(pid: int) -> dict:
    """Resident memory now and at most (VmRSS, VmHWM), in MB; empty where /proc is absent."""
    try:
        text = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        if line.startswith(("VmRSS:", "VmHWM:")):
            out[line.split(":")[0]] = round(int(line.split()[1]) / 1024, 1)
    return {"rss_mb": out.get("VmRSS"), "peak_mb": out.get("VmHWM")}


class Server:
    def __init__(self, exe: Path, engine: Path):
        self.proc = subprocess.Popen([str(exe), "serve", str(engine)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True)
        self.n = 0

    def call(self, tool: str, args: dict) -> tuple:
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.proc.stdin.flush()
        t = time.time()
        line = self.proc.stdout.readline()
        secs = time.time() - t
        if not line:
            raise RuntimeError(f"{tool}: the server ended")
        r = json.loads(line)["result"]
        body = json.loads(r["content"][0]["text"])
        if r.get("isError"):
            raise RuntimeError(f"{tool}: {json.dumps(body)[:400]}")
        return body, secs

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=600)


def record(out: Path, step: str, size: int, **fields):
    lim = limit(step, size)
    if lim is not None:
        fields["limit"] = round(lim, 2)
        fields["verdict"] = "error" if "error" in fields else ("ok" if fields.get("seconds", 0) <= lim else "OVER")
    row = {"step": step, "size": size, **fields}
    with open(out / "results.jsonl", "a") as f:
        f.write(json.dumps(row) + "\n")
    shown = "  ".join(f"{k} {v}" for k, v in fields.items())
    print(f"{step:<22} {size:>10,}  {shown}", flush=True)


def compiled(exe: Path, d: Path, doc: dict) -> Path:
    subprocess.run(["rm", "-rf", str(d)], check=True)
    (d / "import").mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(doc))
    t = time.time()
    subprocess.run([str(exe), "compile", str(d), "--out", str(d / "engine")], check=True, capture_output=True)
    return d / "engine", time.time() - t


def groups_doc(name: str) -> dict:
    lines = ["All"] + [f"  G{g:04d}" for g in range(GROUPS)]
    return {"format": 1, "name": name, "dimensions": [{"name": "Item", "hierarchies": {"Main": lines}},
                                                    {"name": "Month", "hierarchies": {"Year": ["Year"] + [f"  M{m:02d}" for m in range(1, 13)]}}],
            "cubes": [{"name": "Sales", "dimensions": ["Item", "Month"], "default_type": "fixed(2)"}]}


def step(out: Path, name: str, size: int, server: Server, tool: str, args: dict, keys=("cells_changed", "added", "moved", "rows")) -> dict:
    try:
        body, secs = server.call(tool, args)
    except Exception as e:  # noqa: BLE001 (recorded, and the audit goes on)
        record(out, name, size, error=str(e)[:300], **memory(server.proc.pid))
        return {}
    record(out, name, size, seconds=round(secs, 2), **{k: body[k] for k in keys if k in body}, **memory(server.proc.pid))
    return body


def elements(exe: Path, out: Path, n: int, groups: int = GROUPS):
    doc = groups_doc("Elements")
    doc["dimensions"][0]["hierarchies"]["Main"] = ["All"] + [f"  G{g:04d}" for g in range(groups)]
    engine, _ = compiled(exe, out / f"elements{n}-{groups}", doc)
    imp = engine.parent / "import"
    with open(imp / "items.csv", "w") as f:
        f.write("element,parent\n")
        for i in range(n):
            f.write(f"I{i:07d},G{i % groups:04d}\n")
    new_groups = max(1, groups // 2)
    with open(imp / "moved.csv", "w") as f:  # every element to a new group
        f.write("element,parent\n")
        for g in range(new_groups):
            f.write(f"H{g:04d},All\n")
        for i in range(n):
            f.write(f"I{i:07d},H{(i * 7) % new_groups:04d}\n")
    s = Server(exe, engine)
    step(out, f"elements ({groups} parents)", n, s, "load_dimension", {"dimension": "Item", "file": "items.csv"}, keys=("added", "steps"))
    step(out, "move", n, s, "load_dimension", {"dimension": "Item", "file": "moved.csv", "move": True})
    s.close()
    t = time.time()
    s = Server(exe, engine)
    _, _ = s.call("describe_model", {})
    record(out, "elements restart", n, seconds=round(time.time() - t, 2), **memory(s.proc.pid))
    s.close()


def attributes(exe: Path, out: Path, n: int):
    engine, _ = compiled(exe, out / f"attributes{n}", groups_doc("Attributes"))
    rng = random.Random(n)
    with open(engine.parent / "import" / "customers.csv", "w") as f:
        f.write("element,parent," + ",".join(ATTRS) + "\n")
        f.write("All Customers," + "," * len(ATTRS) + "\n")
        for g in range(GROUPS):
            f.write(f"R{g:04d},All Customers" + "," * len(ATTRS) + "\n")
        for i in range(n):
            f.write(f"C{i:07d},R{i % GROUPS:04d}," + ",".join(f"{a}-{rng.randrange(5000)}" for a in ATTRS) + "\n")
    s = Server(exe, engine)
    step(out, "attributes (new dim)", n, s, "load_dimension", {"dimension": "Customer", "file": "customers.csv"})
    s.close()
    t = time.time()
    s = Server(exe, engine)
    s.call("describe_model", {})
    record(out, "attributes restart", n, seconds=round(time.time() - t, 2), **memory(s.proc.pid))
    s.close()


def cells(exe: Path, out: Path, c: int):
    items = c // 12
    doc = groups_doc("Cells")
    lines = ["All"]
    for g in range(GROUPS):
        lines.append(f"  G{g:04d}")
        lines += [f"    I{i:07d}" for i in range(g, items, GROUPS)]
    doc["dimensions"][0]["hierarchies"]["Main"] = lines
    engine, compile_secs = compiled(exe, out / f"cells{c}", doc)
    record(out, "cells compile model", c, seconds=round(compile_secs, 2), items=items)
    rng = random.Random(c)
    with open(engine.parent / "import" / "sales.csv", "w") as f:
        f.write("Item,Month,value\n")
        for i in range(items):
            for m in range(1, 13):
                f.write(f"I{i:07d},M{m:02d},{rng.randint(1, 10**7) / 100:.2f}\n")
    s = Server(exe, engine)
    step(out, "cells load", c, s, "load_data", {"cube": "Sales", "file": "sales.csv"})
    step(out, "cells same again", c, s, "load_data", {"cube": "Sales", "file": "sales.csv"})
    with open(engine.parent / "import" / "month.csv", "w") as f:
        f.write("Item,Month,value\n")
        for i in range(items):
            f.write(f"I{i:07d},M03,{rng.randint(1, 10**7) / 100:.2f}\n")
    for n in range(3):  # a few, so segments and a fold are both in the times
        step(out, "cells load a month", c, s, "load_data", {"cube": "Sales", "file": "month.csv", "mode": "add"} if n else {"cube": "Sales", "file": "month.csv"})
    s.close()
    t = time.time()
    s = Server(exe, engine)
    s.call("describe_model", {})
    record(out, "cells restart", c, seconds=round(time.time() - t, 2), **memory(s.proc.pid))
    step(out, "cells read leaf", c, s, "read_cells", {"cube": "Sales", "cells": [{"Item": "I0000000", "Month": "M01"}]}, keys=())
    step(out, "cells read group", c, s, "read_cells", {"cube": "Sales", "cells": [{"Item": "G0000", "Month": "Year"}]}, keys=())
    step(out, "cells read total", c, s, "read_cells", {"cube": "Sales", "cells": [{"Item": "All", "Month": "Year"}]}, keys=())
    step(out, "cells read 1000x12", c, s, "read_slice", {"cube": "Sales", "rows": {"dimension": "Item", "parent": "All"},
                                                        "columns": {"dimension": "Month", "parent": "Year"}, "limit": 1000}, keys=())
    step(out, "cells write one", c, s, "write_cells", {"cube": "Sales", "cells": [{"cell": {"Item": "I0000001", "Month": "M02"}, "value": "123.45"}]})
    step(out, "cells write spread", c, s, "write_cells", {"cube": "Sales", "cells": [{"cell": {"Item": "G0001", "Month": "Year"}, "value": "1000000.00"}], "spread": "proportional"})
    s.close()


class Wide:
    """The wide test's own record of the cube: what every total must be. Amounts are whole cents."""

    def __init__(self, n: int):
        rng = random.Random(n)
        self.rng = rng
        self.groups = [f"G{g:04d}" for g in range(GROUPS)]
        self.group = [i % GROUPS for i in range(n)]
        self.brand = [(i * 7 + i // GROUPS) % BRANDS for i in range(n)]
        self.cells = [{m: (rng.randint(1, 100), rng.randint(1, 10000)) for m in rng.sample(range(1, 13), 5)} for _ in range(n)]

    def totals(self) -> dict:
        out = {}
        for i, months in enumerate(self.cells):
            for m, (units, price) in months.items():
                for key in ((0, self.group[i]), (1, self.brand[i]), (2, m), (3, 0)):
                    t = out.setdefault(key, [0, 0])
                    t[0] += units
                    t[1] += units * price
        return out


BRANDS = 500


def cents(text) -> int:
    return int(Decimal(text or 0) * 100)


def wide_check(out: Path, when: str, n: int, s: Server, w: Wide) -> bool:
    """Compare every group's, brand's and month's units and sales with the script's own sums."""
    try:
        want = w.totals()
        cells = [({"Item": g, "Month": "Year"}, (0, i)) for i, g in enumerate(w.groups)]
        cells += [({"Item": f"B{b:03d}", "Month": "Year"}, (1, b)) for b in range(BRANDS)]
        cells += [({"Item": top, "Month": f"M{m:02d}"}, (2, m)) for m in range(1, 13) for top in ("All", "All Brands")]
        cells += [({"Item": top, "Month": "Year"}, (3, 0)) for top in ("All", "All Brands")]
        asked = [({**c, "Measure": measure}, want.get(key, [0, 0])[k] * (1 if k else 100))
                 for c, key in cells for k, measure in enumerate(("Units", "Sales"))]
        bad, compared = [], len(asked)
        for at in range(0, len(asked), 500):  # read_cells takes up to 500
            part = asked[at:at + 500]
            body, _ = s.call("read_cells", {"cube": "Sales", "cells": [c for c, _ in part]})
            if len(body["cells"]) != len(part):
                raise RuntimeError("read_cells left cells out")
            bad += [c for (c, v), x in zip(part, body["cells"]) if cents(x["value"]) != v]
        fields = {"compared": compared, "wrong": len(bad)}
        if bad:
            fields["error"] = f"wrong totals: {bad[:5]}"
    except Exception as e:  # noqa: BLE001
        fields = {"error": str(e)[:300]}
    if "error" in fields:
        fields["verdict"] = "error"
    record(out, f"wide check {when}", n, **fields)
    return "error" not in fields


def wide(exe: Path, out: Path, n: int):
    doc = {"format": 1, "name": "Wide", "dimensions": [
        {"name": "Item", "hierarchies": {"Main": ["All"] + [f"  G{g:04d}" for g in range(GROUPS)],
                                         "Brands": ["All Brands"] + [f"  B{b:03d}" for b in range(BRANDS)]}},
        {"name": "Month", "hierarchies": {"Year": ["Year"] + [f"  M{m:02d}" for m in range(1, 13)]}},
        {"name": "Measure", "hierarchies": {m: [m] for m in ("Units", "Price", "Sales")},
         "elements": {"Units": {"type": "fixed(0)"}, "Price": {"type": "fixed(2)"}, "Sales": {"type": "fixed(2)"}}}],
        "cubes": [{"name": "Sales", "dimensions": ["Item", "Month", "Measure"], "type_dimensions": ["Measure"],
                   "default_type": "fixed(2)", "rules": ["rule Sales for leaves: [Sales] = [Units] * [Price]"]}]}
    engine, _ = compiled(exe, out / f"wide{n}", doc)
    imp, w = engine.parent / "import", Wide(n)

    def items(name: str, ids):
        with open(imp / name, "w") as f:
            f.write("element,parent,Colour,Size\n")
            for i in ids:
                f.write(f"I{i:07d},{w.groups[w.group[i]]},C{i % 12},S{i % 40}\nI{i:07d},B{w.brand[i]:03d},,\n")

    def data(name: str, ids, only=None):
        with open(imp / name, "w") as f:
            f.write("Item,Month,Measure,value\n")
            for i in ids:
                for m, (units, price) in w.cells[i].items():
                    if only is None or m == only:
                        f.write(f"I{i:07d},M{m:02d},Units,{units}\nI{i:07d},M{m:02d},Price,{price // 100}.{price % 100:02d}\n")

    def read(name: str, item: str, month: str, measure: str = "Sales"):
        step(out, f"wide read {name}", n, s, "read_cells", {"cube": "Sales", "cells": [{"Item": item, "Month": month, "Measure": measure}]}, keys=())

    def change(name: str, tool: str, args: dict, sandbox: dict | None = None) -> int:
        """One structure change in a sandbox of its own, then its commit; returns the new version."""
        sid = s.call("create_sandbox", sandbox or {})[0]["sandbox"]
        if tool:
            step(out, f"wide {name}", n, s, tool, {"sandbox": sid, **args}, keys=("cells_cleared",))
        body = step(out, f"wide {name} commit", n, s, "commit_sandbox", {"sandbox": sid}, keys=())
        return body.get("committed_version") or body.get("version") or 0

    def restart(name: str):
        t = time.time()
        server = Server(exe, engine)
        server.call("describe_model", {})
        record(out, f"wide {name}", n, seconds=round(time.time() - t, 2), **memory(server.proc.pid))
        return server

    items("items.csv", range(n))
    data("cells.csv", range(n))
    s = Server(exe, engine)
    try:
        step(out, "wide elements", n, s, "load_dimension", {"dimension": "Item", "file": "items.csv"}, keys=("elements_added", "attribute_values"))
        step(out, "wide cells load", n, s, "load_data", {"cube": "Sales", "file": "cells.csv"})
        if not wide_check(out, "after the load", n, s, w):
            return
        item, month = 1, next(iter(w.cells[1]))
        read("leaf", "I0000001", f"M{month:02d}")
        read("group", "G0001", "Year")
        read("total", "All", "Year")
        step(out, "wide read 1000 groups", n, s, "read_slice", {"cube": "Sales", "rows": {"dimension": "Item", "parent": "All"},
             "columns": {"dimension": "Month", "parent": "Year"}, "filter": {"Measure": "Sales"}, "limit": 1000}, keys=())
        step(out, "wide read by attribute", n, s, "read_slice", {"cube": "Sales", "rows": {"dimension": "Item", "parent": "All", "leaves": True,
             "where": {"Colour": "C3", "Size": "S3"}}, "filter": {"Month": "Year", "Measure": "Sales"}, "limit": 100}, keys=())
        step(out, "wide top 10 items", n, s, "read_slice", {"cube": "Sales", "rows": {"dimension": "Item", "parent": "All", "leaves": True},
             "filter": {"Month": "Year", "Measure": "Sales"}, "top": 10}, keys=())
        step(out, "wide search", n, s, "search_elements", {"query": f"{n - 1:07d}", "dimension": "Item"}, keys=())
        step(out, "wide write one", n, s, "write_cells", {"cube": "Sales", "cells": [{"cell": {"Item": "I0000001", "Month": f"M{month:02d}", "Measure": "Units"}, "value": "77"}]})
        w.cells[item][month] = (77, w.cells[item][month][1])
        sid = s.call("create_sandbox", {})[0]["sandbox"]  # the spread is thrown away: only its time is wanted
        step(out, "wide write spread", n, s, "write_cells", {"sandbox": sid, "cube": "Sales", "cells": [{"cell": {"Item": "G0002", "Month": "Year", "Measure": "Units"}, "value": "500000"}], "spread": "proportional"})
        s.call("discard_sandbox", {"sandbox": sid})

        change("add one", "add_elements", {"dimension": "Item", "under": "G0001", "elements": ["New item"]})
        change("move one", "move_element", {"dimension": "Item", "element": "I0000001", "from": "G0001", "to": "G0009"})
        w.group[1] = 9
        change("rename", "rename", {"kind": "element", "dimension": "Item", "from": "G0004", "to": "Group Four"})
        w.groups[4] = "Group Four"
        wide_check(out, "after add, move, rename", n, s, w)
        kept, w.cells[5] = w.cells[5], {}
        version = change("delete one", "delete_element", {"dimension": "Item", "element": "I0000005"})
        wide_check(out, "after a delete", n, s, w)
        t = time.time()
        sid = s.call("create_sandbox", {"revert_version": version})[0]["sandbox"]
        record(out, "wide put back", n, seconds=round(time.time() - t, 2), **memory(s.proc.pid))
        step(out, "wide put back commit", n, s, "commit_sandbox", {"sandbox": sid}, keys=())
        w.cells[5] = kept
        wide_check(out, "after putting it back", n, s, w)
        change("add attribute", "add_attribute", {"dimension": "Item", "name": "Supplier", "kind": "text", "description": "Who makes it"})

        moved = range(10, min(n, 10_010))  # 10,000 elements to other groups, their data with them
        for i in moved:
            w.group[i] = (w.group[i] + 500) % GROUPS
        items("moved.csv", moved)
        step(out, "wide move 10,000", n, s, "load_dimension", {"dimension": "Item", "file": "moved.csv", "move": True}, keys=("moved",))
        for i in range(n, n + 1000):  # 1,000 new elements, then their cells
            w.group.append(i % GROUPS)
            w.brand.append(i % BRANDS)
            w.cells.append({m: (w.rng.randint(1, 100), w.rng.randint(1, 10000)) for m in (2, 7)})
        items("more.csv", range(n, n + 1000))
        data("more_cells.csv", range(n, n + 1000))
        step(out, "wide add 1,000", n, s, "load_dimension", {"dimension": "Item", "file": "more.csv"}, keys=("elements_added",))
        step(out, "wide add 1,000 cells", n, s, "load_data", {"cube": "Sales", "file": "more_cells.csv"})
        wide_check(out, "after 10,000 moves", n, s, w)
        s.close()
        s = restart("restart")
        wide_check(out, "after a restart", n, s, w)

        before = [dict(c) for c in w.cells]  # a load cut off by kill -9: all of it or none of it
        for c in w.cells:
            if 3 in c:
                c[3] = (c[3][0] % 100 + 1, c[3][1])
        data("march.csv", range(len(w.cells)), only=3)
        t = time.time()
        step(out, "wide load a month (dry run)", n, s, "load_data", {"cube": "Sales", "file": "march.csv", "dry_run": True})
        wait = max(0.02, (time.time() - t) * 0.9)
        s.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": "load_data", "arguments": {"cube": "Sales", "file": "march.csv"}}}) + "\n")
        s.proc.stdin.flush()
        time.sleep(wait)
        s.proc.kill()
        s.proc.wait()
        s = restart("restart after kill")
        body, _ = s.call("read_cells", {"cube": "Sales", "cells": [{"Item": "All", "Month": "M03", "Measure": "Units"}]})
        applied = cents(body["cells"][0]["value"]) // 100 == w.totals()[(2, 3)][0]
        if not applied:
            w.cells = before
        wide_check(out, f"after a kill ({'all' if applied else 'none'} of the load)", n, s, w)
    finally:
        s.proc.kill() if s.proc.poll() is None else None
        s.proc.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--binary", type=Path, default=ROOT / "engine" / "target" / "release" / "niisa")
    ap.add_argument("--sizes", default="10000,100000,1000000")
    ap.add_argument("--cells", default="1000000,10000000")
    ap.add_argument("--element-groups", type=int, default=GROUPS)
    ap.add_argument("--parents", default="10,100,300,1000")
    ap.add_argument("--wide", default="1000000")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    print(f"binary {a.binary}", flush=True)
    for g in [int(x) for x in a.parents.split(",") if x]:
        try:
            elements(a.binary, a.out, 3000, g)
        except Exception as e:  # noqa: BLE001
            record(a.out, f"parents {g}", 3000, error=str(e)[:300])
    for n in [int(x) for x in a.sizes.split(",") if x]:
        for test in (lambda exe, out, n: elements(exe, out, n, a.element_groups), attributes):
            try:
                test(a.binary, a.out, n)
            except Exception as e:  # noqa: BLE001
                record(a.out, "elements or attributes", n, error=str(e)[:300])
    for c in [int(x) for x in a.cells.split(",") if x]:
        try:
            cells(a.binary, a.out, c)
        except Exception as e:  # noqa: BLE001
            record(a.out, "cells", c, error=str(e)[:300])
    for n in [int(x) for x in a.wide.split(",") if x]:
        try:
            wide(a.binary, a.out, n)
        except Exception as e:  # noqa: BLE001
            record(a.out, "wide check ended", n, error=str(e)[:300], verdict="error")
    rows = [json.loads(x) for x in (a.out / "results.jsonl").read_text().splitlines() if x.strip()]
    over = [r for r in rows if r.get("verdict") in ("OVER", "error")]
    print(f"\n{len(over)} of {sum(1 for r in rows if 'verdict' in r)} limited steps over their limits:", flush=True)
    for r in over:
        print(f"  {r['step']:<22} {r['size']:>10,}  {r.get('seconds', r.get('error'))} s, limit {r.get('limit', '-')} s", flush=True)
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main())
