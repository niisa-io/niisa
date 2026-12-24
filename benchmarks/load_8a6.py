# SPDX-License-Identifier: AGPL-3.0-only
"""load_data at scale (stage plan 8a.6): a durable Rust server loads CSV files of N rows into
an empty two-dimensional cube (Product x Month, one fixed(2) measure), then the same file again
(every cell unchanged), then with mode 'add'. Prints each call's server time and the commit log's
size, and a restart's time.

    .venv/bin/python benchmarks/load_8a6.py OUT_DIR [ROWS ...]     # default 100000 1000000

OUT_DIR gets the model, its engine directory and the files (about 40 bytes a row)."""

from __future__ import annotations

import json
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = ROOT / "engine" / "target" / "release" / "niisa"


def model(products: int) -> dict:
    return {"format": 1, "name": "LoadBench", "dimensions": [
        {"name": "Product", "hierarchies": {"Products": ["All Products"] + [f"  P{i:07d}" for i in range(products)]}},
        {"name": "Month", "hierarchies": {"Year": ["Year"] + [f"  M{m:02d}" for m in range(1, 13)]}}],
        "cubes": [{"name": "Sales", "dimensions": ["Product", "Month"], "default_type": "fixed(2)"}]}


def call(proc, i, tool, args):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
    proc.stdin.flush()
    start = time.time()
    r = json.loads(proc.stdout.readline())["result"]
    body = json.loads(r["content"][0]["text"])
    assert not r["isError"], body
    return body, time.time() - start


def main(out: Path, sizes: list) -> None:
    for rows in sizes:
        products = max(1, rows // 12)
        d = out / f"m{rows}"
        subprocess.run(["rm", "-rf", str(d)], check=True)
        (d / "import").mkdir(parents=True)
        (d / "model.json").write_text(json.dumps(model(products)))
        subprocess.run([str(BINARY), "compile", str(d), "--out", str(d / "engine")], check=True, capture_output=True)
        rng = random.Random(rows)
        with open(d / "import" / "sales.csv", "w") as f:
            f.write("Product,Month,value\n")
            for i in range(products * 12):
                f.write(f"P{i // 12:07d},M{i % 12 + 1:02d},{rng.randint(1, 10**7) / 100:.2f}\n")
        proc = subprocess.Popen([str(BINARY), "serve", str(d / "engine")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        for i, (label, args) in enumerate([("first load", {}), ("same file again", {}), ("mode add", {"mode": "add"}),
                                          ("dry run", {"dry_run": True})], start=1):
            body, secs = call(proc, i, "load_data", {"cube": "Sales", "file": "sales.csv", **args})
            log = (d / "engine" / "commits.log").stat().st_size / 1e6
            print(f"{rows:>9} rows  {label:<16} {secs:7.2f} s  cells_changed {body['cells_changed']:>9}  log {log:8.1f} MB", flush=True)
        proc.stdin.close()
        proc.wait()
        start = time.time()
        proc = subprocess.Popen([str(BINARY), "serve", str(d / "engine")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        call(proc, 1, "describe_model", {})
        print(f"{rows:>9} rows  restart          {time.time() - start:7.2f} s", flush=True)
        proc.stdin.close()
        proc.wait()


if __name__ == "__main__":
    main(Path(sys.argv[1]), [int(n) for n in sys.argv[2:]] or [100_000, 1_000_000])
