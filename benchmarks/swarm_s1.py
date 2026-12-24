# SPDX-License-Identifier: AGPL-3.0-only
"""Swarm benchmark (stage plan, S1): N scripted agents on one server, over its Unix socket.

    python benchmarks/swarm_s1.py MODEL_DIR --binary niisa [--agents 10,100] [--workloads reads,mixed,conflict,hot,slow] [--out results.json]

MODEL_DIR is a generated standard model (data/Finance.parquet and engine/). Its engine directory is
copied for every run, so it is never changed. No model calls are made.

Workloads, each agent doing --rounds rounds with a seeded think time between calls:
  reads     read_slice and read_cells on the base
  mixed     create_sandbox, read, write, read back, diff, commit, on the agent's own cells
  merge     the planned swarm (docs/swarm-design.md): workers only read and submit; a manager for every
            --team workers writes its team's cells in one sandbox, checks them and commits. Submitting
            is a queue in this client: proposals, fixed-version reads and leases do not exist yet.
  conflict  mixed, with every agent writing the same cells
  hot       mixed, while one more client commits an FX rate that every reporting amount reads
  slow      mixed, while one more client makes structure changes in sandboxes it discards

Client latency includes waiting for the server's lock; the call log gives the server's own time."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pyarrow.parquet as pq

TOP = {"Entity": "Group", "Account": "EBITDA", "Department": "All Departments", "Time": "All Years", "Scenario": "Actual",
       "Currency": "All Currencies", "Measure": "Reporting Amt", "Product": "All Products"}
RULE = "rule swarm_{n} at leaf_only: [Reporting Amt, Account:Headcount] = [Local Amt] * 2"


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * p))], 2) if xs else None


def stats(xs):
    return {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95), "p99": pct(xs, .99), "max": pct(xs, 1)}


class Refused(Exception):
    pass


class Client:
    def __init__(self, rec):
        self.i, self.rec = 0, rec

    async def open(self, sock):
        for attempt in range(200):  # the listener's backlog is short: 1,000 clients must queue to connect
            try:
                self.r, self.w = await asyncio.open_unix_connection(sock, limit=64 << 20)
                return await self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "swarm", "version": "1"}})
            except (ConnectionRefusedError, FileNotFoundError, BlockingIOError):
                await asyncio.sleep(0.05)
        raise RuntimeError("could not connect")

    async def rpc(self, method, params):
        self.i += 1
        self.w.write((json.dumps({"jsonrpc": "2.0", "id": self.i, "method": method, "params": params}) + "\n").encode())
        await self.w.drain()
        line = await self.r.readline()
        if not line:
            raise RuntimeError("server closed the connection")
        return json.loads(line)

    async def call(self, tool, **args):
        t = time.perf_counter()
        m = await self.rpc("tools/call", {"name": tool, "arguments": args})
        ms = (time.perf_counter() - t) * 1000
        self.rec["lat"].setdefault(tool, []).append(ms)
        if "error" in m:
            raise RuntimeError(m["error"])
        body = json.loads(m["result"]["content"][0]["text"])
        if m["result"].get("isError"):
            raise Refused(body)
        return body

    def close(self):
        self.w.close()


async def agent(n, sock, work, cells, a, rec, start):
    rng = random.Random(a.seed * 100003 + n)
    c = Client(rec)
    await c.open(sock)
    rec["up"] += 1
    await start.wait()

    async def think():
        await asyncio.sleep(rng.expovariate(1 / a.think) if a.think else 0)

    entity = cells[0]["Entity"]
    grid = {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"},
            "filter": {**{k: v for k, v in TOP.items() if k != "Account"}, "Entity": entity}}
    for k in range(a.rounds):
        await think()
        sb = None
        try:
            if work == "reads":
                await c.call("read_slice", **grid)
                await think()
                await c.call("read_cells", cube="Finance", cells=[TOP, {**TOP, "Entity": entity}])
                continue
            sb = (await c.call("create_sandbox"))["context"]["state"].replace("sandbox ", "")
            await think()
            await c.call("read_slice", sandbox=sb, **grid)
            await think()
            value = f"{rng.randrange(1, 10**6)}.{n % 100:02d}"
            await c.call("write_cells", sandbox=sb, cube="Finance", cells=[{"cell": x, "value": value} for x in cells])
            await c.call("read_cells", sandbox=sb, cube="Finance", cells=[TOP])
            await think()
            await c.call("diff_sandbox", sandbox=sb)
            await c.call("commit_sandbox", sandbox=sb)
            sb = None
            rec["commits"] += 1
            if work != "conflict":
                for x in cells:
                    rec["expect"][json.dumps(x, sort_keys=True)] = value
        except Refused as e:
            rec["refused"] += 1
            why = re.sub(r"\d+", "N", e.args[0].get("problem", str(e))[:75])
            rec["refusals"][why] = rec["refusals"].get(why, 0) + 1
        if sb:
            try:
                await c.call("discard_sandbox", sandbox=sb)
            except Refused:
                pass
    c.close()


async def worker(n, sock, cells, a, rec, start, desk):
    """Reads, thinks and submits its cells to its manager, then waits for them to be merged."""
    rng = random.Random(a.seed * 100003 + n)
    c = Client(rec)
    await c.open(sock)
    rec["up"] += 1
    await start.wait()

    async def think():
        await asyncio.sleep(rng.expovariate(1 / a.think) if a.think else 0)

    entity = cells[0]["Entity"]
    grid = {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"},
            "filter": {**{k: v for k, v in TOP.items() if k != "Account"}, "Entity": entity}}
    for _ in range(a.rounds):
        await think()
        await c.call("read_slice", **grid)
        await think()
        await c.call("read_cells", cube="Finance", cells=[TOP, {**TOP, "Entity": entity}])
        await think()
        t, merged = time.perf_counter(), asyncio.get_running_loop().create_future()
        await desk.put((cells, f"{rng.randrange(1, 10**6)}.{n % 100:02d}", merged))
        await merged
        rec["lat"].setdefault("submit_to_merged", []).append((time.perf_counter() - t) * 1000)
    c.close()


async def manager(sock, size, a, rec, start, desk):
    """Merges its team's submissions of a round as one commit."""
    c = Client(rec)
    await c.open(sock)
    rec["up"] += 1
    await start.wait()
    for _ in range(a.rounds):
        got = [await desk.get() for _ in range(size)]
        sb = (await c.call("create_sandbox"))["context"]["state"].replace("sandbox ", "")
        await c.call("write_cells", sandbox=sb, cube="Finance", cells=[{"cell": x, "value": v} for cells, v, _ in got for x in cells])
        await c.call("read_cells", sandbox=sb, cube="Finance", cells=[TOP])
        await c.call("diff_sandbox", sandbox=sb)
        try:
            await c.call("commit_sandbox", sandbox=sb)
            rec["commits"] += 1
            for cells, v, _ in got:
                for x in cells:
                    rec["expect"][json.dumps(x, sort_keys=True)] = v
        except Refused as e:
            rec["refused"] += 1
            why = re.sub(r"\d+", "N", e.args[0].get("problem", str(e))[:75])
            rec["refusals"][why] = rec["refusals"].get(why, 0) + 1
            await c.call("discard_sandbox", sandbox=sb)
        for *_, merged in got:
            merged.set_result(None)
    c.close()


async def disturber(work, sock, rec, start, stop):
    c = Client(rec["side"])
    await c.open(sock)
    await start.wait()
    n = 0
    while not stop.is_set():
        n, sb = n + 1, None
        try:
            if work == "hot":
                await c.call("write_cells", cube="FX", cells=[{"cell": {"Currency": "USD", "Time": "FY2025 M01", "FX Measure": "Rate"}, "value": f"1.{n:06d}"}])
            else:
                sb = (await c.call("create_sandbox"))["context"]["state"].replace("sandbox ", "")
                await c.call("save_rule", sandbox=sb, cube="Finance", rule=RULE.format(n=n))
                await c.call("discard_sandbox", sandbox=sb)
        except Refused as e:
            rec["side"]["refused"].append(str(e)[:200])
            if sb:
                await c.call("discard_sandbox", sandbox=sb)
        try:
            await asyncio.wait_for(stop.wait(), 1.0)
        except asyncio.TimeoutError:
            pass
    c.close()


def footprint(pid):
    if sys.platform.startswith("linux"):  # memory of its own, swapped too: close to macOS's footprint
        try:
            with open(f"/proc/{pid}/smaps_rollup") as f:
                m = {x.split(":")[0]: int(x.split()[1]) for x in f if x.startswith(("Private_", "Swap:"))}
        except OSError:
            return None
        return round(sum(m.values()) / 1024, 1)
    out = subprocess.run(["footprint", "-p", str(pid)], capture_output=True, text=True).stdout
    m = re.search(r"phys_footprint:\s*([\d.]+)\s*(KB|MB|GB)", out)
    return round(float(m[1]) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[m[2]], 1) if m else None


def free_percent():
    if sys.platform.startswith("linux"):
        with open("/proc/meminfo") as f:
            m = {k: int(v.split()[0]) for k, v in (x.split(":") for x in f)}
        return 100 * m["MemAvailable"] // m["MemTotal"]
    m = re.search(r"free percentage: (\d+)%", subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True).stdout)
    return int(m[1]) if m else None


def serve(binary, engine, sock, log, ui=None):
    env = {**os.environ, "NIISA_CALL_LOG": str(log)}
    p = subprocess.Popen([binary, "serve", str(engine), "--socket", sock, *(["--ui", str(ui), "--name", "Swarm benchmark"] if ui else [])], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    return p


def stop(p):
    p.send_signal(signal.SIGTERM)
    p.wait(60)


async def check(sock, expect):
    """The last committed value of every cell, and the top total, as a fresh client reads them."""
    c = Client({"lat": {}})
    await c.open(sock)
    keys = list(expect)
    wrong = 0
    for i in range(0, len(keys), 500):
        got = await c.call("read_cells", cube="Finance", cells=[json.loads(k) for k in keys[i:i + 500]])
        for k, g in zip(keys[i:i + 500], got["cells"]):
            wrong += float(g["value"] or "nan") != float(expect[k])
    top = (await c.call("read_cells", cube="Finance", cells=[TOP]))["cells"][0]["value"]
    c.close()
    return wrong, top


async def one(work, agents, cells, a, tmp):
    engine = tmp / "engine"
    shutil.rmtree(engine, ignore_errors=True)
    shutil.copytree(Path(a.model) / "engine", engine, ignore=shutil.ignore_patterns("logs", "lock*"))
    sock, log = str(tmp / "s.sock"), tmp / "calls.jsonl"
    log.unlink(missing_ok=True)
    proc = serve(a.binary, engine, sock, log, a.ui)
    rec = {"lat": {}, "up": 0, "commits": 0, "refused": 0, "refusals": {}, "expect": {}, "side": {"lat": {}, "refused": []}}
    start, done = asyncio.Event(), asyncio.Event()
    try:
        share = [cells[:a.cells]] * agents if work == "conflict" else [cells[i * a.cells:(i + 1) * a.cells] for i in range(agents)]
        if work == "merge":
            teams = [list(range(i, min(i + a.team, agents))) for i in range(0, agents, a.team)]
            desks = [asyncio.Queue() for _ in teams]
            tasks = [asyncio.create_task(worker(i, sock, share[i], a, rec, start, desks[i // a.team])) for i in range(agents)]
            tasks += [asyncio.create_task(manager(sock, len(team), a, rec, start, desk)) for team, desk in zip(teams, desks)]
        else:
            tasks = [asyncio.create_task(agent(i, sock, work, share[i], a, rec, start)) for i in range(agents)]
        side = asyncio.create_task(disturber(work, sock, rec, start, done)) if work in ("hot", "slow") else None
        while rec["up"] < len(tasks):
            await asyncio.sleep(0.05)
            for t in tasks:
                if t.done():
                    t.result()
        before = peak = footprint(proc.pid) or 0
        t0 = time.perf_counter()
        start.set()
        # The client's own lag: if this grows, the clients, not the server, are the bottleneck.
        lag, seen, low = 0.0, 0.0, 100
        while not all(t.done() for t in tasks):
            for x in tasks:
                if x.done():
                    x.result()  # one that failed would leave the others waiting
            t = time.perf_counter()
            await asyncio.sleep(0.1)
            lag = max(lag, time.perf_counter() - t - 0.1)
            if t - seen >= 2:
                seen = t
                now = await asyncio.get_event_loop().run_in_executor(None, footprint, proc.pid)
                peak = max(peak, now or 0)
                why = f"server over {a.max_mb} MB" if (now or 0) > a.max_mb else f"over {a.max_s} s" if t - t0 > a.max_s else None
                free = await asyncio.get_event_loop().run_in_executor(None, free_percent)
                if free is not None:
                    low = min(low, free)
                    why = why or (f"system memory {free}% free" if free < a.min_free else None)
                if why:
                    for x in tasks:
                        x.cancel()
                    proc.kill()
                    proc.wait()
                    return {"workload": work, "agents": agents, "stopped": why, "wall_s": round(t - t0, 1), "commits": rec["commits"], "footprint_mb": [before, peak],
                            "min_free_percent": low, "latency_ms_until_stopped": {k: stats(v) for k, v in sorted(rec["lat"].items())}}
        for t in tasks:
            t.result()
        wall = time.perf_counter() - t0
        done.set()
        if side:
            await side
        peak = max(peak, footprint(proc.pid) or 0)
        calls = sum(map(len, rec["lat"].values())) + sum(map(len, rec["side"]["lat"].values()))
        busy = 0.0
        for line in log.read_text().splitlines():
            e = json.loads(line)
            busy += e.get("ms", e.get("server_ms", 0)) or 0
        wrong, top = await check(sock, rec["expect"])
        stop(proc)
        proc = serve(a.binary, engine, sock, log, a.ui)
        wrong2, top2 = await check(sock, rec["expect"])
        return {"workload": work, "agents": agents, **({"managers": len(teams)} if work == "merge" else {}), "wall_s": round(wall, 2), "calls": calls, "calls_per_s": round(calls / wall, 1),
                "commits": rec["commits"], "commits_per_s": round(rec["commits"] / wall, 1), "refused": rec["refused"], "refusals": rec["refusals"],
                "server_busy": round(busy / 1000 / wall, 3), "client_lag_ms": round(lag * 1000, 1),
                "footprint_mb": [before, peak], "min_free_percent": low, "latency_ms": {k: stats(v) for k, v in sorted(rec["lat"].items())},
                "side_latency_ms": {k: stats(v) for k, v in rec["side"]["lat"].items()}, "side_refused": rec["side"]["refused"][:2],
                "checks": {"cells": len(rec["expect"]), "wrong_live": wrong, "wrong_after_restart": wrong2, "top_live": top, "top_after_restart": top2, "ok": not wrong and not wrong2 and top == top2}}
    finally:
        if proc.poll() is None:
            stop(proc)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("model")
    p.add_argument("--binary", required=True)
    p.add_argument("--agents", default="10,100")
    p.add_argument("--workloads", default="reads,mixed,conflict,hot,slow")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--cells", type=int, default=20, help="cells each agent writes per round")
    p.add_argument("--team", type=int, default=25, help="workers to a manager (merge)")
    p.add_argument("--think", type=float, default=1.0, help="mean seconds between calls")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out")
    p.add_argument("--ui", type=int, help="also serve the Explorer on this port, to watch a run (NIISA_UI_TOKEN fixes its link); not for timings")
    p.add_argument("--max-mb", type=float, default=700, help="stop a run whose server holds more")
    p.add_argument("--max-s", type=float, default=240, help="stop a run that takes longer")
    p.add_argument("--min-free", type=int, default=12, help="stop a run when the system has less memory free, percent")
    a = p.parse_args()
    sizes = [int(x) for x in a.agents.split(",")]
    rows = pq.read_table(Path(a.model) / "data/Finance.parquet").to_pylist()
    cells = [{k: v for k, v in r.items() if k != "value"} for r in rows if r["Measure"] == "Local Amt" and r["Account"] != "Headcount"]
    random.Random(a.seed).shuffle(cells)
    if len(cells) < max(sizes) * a.cells:
        p.error(f"the model has {len(cells)} usable cells; {max(sizes)} agents x {a.cells} need more")
    tmp = Path(tempfile.mkdtemp(prefix="nswarm", dir="/tmp"))
    out = []
    try:
        for work in a.workloads.split(","):
            for n in sizes:
                r = asyncio.run(one(work, n, cells, a, tmp))
                out.append(r)
                stopped = "stopped" in r
                print(json.dumps(r), flush=True)
                if a.out:
                    Path(a.out).write_text(json.dumps({"args": vars(a), "runs": out}, indent=1))
                if stopped:
                    break  # more agents would do worse
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
