# SPDX-License-Identifier: AGPL-3.0-only
"""What a commit costs, one cause at a time (stage plan, S1; before S3 is designed).

    python benchmarks/swarm_commit.py MODEL_DIR --binary niisa [--cases idle,holding,behind,both,reads]

One client, so nothing waits for a lock: each figure is the server's own work (plus the socket).
  idle     direct 20-cell commits with N sandboxes open that hold nothing
  holding  the same, each sandbox holding 20 writes of its own
  behind   commit_sandbox of a sandbox K commits behind the base (it refreshes first), few others open
  both     commit_sandbox of a sandbox 20 behind, with N others open holding 20 writes each
  reads    as holding, with totals read between commits, which makes the engine keep new views
--sample SECONDS also writes the server's busiest stacks (macOS sample) for the largest N."""

import argparse
import asyncio
import json
import random
import shutil
import subprocess
import tempfile
from pathlib import Path

import pyarrow.parquet as pq

import swarm_s1 as s1

PARENTS = ["Group", "Entity 1", "Entity 2", "Entity 1.1", "Entity 1.2", "Entity 2.1", "Entity 2.2", "Entity 1.1.1", "Entity 1.1.2"]


async def case(a, name, n, cells, tmp):
    engine = tmp / "engine"
    shutil.rmtree(engine, ignore_errors=True)
    shutil.copytree(Path(a.model) / "engine", engine, ignore=shutil.ignore_patterns("logs", "lock*"))
    sock = str(tmp / "s.sock")
    proc = s1.serve(a.binary, engine, sock, tmp / "calls.jsonl")
    rng, at, rec = random.Random(1), [0], {"lat": {}}
    sampler = None

    def some(k):
        at[0] += k
        return [{"cell": x, "value": f"{rng.randrange(1, 10**6)}.00"} for x in cells[at[0] - k:at[0]]]
    try:
        c = s1.Client(rec)
        await c.open(sock)

        async def box(k):
            sb = (await c.call("create_sandbox"))["context"]["state"].replace("sandbox ", "")
            if k:
                await c.call("write_cells", sandbox=sb, cube="Finance", cells=some(k))
            return sb

        async def direct():
            await c.call("write_cells", cube="Finance", cells=some(20))
        lat, others = [], n if name in ("idle", "holding", "both", "reads") else 5
        for _ in range(others):
            await box(0 if name == "idle" else 20)
        opened, stopped = s1.footprint(proc.pid), None
        if a.sample and n == a.largest:
            sampler = subprocess.Popen(["sample", str(proc.pid), str(a.sample), "-file", f"{a.sample_file}.{name}.txt"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            await asyncio.sleep(0.5)
        for k in range(a.commits):
            if name in ("behind", "both"):
                sb = await box(20)
                for _ in range(n if name == "behind" else 20):
                    await direct()
                rec["lat"].clear()
                await c.call("commit_sandbox", sandbox=sb)
                lat += rec["lat"]["commit_sandbox"]
            else:
                rec["lat"].clear()
                await direct()
                lat += rec["lat"]["write_cells"]
                if name == "reads":
                    await c.call("read_slice", cube="Finance", rows={"dimension": "Account", "parent": "EBITDA"}, columns={"dimension": "Product", "parent": "All Products"},
                                 filter={**{x: v for x, v in s1.TOP.items() if x not in ("Account", "Product")}, "Entity": PARENTS[k % len(PARENTS)]})
            if (s1.footprint(proc.pid) or 0) > a.max_mb or (s1.free_percent() or 100) < a.min_free:
                stopped = "memory limit"
                break
        if sampler:
            sampler.wait(60)
        return {"case": name, "n": n, "stopped": stopped, "commit_ms": s1.stats(lat), "first5_ms": s1.pct(lat[:5], .5), "last5_ms": s1.pct(lat[-5:], .5),
                "mb_opened": opened, "mb_after": s1.footprint(proc.pid)}
    finally:
        if proc.poll() is None:
            s1.stop(proc)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("model")
    p.add_argument("--binary", required=True)
    p.add_argument("--cases", default="idle,holding,behind,both,reads")
    p.add_argument("--n", default="1,50,100,200")
    p.add_argument("--commits", type=int, default=20)
    p.add_argument("--sample", type=int, default=0)
    p.add_argument("--sample-file", default="commit-sample")
    p.add_argument("--max-mb", type=float, default=700)
    p.add_argument("--min-free", type=int, default=12)
    p.add_argument("--out")
    a = p.parse_args()
    ns = [int(x) for x in a.n.split(",")]
    a.largest = max(ns)
    base = [{k: v for k, v in r.items() if k != "value"} for r in pq.read_table(Path(a.model) / "data/Finance.parquet").to_pylist()
            if r["Measure"] == "Local Amt" and r["Account"] != "Headcount"]
    random.Random(1).shuffle(base)
    cells = base * 8  # the larger cases go round again
    tmp, out = Path(tempfile.mkdtemp(prefix="nswarm", dir="/tmp")), []
    try:
        for name in a.cases.split(","):
            for n in ns:
                try:
                    out.append(asyncio.run(case(a, name, n, cells, tmp)))
                except s1.Refused as e:  # such as a conflict once the cells go round
                    out.append({"case": name, "n": n, "refused": str(e)[:200]})
                print(json.dumps(out[-1]), flush=True)
                if out[-1].get("stopped"):
                    break
        if a.out:
            Path(a.out).write_text(json.dumps(out, indent=1))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
