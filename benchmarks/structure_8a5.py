# SPDX-License-Identifier: AGPL-3.0-only
"""Structure changes on a large model (stage plan 8a.5): each change's wall time and the
server's memory, on the incremental path and on the rebuild path (NIISA_REBUILD=1).

    .venv/bin/python benchmarks/structure_8a5.py ENGINE_DIR [--binary engine/target/release/niisa] [--out results.json]

ENGINE_DIR is a compiled engine directory of the standard preset (niisa compile, after niisa
upgrade for a format 0 model). The server runs --memory-only, so the directory is not changed."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

NEW_RULE = "rule hc_double for leaves: [Reporting Amt, Account:Headcount] = [Local Amt] * 2"
FX_RULE = "rule fx_reporting for leaves: [Reporting Amt, Account:FX Translated] = [Local Amt] * FX![Rate] * 1"

TOP = {"Entity": "Group", "Account": "EBITDA", "Department": "All Departments", "Time": "All Years", "Scenario": "Actual",
       "Currency": "All Currencies", "Measure": "Reporting Amt", "Product": "All Products"}
GRID = {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"}, "columns": {"dimension": "Entity", "parent": "Group"},
        "filter": {k: v for k, v in TOP.items() if k not in ("Account", "Entity")}}
READS = [
    ("read_slice", GRID),  # first read: totals from the leaf store or a stored view
    ("read_slice", GRID),  # the same again
    ("read_cells", {"cube": "Finance", "cells": [TOP]}),
    ("explain_cell", {"cube": "Finance", "cell": TOP}),
]

STEPS = READS + [
    ("create_sandbox", {}),
    ("set_metadata", {"sandbox": "sb1", "description": "Benchmark run"}),
    ("save_rule", {"sandbox": "sb1", "cube": "Finance", "rule": NEW_RULE}),
    ("read_slice", {**GRID, "sandbox": "sb1"}),
    ("add_elements", {"sandbox": "sb1", "dimension": "Account", "elements": ["Bench New"], "under": "Revenue 1.1.1.1"}),
    ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": {
        "Entity": "Entity 1.1.1.1.1.1.1", "Account": "Bench New", "Department": "Dept 1.1.1.1.1.1.1", "Time": "FY2025 M01",
        "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt", "Product": "Product 1.1.1.1.1.1.1"}, "value": "100"}]}),
    ("add_elements", {"sandbox": "sb1", "dimension": "Account", "elements": ["Bench New"], "under": "FX Translated"}),
    ("save_rule", {"sandbox": "sb1", "cube": "Finance", "rule": FX_RULE}),
    ("undo_structure", {"sandbox": "sb1", "steps": 1}),
    ("commit_sandbox", {"sandbox": "sb1"}),
]


def rss_mb(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return int(out) / 1024 if out else 0.0


def run(binary: Path, engine: Path, rebuild: bool) -> list:
    env = {**os.environ, "NIISA_REBUILD": "1" if rebuild else "0"}
    t0 = time.perf_counter()
    log = open(os.environ["NIISA_BENCH_STDERR"] + ("-rebuild" if rebuild else "-incremental"), "w") if os.environ.get("NIISA_BENCH_STDERR") else subprocess.DEVNULL
    proc = subprocess.Popen([str(binary), "serve", str(engine), "--memory-only"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=log, text=True, env=env)

    def call(i, tool, args):
        msg = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    call(0, "describe_model", {})
    rows = [{"step": "load", "seconds": round(time.perf_counter() - t0, 3), "rss_mb": round(rss_mb(proc.pid))}]
    for i, (tool, args) in enumerate(STEPS, start=1):
        t = time.perf_counter()
        out = call(i, tool, args)
        secs = time.perf_counter() - t
        result = out.get("result", {})
        text = result.get("content", [{}])[0].get("text", "")
        ok = "error" not in out and not result.get("isError")
        label = tool + (" (sandbox)" if args.get("sandbox") and tool == "read_slice" else "")
        rows.append({"step": label, "seconds": round(secs, 3), "rss_mb": round(rss_mb(proc.pid)), "ok": ok,
                     **({} if ok else {"error": text[:300] or str(out.get("error"))[:300]})})
    proc.stdin.close()
    proc.wait(timeout=120)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("engine", type=Path)
    ap.add_argument("--binary", type=Path, default=Path(__file__).resolve().parent.parent / "engine/target/release/niisa")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    results = {"incremental": run(a.binary, a.engine, False), "rebuild": run(a.binary, a.engine, True)}
    print(f"{'step':22} {'incremental s':>14} {'rebuild s':>10} {'inc MB':>8} {'reb MB':>8}")
    for x, y in zip(results["incremental"], results["rebuild"]):
        flag = "" if x.get("ok", True) and y.get("ok", True) else "  ERROR " + (x.get("error") or y.get("error", ""))
        print(f"{x['step']:22} {x['seconds']:14.3f} {y['seconds']:10.3f} {x['rss_mb']:8} {y['rss_mb']:8}{flag}")
    if a.out:
        a.out.write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    sys.exit(main())
