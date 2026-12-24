# SPDX-License-Identifier: AGPL-3.0-only
"""Latency of agent tool calls through the Rust MCP server on a large model.

Starts `niisa serve ENGINE_DIR`, sends realistic calls over stdio and reports, per kind of
call, the round trip seen by the client and the server's own time (from its call log): median,
95th percentile and max. Cells come from the model's real input data, so leaf reads, writes and
spreads touch populated regions.

  python benchmarks/api_latency.py generated/standard10m [--reps 20] [--out benchmarks/DATE/api_standard10m.json]
"""

import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "engine" / "target" / "release" / "niisa"


class Server:
    def __init__(self, engine_dir, call_log):
        env = {**os.environ, "NIISA_CALL_LOG": str(call_log)}
        start = time.time()
        self.proc = subprocess.Popen([str(BINARY), "serve", str(engine_dir), "--memory-only"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env=env)
        self.next_id = 0
        self.call("initialize", {"protocolVersion": "2025-03-26"}, method=True)
        self.load_s = time.time() - start

    def call(self, name, args=None, method=False):
        self.next_id += 1
        msg = ({"jsonrpc": "2.0", "id": self.next_id, "method": name, "params": args or {}} if method else
               {"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})
        t = time.perf_counter()
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        ms = (time.perf_counter() - t) * 1000
        resp = json.loads(line)
        if method:
            return resp
        if "error" in resp:
            raise RuntimeError(f"{name} {args}: {resp['error']}")
        body = json.loads(resp["result"]["content"][0]["text"])
        return body, ms, resp["result"]["isError"]

    def rss_mb(self):
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(self.proc.pid)], capture_output=True, text=True).stdout
        return int(out.strip()) / 1024

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=60)


class Model:
    """Names from api.json: each element's name, parents and children, per dimension of Finance."""

    def __init__(self, engine_dir):
        api = json.load(open(Path(engine_dir) / "api.json"))
        self.cube = next(c for c in api["cubes"] if c["name"] == "Finance")
        self.dims = [api["dimensions"][i] for i in self.cube["dims"]]

    def ancestors(self, dim, name):
        els = dim["elements"]
        idx = {e["name"]: i for i, e in enumerate(els)}
        out, stack = [], [idx[name]]
        while stack:
            for p in els[stack.pop()]["parents"]:
                p = p[1]  # [hierarchy, parent id, weight]
                out.append(els[p]["name"])
                stack.append(p)
        return out


def sample_inputs(model_dir, n, rng):
    f = pq.ParquetFile(Path(model_dir) / "data" / "Finance.parquet")
    table = next(f.iter_batches(batch_size=200_000, columns=[n for n in f.schema_arrow.names if n != "value"])).to_pylist()
    return rng.sample(table, n)


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("model_dir")
    ap.add_argument("--reps", type=int, default=20)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out")
    a = ap.parse_args()
    rng = random.Random(a.seed)
    model_dir = Path(a.model_dir)
    engine_dir = model_dir / "engine"
    model = Model(engine_dir)
    dim_names = [d["name"] for d in model.dims]
    inputs = sample_inputs(model_dir, a.reps * 4, rng)

    def leaf(row):
        return {d: row[d] for d in dim_names}

    def rolled(row, levels=1):
        """The input's cell with some dimensions rolled up to an ancestor (a total that has data)."""
        cell = leaf(row)
        for d in rng.sample(model.dims, k=min(len(model.dims), 1 + levels)):
            anc = model.ancestors(d, cell[d["name"]])
            if anc:
                cell[d["name"]] = rng.choice(anc)
        return cell

    def top(row):
        """Only Scenario, Measure and Account kept from the input: a high-level total."""
        return {d: row[d] for d in ["Scenario", "Measure", "Account"]}

    log = Path(tempfile.mkdtemp()) / "calls.jsonl"
    srv = Server(engine_dir, log)
    print(f"loaded in {srv.load_s:.1f} s, RSS {srv.rss_mb():.0f} MB", file=sys.stderr)
    times = {}

    def run(kind, tool, args):
        n_before = sum(1 for _ in open(log)) if log.exists() else 0
        body, ms, is_error = srv.call(tool, args)
        if is_error:
            raise RuntimeError(f"{kind}: {tool} {json.dumps(args)[:300]} -> {json.dumps(body)[:300]}")
        rows = [json.loads(line) for line in open(log)][n_before:]
        times.setdefault(kind, []).append((ms, rows[-1]["server_ms"] if rows else None))
        return body

    run("describe_model", "describe_model", {})
    for i in range(a.reps):
        row = inputs[i]
        run("search_elements", "search_elements", {"query": rng.choice(list(leaf(row).values()))[:6]})
        run("read_cells: 1 input leaf", "read_cells", {"cube": "Finance", "cells": [leaf(row)]})
        run("read_cells: 20 mixed totals", "read_cells", {"cube": "Finance", "cells": [rolled(inputs[(i + k) % len(inputs)], k % 4) for k in range(20)]})
        run("read_cells: top total", "read_cells", {"cube": "Finance", "cells": [top(row)]})
        run("read_slice: entities x time", "read_slice", {"cube": "Finance", "rows": {"dimension": "Entity", "leaves": False, "parent": "Group"},
                                                          "columns": {"dimension": "Time", "parent": row["Time"][:6]}, "filter": top(row)})
        run("read_slice: products under a total, top 20", "read_slice", {"cube": "Finance", "rows": {"dimension": "Product", "leaves": True},
                                                                         "filter": {**top(row), "Entity": row["Entity"]}, "top": 20})
        sb = run("create_sandbox", "create_sandbox", {"name": f"bench{i}"})["sandbox"]
        cells = [{"cell": leaf(inputs[(i * 7 + k) % len(inputs)]), "value": f"{rng.randint(1, 99999)}.00"} for k in range(10)]
        run("write_cells: 10 leaves", "write_cells", {"sandbox": sb, "cube": "Finance", "cells": cells})
        run("read_cells: top total in sandbox", "read_cells", {"cube": "Finance", "sandbox": sb, "cells": [top(row)]})
        total = rolled(row, 2)
        current = run("read_cells: spread target", "read_cells", {"cube": "Finance", "sandbox": sb, "cells": [total]})["cells"][0]["value"]
        if current not in (None, "0"):
            run("write_cells: proportional spread", "write_cells",
                {"sandbox": sb, "cube": "Finance", "mode": "scale", "cells": [{"cell": total, "value": "1.05"}]})
        run("explain_cell: top total", "explain_cell", {"cube": "Finance", "sandbox": sb, "cell": top(row)})
        run("drill_through: total, 50 rows", "drill_through", {"cube": "Finance", "sandbox": sb, "cell": total, "limit": 50})
        run("diff_sandbox", "diff_sandbox", {"sandbox": sb, "limit": 50})
        if i % 2 == 0:
            run("commit_sandbox", "commit_sandbox", {"sandbox": sb})
        else:
            run("discard_sandbox", "discard_sandbox", {"sandbox": sb})
        print(f"rep {i + 1}/{a.reps}", file=sys.stderr)
    result = {"model": str(model_dir), "load_s": round(srv.load_s, 1), "rss_mb": round(srv.rss_mb()), "reps": a.reps, "calls": {}}
    for kind, xs in times.items():
        client = [x[0] for x in xs]
        server = [x[1] for x in xs if x[1] is not None]
        result["calls"][kind] = {"n": len(xs), "client_ms": {"p50": round(statistics.median(client), 2), "p95": round(pct(client, 95), 2), "max": round(max(client), 2)},
                                 "server_ms": {"p50": round(statistics.median(server), 2), "p95": round(pct(server, 95), 2), "max": round(max(server), 2)}}
    srv.close()
    text = json.dumps(result, indent=1)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(text)
    print(f"{'call':46} {'n':>3} {'p50 ms':>9} {'p95 ms':>9} {'max ms':>9}   (server p50)")
    for kind, r in result["calls"].items():
        c = r["client_ms"]
        print(f"{kind:46} {r['n']:3} {c['p50']:9.2f} {c['p95']:9.2f} {c['max']:9.2f}   ({r['server_ms']['p50']:.2f})")
    print(f"load {result['load_s']} s, RSS {result['rss_mb']} MB")


if __name__ == "__main__":
    main()
