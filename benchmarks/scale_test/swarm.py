# SPDX-License-Identifier: AGPL-3.0-only
"""A swarm on the full-size scale test (roadmap, Performance item 6).

    NIISA_BIN=... python3 swarm.py RUN_DIR [--readers 10] [--writers 10] [--seconds 600] [--think 2] [--no-load]

RUN_DIR is a run built by build.py; its models are changed (writers commit), so run it after
check.py. The server serves RUN_DIR/models on a socket; every agent is its own `niisa connect`.

- Readers read the top OPEX total, five Budget leaves, or a channels x months grid.
- Writers each change one Budget leaf's Qty in a sandbox and commit it. Even-numbered writers write
  in FY27, where the OPEX rule allocates by Gross Sales share; odd ones in FY25, where it does not.
- One loader loads Forecast FY27 again with every value x 1.01, --load-at seconds in.

Agents pause --think seconds (0.5x to 1.5x, seeded) between calls, as models do. Prints a summary
and writes RUN_DIR/swarm.json: latency by role and call, reads waiting over 1 s, the load, memory.

--pace agent (roadmap Order item 0.4: the benchmark at an agent's pace): time runs in rounds of
--round-seconds. Every agent starts each round within its first 3 s, as a swarm's agents do when
a round opens, and thinks --think-range seconds (uniform, seeded) between calls, as a model's turn
takes. A reader makes three reads a round, a writer one sandbox write and its commit. Judge it by
the slowest 1% (p99), not the median.

--pace pilot: writers work as the real agents of the first trial did (Dec 2, 2026: four agents,
each planning a year's forecast). Each writer is one agent on one task at a time: it opens ONE
sandbox when a round opens, makes 50 to 80 calls in it --think-range seconds apart (default 4,9:
the pilot's agents made a call every 5 to 9 s), then commits, and starts its next task at the
next round. Its calls follow the pilot's mix: copy_slice 45%, read_slice 25%, write_cells 15%
(1 to 72 cells), the rest describe_model, read_cells and validate_sandbox. It plans the Forecast
version of FY27, its own customers, so copies and writes reach the OPEX allocation rule.
Readers work as in --pace agent.
"""
from __future__ import annotations

import argparse, csv, json, os, random, signal, subprocess, sys, threading, time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build import BIN  # noqa: E402

TOT = {"Customer": "Total Customers", "Product": "Total Products"}
M = "niisa-sales"


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * p))], 3) if xs else None


def stats(xs):
    return {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95), "p99": pct(xs, .99), "max": pct(xs, 1), "over_1s": sum(1 for x in xs if x > 1)}


class Client:
    def __init__(self, sock: Path):
        self.p = subprocess.Popen([BIN, "connect", str(sock), "--wait", "1200"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True)
        self.i = 0

    def call(self, tool, args):
        self.i += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError(f"connection closed during {tool}")
        answer = json.loads(line)
        if "error" in answer:
            raise RuntimeError(f"{tool}: {answer['error'].get('message', answer['error'])}")
        r = answer.get("result", {})
        text = "\n".join(c.get("text", "") for c in r.get("content", []))
        if r.get("isError"):
            raise RuntimeError(f"{tool}: {text[:300]}")
        return json.loads(text) if text else {}

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(30)
        except Exception:
            self.p.kill()


def sample_qty(path: Path, n: int, rng: random.Random, limit=400_000):
    rows = []
    with open(path) as f:
        for i, r in enumerate(csv.DictReader(f)):
            if i >= limit:
                break
            if r["Sales Measure"] == "Qty":
                rows.append(r)
    return rng.sample(rows, min(n, len(rows)))


def link_cubes(c, models: Path) -> dict:
    """Every link cube's cells, by model and cube, as sorted CSV lines (exported to a file in the
    model's import folder: a text answer holds at most 10,000 rows)."""
    out = {}
    for m in c.call("describe_model", {}).get("models", []):
        name = m["name"] if isinstance(m, dict) else m
        for i, cube in enumerate(c.call("describe_model", {"model": name}).get("cubes", [])):
            if cube.get("kind") == "link":
                file = f"link-cells-{os.getpid()}-{i}.csv"
                c.call("export", {"model": name, "what": "cube", "name": cube["name"], "file": file})
                path = next(models.glob(f"*/import/{file}"))
                out[f"{name}/{cube['name']}"] = sorted(path.read_text().splitlines()[1:])
                path.unlink()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("--readers", type=int, default=10)
    ap.add_argument("--writers", type=int, default=10)
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--think", type=float, default=2.0)
    ap.add_argument("--load-at", type=float, default=120)
    ap.add_argument("--no-load", action="store_true")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--pace", choices=["steady", "agent", "pilot"], default="steady",
                    help="agent: rounds that open in a burst, 5 to 30 s turns; pilot: one sandbox per task, as the trial's agents worked")
    ap.add_argument("--think-range", help="--pace agent or pilot: seconds between calls, low,high (default 5,30; pilot 4,9)")
    ap.add_argument("--round-seconds", type=float, default=120, help="--pace agent: a round's length")
    ap.add_argument("--links-out", type=Path, help="write every link cube's cells here at the end (compare with link_cubes.py)")
    a = ap.parse_args()
    rng = random.Random(a.seed)
    imp = a.run / "models" / M / "import"
    targets = {fy: sample_qty(imp / f"Budget_FY{fy}.csv", 2000, rng) for fy in (25, 27)}
    leaves = targets[27][:200]
    if not a.no_load:  # Forecast FY27 again, every value x 1.01
        t = time.time()
        with open(imp / "Forecast_FY27.csv") as src, open(imp / "swarm_forecast.csv", "w", newline="") as dst:
            rd, wr = csv.DictReader(src), None
            for r in rd:
                if wr is None:
                    wr = csv.DictWriter(dst, rd.fieldnames)
                    wr.writeheader()
                r["value"] = str((Decimal(r["value"]) * Decimal("1.01")).quantize(Decimal("0.01")))
                wr.writerow(r)
        print(f"# load file written in {time.time() - t:.0f}s", flush=True)

    sock = a.run / "swarm.sock"
    sock.unlink(missing_ok=True)
    t0 = time.time()
    server = subprocess.Popen([BIN, "serve", str(a.run / "models"), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=open(a.run / "server-swarm.err", "a"))
    first = Client(sock)
    first.call("describe_model", {"model": M})
    started = time.time() - t0
    print(f"# server ready in {started:.0f}s", flush=True)

    rec, lock, stop = [], threading.Lock(), threading.Event()
    rss = []
    T = time.time()

    def note(role, tool, t, ok=True, err=None):
        with lock:
            rec.append({"role": role, "tool": tool, "at": round(t - T, 2), "s": time.time() - t, "ok": ok, "err": err})

    def timed(c, role, label, args):
        """label: the tool, or the tool and a word naming which kind of call (\"read_cells top\")."""
        t = time.time()
        try:
            r = c.call(label.split()[0], args)
            note(role, label, t)
            return r
        except Exception as e:  # noqa: BLE001
            note(role, label, t, False, str(e)[:300])
            return None

    lo, hi = (float(x) for x in (a.think_range or ("4,9" if a.pace == "pilot" else "5,30")).split(","))
    agent_pace = a.pace in ("agent", "pilot")

    def pause(r):
        stop.wait(r.uniform(lo, hi) if agent_pace else a.think * r.uniform(0.5, 1.5))

    def next_round(r):
        """--pace agent: wait for the next round to open, then up to 3 s more (the burst)."""
        if agent_pace:
            now = time.time() - T
            k = int(now // a.round_seconds) + (1 if now % a.round_seconds > 3 else 0)
            stop.wait(max(0.0, k * a.round_seconds - now) + r.uniform(0, 3))

    def reader(i):
        r, c = random.Random(a.seed * 1000 + i), Client(sock)
        turn = 0
        while not stop.is_set():
            if agent_pace and turn % 3 == 0:
                next_round(r)
                if stop.is_set():
                    break
            turn += 1
            k = r.randrange(3)
            if k == 0:
                timed(c, "reader", "read_cells top", {"model": M, "cube": "Monthly Sales", "cells": [
                    {**TOT, "Version": "Budget", "Month": "FY27", "Currency": "AUD", "Sales Measure": "OPEX"}]})
            elif k == 1:
                timed(c, "reader", "read_cells leaves", {"model": M, "cube": "Monthly Sales", "cells": [
                    {"Version": "Budget", "Month": x["Month"], "Customer": x["Customer"], "Product": x["Product"], "Currency": x["Currency"],
                     "Sales Measure": "Gross Sales"} for x in r.sample(leaves, 5)]})
            else:
                timed(c, "reader", "read_slice", {"model": M, "cube": "Monthly Sales", "rows": {"dimension": "Customer", "parent": "Customers by Channel"},
                                                  "columns": {"dimension": "Month", "parent": "FY27", "leaves": True},
                                                  "filter": {"Version": "Budget", "Currency": "AUD", "Sales Measure": "Gross Sales", "Product": "Total Products"}})
            pause(r)
        c.close()

    def writer(i):
        r, c = random.Random(a.seed * 2000 + i), Client(sock)
        fy = 27 if i % 2 == 0 else 25
        role = f"writer FY{fy}" + (" (OPEX)" if fy == 27 else "")
        mine = targets[fy][i::a.writers]
        n = 0
        while not stop.is_set() and mine:
            next_round(r)
            if stop.is_set():
                break
            x = mine[n % len(mine)]
            n += 1
            sb = timed(c, role, "create_sandbox", {"model": M, "name": f"w{i}-{n}"})
            if sb:
                sb = sb["sandbox"]
                w = timed(c, role, "write_cells", {"model": M, "sandbox": sb, "cube": "Monthly Sales", "cells": [{"cell": {
                    "Version": "Budget", "Month": x["Month"], "Customer": x["Customer"], "Product": x["Product"], "Currency": x["Currency"],
                    "Sales Measure": "Qty"}, "value": str(Decimal(x["value"]) + n)}]})
                if w is not None:
                    if agent_pace:
                        pause(r)  # the agent looks at what it wrote before committing
                    timed(c, role, "commit_sandbox", {"model": M, "sandbox": sb})
                else:
                    timed(c, role, "discard_sandbox", {"model": M, "sandbox": sb})
            pause(r)
        c.close()

    def pilot_writer(i):
        """--pace pilot: one agent, one task (one sandbox) at a time, the trial's call mix."""
        r, c = random.Random(a.seed * 2000 + i), Client(sock)
        role = "agent"
        # Each agent has customers of its own (the pilot: one agent, one area), so commits do not conflict.
        custs = sorted({x["Customer"] for x in targets[27]})
        own = set(custs[i::a.writers])
        mine = [x for x in targets[27] if x["Customer"] in own]
        n = 0
        while not stop.is_set() and mine:
            next_round(r)
            if stop.is_set():
                break
            n += 1
            sb = timed(c, role, "create_sandbox", {"model": M, "name": f"a{i}-task{n}"})
            if not sb:
                pause(r)
                continue
            sb = sb["sandbox"]
            calls = r.randint(50, 80)
            for k in range(calls):
                if stop.is_set():
                    break
                pause(r)
                x = r.choice(mine)
                cust = x["Customer"]
                u = r.random()
                if k < 2 or u < 0.03:
                    timed(c, role, "describe_model", {"model": M})
                elif u < 0.48:
                    timed(c, role, "copy_slice", {"model": M, "sandbox": sb, "cube": "Monthly Sales",
                                                  "source": {"Version": "Budget", "Customer": cust}, "target": {"Version": "Forecast", "Customer": cust},
                                                  "filter": {"Month": "FY27", "Sales Measure": r.choice(["Qty", "ASP"])}, "factor": r.choice(["1", "1.02", "0.98"])})
                elif u < 0.73:
                    timed(c, role, "read_slice", {"model": M, "sandbox": sb, "cube": "Monthly Sales", "rows": {"dimension": "Product", "parent": "Total Products"},
                                                  "columns": {"dimension": "Month", "parent": "FY27", "leaves": True},
                                                  "filter": {"Version": "Forecast", "Currency": x["Currency"], "Sales Measure": "Gross Sales", "Customer": cust}})
                elif u < 0.88:
                    cells = [{"cell": {"Version": "Forecast", "Month": y["Month"], "Customer": y["Customer"], "Product": y["Product"], "Currency": y["Currency"],
                                       "Sales Measure": "Qty"}, "value": str(Decimal(y["value"]) + n)} for y in r.sample(mine, min(len(mine), r.randint(1, 72)))]
                    timed(c, role, "write_cells", {"model": M, "sandbox": sb, "cube": "Monthly Sales", "cells": cells})
                elif u < 0.97:
                    timed(c, role, "read_cells", {"model": M, "sandbox": sb, "cube": "Monthly Sales", "cells": [
                        {"Version": "Forecast", "Month": "FY27", "Customer": cust, "Product": "Total Products", "Currency": x["Currency"], "Sales Measure": m}
                        for m in ("Gross Sales", "OPEX")]})
                else:
                    timed(c, role, "validate_sandbox", {"model": M, "sandbox": sb})
            if stop.is_set():
                break  # the run ended mid-task: the sandbox stays open, as an agent cut off leaves it
            pause(r)
            timed(c, role, "commit_sandbox", {"model": M, "sandbox": sb})
        c.close()

    load = {}

    def loader():
        if stop.wait(a.load_at):
            return
        c = Client(sock)
        t = time.time()
        res = timed(c, "loader", "load_data", {"model": M, "cube": "Monthly Sales", "file": "swarm_forecast.csv", "round": True})
        load.update({"at": round(t - T, 1), "s": round(time.time() - t, 2), "cells_changed": (res or {}).get("cells_changed")})
        c.close()

    def sampler():
        while not stop.wait(1):
            try:
                rss.append(int(open(f"/proc/{server.pid}/status").read().split("VmRSS:")[1].split()[0]) // 1024)
            except Exception:
                pass

    ths = [threading.Thread(target=reader, args=(i,)) for i in range(a.readers)]
    ths += [threading.Thread(target=pilot_writer if a.pace == "pilot" else writer, args=(i,)) for i in range(a.writers)]
    if not a.no_load:
        ths.append(threading.Thread(target=loader))
    ths.append(threading.Thread(target=sampler))
    for th in ths:
        th.start()
    stop.wait(a.seconds)
    stop.set()
    for th in ths:
        th.join()
    links = link_cubes(first, a.run / "models") if a.links_out else None
    first.close()
    server.send_signal(signal.SIGTERM)
    server.wait(600)

    groups = {}
    for x in rec:
        if x["ok"]:
            groups.setdefault(f"{x['role']} | {x['tool']}", []).append(x["s"])
    reads = [x["s"] for x in rec if x["ok"] and x["role"] == "reader"]
    out = {"readers": a.readers, "writers": a.writers, "seconds": a.seconds, "think": a.think, "pace": a.pace,
           **({"think_range": [lo, hi], "round_seconds": a.round_seconds} if agent_pace else {}), "server_start_s": round(started, 1),
           "load": load or None, "rss_mb": {"max": max(rss) if rss else None, "end": rss[-1] if rss else None},
           "reads": stats(reads), "calls": {k: stats(v) for k, v in sorted(groups.items())},
           "errors": [x for x in rec if not x["ok"]][:20], "n_errors": sum(1 for x in rec if not x["ok"]),
           "commits": sum(1 for x in rec if x["ok"] and x["tool"] == "commit_sandbox")}
    (a.run / "swarm.json").write_text(json.dumps({**out, "calls_raw": rec}, indent=1))
    if links is not None:
        a.links_out.write_text(json.dumps(links, indent=0))
    print(json.dumps({k: v for k, v in out.items() if k != "errors"}, indent=1))
    for e in out["errors"][:5]:
        print("ERROR", e["role"], e["tool"], e["err"])


if __name__ == "__main__":
    main()
