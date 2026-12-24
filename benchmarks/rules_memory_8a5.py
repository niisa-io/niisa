# SPDX-License-Identifier: AGPL-3.0-only
"""A small cube with heavy rules (stage plan 8a.5): few inputs, many calculated cells. An amount
per entity and month is allocated across every product by weight, and a tax rule reads the
allocation, so the stored rule cells outnumber the inputs a thousandfold. Reports load time,
memory, a write that moves a whole allocation, and a rule change on the incremental and the
rebuild path.

    .venv/bin/python benchmarks/rules_memory_8a5.py OUT_DIR [--entities 50] [--products 20000] [--months 12]

OUT_DIR gets the model (model/), its engine (engine/) and results.json. Keep it off the
internal disk for large sizes."""

from __future__ import annotations

import argparse
import csv
import json
import random
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from structure_8a5 import rss_mb  # noqa: E402

ALLOC = "rule alloc for leaves: [Allocated] = [Amount, Product:Unallocated] * Weights![Weight]"
TAX = "rule tax for leaves: [Tax] = [Allocated] * 0.3"
TAX2 = "rule tax for leaves: [Tax] = [Allocated] * 0.25"


def make_model(out: Path, entities: int, products: int, months: int) -> None:
    rng = random.Random(7)
    ents = [f"E{i}" for i in range(entities)]
    prods = [f"P{i}" for i in range(products)]
    mons = [f"M{i:02}" for i in range(1, months + 1)]
    doc = {
        "format": 1, "name": "rules_memory",
        "dimensions": [
            {"name": "Entity", "hierarchies": {"Entities": ["All Entities"] + [f"  {e}" for e in ents]}},
            {"name": "Product", "hierarchies": {"Products": ["All Products"] + [f"  {p}" for p in prods]}, "elements": ["Unallocated"]},
            {"name": "Time", "hierarchies": {"Year": ["Year"] + [f"  {m}" for m in mons]}},
            {"name": "Account", "elements": {"Amount": {}, "Allocated": {}, "Tax": {}}},
            {"name": "Weight Measure", "elements": {"Weight": {"type": "fixed(6)"}}},
        ],
        "cubes": [
            {"name": "Sales", "dimensions": ["Entity", "Product", "Time", "Account"], "rules": [ALLOC, TAX]},
            {"name": "Weights", "dimensions": ["Product", "Weight Measure"], "type_dimensions": ["Weight Measure"]},
        ],
    }
    (out / "data").mkdir(parents=True, exist_ok=True)
    (out / "model.json").write_text(json.dumps(doc))
    with open(out / "data" / "Sales.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Entity", "Product", "Time", "Account", "value"])
        for e in ents:
            for m in mons:
                w.writerow([e, "Unallocated", m, "Amount", f"{rng.randint(1000, 100000)}.00"])
    weights = [rng.random() for _ in prods]
    total = sum(weights)
    with open(out / "data" / "Weights.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Product", "Weight Measure", "value"])
        for p, x in zip(prods, weights):
            w.writerow([p, "Weight", f"{x / total:.6f}"])


def run(binary: Path, engine: Path, rebuild: bool, steps: list) -> list:
    import os
    import time
    env = {**os.environ, "NIISA_REBUILD": "1" if rebuild else "0"}
    t0 = time.perf_counter()
    proc = subprocess.Popen([str(binary), "serve", str(engine), "--memory-only"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, env=env)

    def call(i, tool, args):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    call(0, "describe_model", {})
    rows = [{"step": "load", "seconds": round(time.perf_counter() - t0, 3), "rss_mb": round(rss_mb(proc.pid))}]
    for i, (label, tool, args) in enumerate(steps, start=1):
        t = time.perf_counter()
        out = call(i, tool, args)
        result = out.get("result", {})
        ok = "error" not in out and not result.get("isError")
        rows.append({"step": label, "seconds": round(time.perf_counter() - t, 3), "rss_mb": round(rss_mb(proc.pid)), "ok": ok,
                     **({} if ok else {"error": (result.get("content", [{}])[0].get("text") or str(out.get("error")))[:300]})})
    proc.stdin.close()
    proc.wait(timeout=300)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--entities", type=int, default=50)
    ap.add_argument("--products", type=int, default=20000)
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--binary", type=Path, default=Path(__file__).resolve().parent.parent / "engine/target/release/niisa")
    a = ap.parse_args()
    model, engine = a.out / "model", a.out / "engine"
    make_model(model, a.entities, a.products, a.months)
    subprocess.run([str(a.binary), "compile", str(model), "--out", str(engine)], check=True, capture_output=True)
    top = {"Entity": "All Entities", "Product": "All Products", "Time": "Year"}
    steps = [
        ("read total", "read_cells", {"cube": "Sales", "cells": [{**top, "Account": a} for a in ("Amount", "Allocated", "Tax")]}),
        ("read grid", "read_slice", {"cube": "Sales", "rows": {"dimension": "Entity", "parent": "All Entities"},
                                     "columns": {"dimension": "Account", "leaves": True}, "filter": {"Product": "All Products", "Time": "Year"}}),
        ("create_sandbox", "create_sandbox", {}),
        ("write (moves an allocation)", "write_cells", {"sandbox": "sb1", "cube": "Sales", "cells": [
            {"cell": {"Entity": "E0", "Product": "Unallocated", "Time": "M01", "Account": "Amount"}, "value": "5000"}]}),
        ("save_rule tax (alloc kept)", "save_rule", {"sandbox": "sb1", "cube": "Sales", "rule": TAX2}),
        ("read total (sandbox)", "read_cells", {"cube": "Sales", "sandbox": "sb1", "cells": [{**top, "Account": "Tax"}]}),
        ("commit_sandbox", "commit_sandbox", {"sandbox": "sb1"}),
    ]
    results = {"inputs": a.entities * a.months + a.products, "rule_cells_expected": 2 * a.entities * a.months * (a.products + 1),
               "incremental": run(a.binary, engine, False, steps), "rebuild": run(a.binary, engine, True, steps)}
    info = subprocess.run([str(a.binary), "info", str(engine)], capture_output=True, text=True)
    if info.returncode == 0:
        report = json.loads(info.stdout)
        results["memory"] = [{k: c[k] for k in ("cube", "input_cells", "leaf_cells", "leaf_bytes", "view_cells", "view_bytes")} for c in report["memory"]]
        results["info_max_rss_mb"] = round(report["max_rss_mb"])
    (a.out / "results.json").write_text(json.dumps(results, indent=1))
    print(f"inputs {results['inputs']}, rule cells about {results['rule_cells_expected']}")
    for c in results.get("memory", []):
        print(f"  {c['cube']}: {c['input_cells']} inputs, {c['leaf_cells']} stored leaf cells ({c['leaf_bytes'] / 1e6:.0f} MB), "
              f"{c['view_cells']} view cells ({c['view_bytes'] / 1e6:.0f} MB)")
    print(f"{'step':30} {'incremental s':>14} {'rebuild s':>10} {'inc MB':>8} {'reb MB':>8}")
    for x, y in zip(results["incremental"], results["rebuild"]):
        flag = "" if x.get("ok", True) and y.get("ok", True) else "  ERROR " + (x.get("error") or y.get("error", ""))
        print(f"{x['step']:30} {x['seconds']:14.3f} {y['seconds']:10.3f} {x['rss_mb']:8} {y['rss_mb']:8}{flag}")


if __name__ == "__main__":
    sys.exit(main())
