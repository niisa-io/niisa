# SPDX-License-Identifier: AGPL-3.0-only
"""The speed gate for rights rules (docs/data-driven-rights.md, step 4d).

The same rights given two ways, and no rights, timed on the Rust server:

- free:   a role with no rights rules (the no-rights baseline);
- stored: rights from stored values in a cube over every dimension the right varies over
          (Product, Month, Version), one code per combination, read by a rights rule;
- rule:   a rights rule over a small status cube: if(Status![Closed] = 1, "read", "write");
- grants: element grants (security step 6): write on Year and read on Feb in Month, write on All
          in Product, so the role is limited in both dimensions.

All three give the same rights: Feb is read only for every product. Each kind of call is timed per
role, as the client sees it and as the server does (its debug log's time per call), median and
95th percentile over --reps: read_slice, read_cells,
write_cells, a spread, a commit, and the first read after a commit that changes a deciding cell
(which works the rights out again).

  python benchmarks/rights_speed.py --products 30000 [--reps 20] [--out FILE.json]
"""

import argparse
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("NIISA_BIN", ROOT / "engine" / "target" / "release" / "niisa"))
DURABLE = False
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
PEOPLE = ("boss", "free", "stored", "rule", "grants")
ROLES = ("free", "stored", "rule", "grants")
GROUP = 300  # products per group


def product(i):
    return f"P{i:06d}"


def build(folder, products):
    d = folder / "B"
    d.mkdir(parents=True)
    groups = (products + GROUP - 1) // GROUP
    tree = ["All"]
    for g in range(groups):
        tree.append(f"  G{g:04d}")
        tree += [f"    {product(i)}" for i in range(g * GROUP, min(products, (g + 1) * GROUP))]
    doc = {"format": 1, "name": "B",
           "dimensions": [{"name": "Product", "hierarchies": {"Main": tree}},
                          {"name": "Month", "hierarchies": {"Main": ["Year"] + [f"  {m}" for m in MONTHS]}},
                          {"name": "Version", "elements": {"Actual": {}, "Budget": {}}},
                          {"name": "Measure", "elements": {"Units": {}, "Price": {}}},
                          {"name": "Flag", "elements": {"Closed": {}}}],
           "cubes": [{"name": "Sales", "dimensions": ["Product", "Month", "Version", "Measure"]},
                     {"name": "Status", "dimensions": ["Month", "Version", "Flag"]},
                     {"name": "Rights", "dimensions": ["Product", "Month", "Version"]}]}
    (d / "model.json").write_text(json.dumps(doc))
    subprocess.run([str(BINARY), "compile", str(d)], check=True, capture_output=True)
    return groups


def cli(folder, *args):
    subprocess.run([str(BINARY), *args, "--models", str(folder)], check=True, capture_output=True, text=True, timeout=60)


class Sessions:
    def __init__(self, folder, imports):
        self.dir = Path(tempfile.mkdtemp(prefix="niisa"))
        sock = self.dir / "s.sock"
        env = {**os.environ, "NIISA_IMPORT_DIR": str(imports)}
        self.log_dir = self.dir / "logs"
        # --durable: commits and open sandboxes saved to disk, as a real server (docs/durable-sandboxes.md)
        saving = [] if DURABLE else ["--memory-only"]
        self.proc = subprocess.Popen([str(BINARY), "serve", str(folder), "--models", *saving, "--socket", str(sock),
                                      "--log-level", "debug", "--log-dir", str(self.log_dir)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        self.clients, self.n, self.seq, self.tables = {}, 0, [], []  # seq: each tool call, in order, and its label
        for p in PEOPLE:
            self.clients[p] = subprocess.Popen([str(BINARY), "connect", str(sock), "--wait", "120", "--principal", p],
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.send(p, {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": p, "version": "1"}}})

    def send(self, who, msg):
        c = self.clients[who]
        c.stdin.write(json.dumps(msg) + "\n")
        c.stdin.flush()
        return json.loads(c.stdout.readline())

    def call(self, who, tool, args, ok=True, label=None):
        self.n += 1
        self.seq.append((tool, label))
        t = time.perf_counter()
        r = self.send(who, {"jsonrpc": "2.0", "id": self.n, "method": "tools/call",
                            "params": {"name": tool, "arguments": {"model": "B", **args}}})
        ms = (time.perf_counter() - t) * 1000
        body = json.loads(r["result"]["content"][0]["text"])
        if ok and r["result"]["isError"]:
            raise RuntimeError(f"{who} {tool}: {body}")
        return body, ms

    def server_ms(self):
        """Per label, the server's own times, the call log's entries matched to the calls in order."""
        calls = []
        for f in sorted(self.log_dir.glob("*.log*")):
            for line in f.read_text().splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("kind") == "call":
                    calls.append(e)
                elif e.get("kind") == "rights_table":
                    self.tables.append(e)
        calls.sort(key=lambda e: e["ts"])
        assert [e["tool"] for e in calls] == [t for t, _ in self.seq], (len(calls), len(self.seq))
        out = {}
        for e, (_, label) in zip(calls, self.seq):
            if label:
                out.setdefault(label, []).append(e["ms"])
        return out

    def close(self):
        for c in self.clients.values():
            c.kill()
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


def cell(p, m, v="Budget", x="Units"):
    return {"Product": p, "Month": m, "Version": v, "Measure": x}


def summary(ms):
    ms = sorted(ms)
    return {"median_ms": round(statistics.median(ms), 2), "p95_ms": round(ms[int(0.95 * (len(ms) - 1))], 2), "n": len(ms)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--products", type=int, default=30000)
    ap.add_argument("--reps", type=int, default=20)
    ap.add_argument("--out")
    ap.add_argument("--durable", action="store_true", help="save commits and open sandboxes to disk, as a real server does")
    a = ap.parse_args()
    global DURABLE
    DURABLE = a.durable
    rnd = random.Random(7)
    work = Path(tempfile.mkdtemp(prefix="rights-speed", dir=os.environ.get("NIISA_BENCH_DIR")))
    folder, imports = work / "models", work / "import"
    folder.mkdir()
    imports.mkdir()
    t0 = time.time()
    groups = build(folder, a.products)
    with open(imports / "sales.csv", "w") as f:
        f.write("Product,Month,Version,Measure,value\n")
        for i in range(a.products):
            for m in MONTHS:
                for v in ("Actual", "Budget"):
                    f.write(f"{product(i)},{m},{v},Units,{(i * 7 + len(m)) % 50 + 1}\n")
    with open(imports / "rights.csv", "w") as f:  # the stored rights: 2 (read) in Feb, 3 (write) elsewhere
        f.write("Product,Month,Version,value\n")
        for i in range(a.products):
            for m in MONTHS:
                for v in ("Actual", "Budget"):
                    f.write(f"{product(i)},{m},{v},{2 if m == 'Feb' else 3}\n")
    cli(folder, "principal", "boss", "--role", "server-admin")
    for p in ROLES:
        cli(folder, "principal", p, "--role", p)
        cli(folder, "grant", p, "B", "write")
    s = Sessions(folder, imports)
    out = {"products": a.products, "groups": groups, "reps": a.reps, "binary": str(BINARY), "setup_s": None, "calls": {}}
    try:
        s.call("boss", "load_data", {"cube": "Sales", "file": "sales.csv"})
        s.call("boss", "load_data", {"cube": "Rights", "file": "rights.csv"})
        s.call("boss", "write_cells", {"cube": "Status", "cells": [{"cell": {"Month": "Feb", "Version": v, "Flag": "Closed"}, "value": "1"}
                                                                  for v in ("Actual", "Budget")]})
        s.call("boss", "create_sandbox", {"name": "r"})
        s.call("boss", "save_rights", {"sandbox": "r", "role": "stored", "cube": "Sales",
                                       "rule": 'if(Rights![] = 1, "none", if(Rights![] = 2, "read", "write"))'})
        s.call("boss", "save_rights", {"sandbox": "r", "role": "rule", "cube": "Sales", "rule": 'if(Status![Closed] = 1, "read", "write")'})
        for dim, el, right in (("Month", "Year", "write"), ("Month", "Feb", "read"), ("Product", "All", "write")):
            s.call("boss", "save_grant", {"sandbox": "r", "dimension": dim, "role": "grants", "element": el, "right": right})
        s.call("boss", "commit_sandbox", {"sandbox": "r"})
        out["setup_s"] = round(time.time() - t0, 1)
        print(f"setup {out['setup_s']} s, {a.products} products", file=sys.stderr)
        # each role's rights worked out once, and the answers checked to agree
        feb = [cell(product(i), "Feb") for i in range(3)] + [cell(product(i), "Mar") for i in range(3)]
        for who in ROLES:
            body, _ = s.call(who, "read_cells", {"cube": "Sales", "cells": feb})
            marks = [c.get("access") for c in body["cells"]]
            want = [None] * 6 if who == "free" else ["read"] * 3 + [None] * 3
            assert marks == want, (who, marks)
        times = {who: {k: [] for k in ("read_slice", "read_cells", "write_cells", "spread", "commit", "first_read_after_deciding_commit")}
                 for who in ROLES}
        for rep in range(a.reps):
            g = rnd.randrange(groups)
            picks = [product(rnd.randrange(a.products)) for _ in range(100)]
            order = [ROLES[(rep + j) % len(ROLES)] for j in range(len(ROLES))]  # each role first in turn
            for who in order:
                t = times[who]
                _, ms = s.call(who, "read_slice", {"cube": "Sales", "rows": {"dimension": "Product", "parent": f"G{g:04d}"},
                                                   "columns": {"dimension": "Month", "subset": "#_All"}, "filter": {"Version": "Budget", "Measure": "Units"}},
                               label=(who, "read_slice"))
                t["read_slice"].append(ms)
                _, ms = s.call(who, "read_cells", {"cube": "Sales", "cells": [cell(p, rnd.choice(MONTHS)) for p in picks]}, label=(who, "read_cells"))
                t["read_cells"].append(ms)
                sb = f"{who}{rep}"
                s.call(who, "create_sandbox", {"name": sb})
                _, ms = s.call(who, "write_cells", {"sandbox": sb, "cube": "Sales",
                                                    "cells": [{"cell": cell(p, rnd.choice(["Mar", "Apr", "May"])), "value": str(rep + 1)} for p in picks]},
                               label=(who, "write_cells"))
                t["write_cells"].append(ms)
                _, ms = s.call(who, "write_cells", {"sandbox": sb, "cube": "Sales", "spread": "equal",
                                                    "cells": [{"cell": cell(f"G{g:04d}", "Jun"), "value": str(1000 + rep)}]}, label=(who, "spread"))
                t["spread"].append(ms)
                _, ms = s.call(who, "commit_sandbox", {"sandbox": sb}, label=(who, "commit"))
                t["commit"].append(ms)
            # a deciding cell changes for each way: Dec closes, then opens again (Status), one
            # product's Dec turns read only, then writable again (Rights)
            s.call("boss", "write_cells", {"cube": "Status", "cells": [{"cell": {"Month": "Dec", "Version": "Budget", "Flag": "Closed"},
                                                                       "value": "1" if rep % 2 == 0 else ""}]})
            s.call("boss", "write_cells", {"cube": "Rights", "cells": [{"cell": {"Product": product(0), "Month": "Dec",
                                                                                "Version": "Budget"}, "value": "2" if rep % 2 == 0 else "3"}]})
            for who in order:
                _, ms = s.call(who, "read_slice", {"cube": "Sales", "rows": {"dimension": "Product", "parent": f"G{g:04d}"},
                                                   "columns": {"dimension": "Month", "subset": "#_All"}, "filter": {"Version": "Budget", "Measure": "Units"}},
                               label=(who, "first_read_after_deciding_commit"))
                times[who]["first_read_after_deciding_commit"].append(ms)
        for who, t in times.items():
            out["calls"][who] = {k: summary(v) for k, v in t.items()}
        s.proc.terminate()
        s.proc.wait()
        out["server"] = {who: {} for who in times}
        for (who, kind), ms in s.server_ms().items():
            out["server"][who][kind] = summary(ms)
        tables = {}
        for e in s.tables:  # the work on rights tables, in microseconds, per rule and how
            tables.setdefault(f"{e['how']} rule {e['rule']}", []).append(e.get("us", e.get("partial_us")))
        out["rights_tables_us"] = {k: {"median": statistics.median(v), "max": max(v), "n": len(v)} for k, v in tables.items()}
    finally:
        s.close()
        shutil.rmtree(work, ignore_errors=True)
    text = json.dumps(out, indent=1)
    print(text)
    if a.out:
        Path(a.out).write_text(text)
    for part in ("calls", "server"):
        print(f"{part:36}" + "".join(f"{w:>10}" for w in ROLES) + "  (median ms)", file=sys.stderr)
        for k in out[part]["free"]:
            print(f"{k:36}" + "".join(f"{out[part][w][k]['median_ms']:>10}" for w in ROLES), file=sys.stderr)


if __name__ == "__main__":
    main()
