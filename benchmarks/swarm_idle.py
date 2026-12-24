# SPDX-License-Identifier: AGPL-3.0-only
"""What open sandboxes cost a commit (stage plan, S1): direct 20-cell commits by one client while N
sandboxes nobody uses are open.  python benchmarks/swarm_idle.py MODEL_DIR --binary niisa [--open 0,25,50,100,200,400]"""

import argparse
import asyncio
import json
import random
import shutil
import tempfile
from pathlib import Path

import pyarrow.parquet as pq

import swarm_s1 as s1


async def one(a, n, cells, tmp):
    engine = tmp / "engine"
    shutil.rmtree(engine, ignore_errors=True)
    shutil.copytree(Path(a.model) / "engine", engine, ignore=shutil.ignore_patterns("logs", "lock*"))
    sock = str(tmp / "s.sock")
    proc = s1.serve(a.binary, engine, sock, tmp / "calls.jsonl")
    try:
        rec = {"lat": {}}
        c = s1.Client(rec)
        await c.open(sock)
        for _ in range(n):
            await c.call("create_sandbox")
        opened = s1.footprint(proc.pid)
        rng, lat, stopped = random.Random(1), [], None
        for k in range(a.commits):
            rec["lat"].clear()
            await c.call("write_cells", cube="Finance", cells=[{"cell": x, "value": f"{rng.randrange(1, 10**6)}.00"} for x in cells[k * 20:k * 20 + 20]])
            lat += rec["lat"]["write_cells"]
            if (s1.footprint(proc.pid) or 0) > a.max_mb or (s1.free_percent() or 100) < a.min_free:
                stopped = "memory limit"
                break
        return {"open_sandboxes": n, "commits": len(lat), "stopped": stopped, "commit_ms": s1.stats(lat), "mb_opened": opened, "mb_after": s1.footprint(proc.pid)}
    finally:
        if proc.poll() is None:
            s1.stop(proc)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("model")
    p.add_argument("--binary", required=True)
    p.add_argument("--open", default="0,25,50,100,200,400")
    p.add_argument("--commits", type=int, default=40)
    p.add_argument("--max-mb", type=float, default=700)
    p.add_argument("--min-free", type=int, default=12)
    a = p.parse_args()
    cells = [{k: v for k, v in r.items() if k != "value"} for r in pq.read_table(Path(a.model) / "data/Finance.parquet").to_pylist()
             if r["Measure"] == "Local Amt" and r["Account"] != "Headcount"]
    random.Random(1).shuffle(cells)
    tmp = Path(tempfile.mkdtemp(prefix="nswarm", dir="/tmp"))
    try:
        for n in map(int, a.open.split(",")):
            r = asyncio.run(one(a, n, cells, tmp))
            print(json.dumps(r), flush=True)
            if r["stopped"]:
                break
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
