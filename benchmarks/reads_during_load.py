# SPDX-License-Identifier: AGPL-3.0-only
"""Reads while a load runs (docs/concurrency.md, step B): one client loads a large file into a
model served on a socket while another reads one cell over and over. Before step B every read
waits for the whole load; with it, reads wait only while the load commits.

    python benchmarks/reads_during_load.py ../niisa-generated/standard30k --binary B --rows 2000000

Prints one JSON line: the load's seconds, and the reads' count and latency while it ran (ms).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path


def leaves(dim: dict) -> list[str]:
    hs = dim.get("hierarchies") or {}
    if hs:
        lines = next(iter(hs.values()))
        out = []
        for i, line in enumerate(lines):
            depth = len(line) - len(line.lstrip(" "))
            nxt = lines[i + 1] if i + 1 < len(lines) else None
            if nxt is None or len(nxt) - len(nxt.lstrip(" ")) <= depth:
                name = line.strip().lstrip("-~")
                if name.startswith("*"):  # a weight: "*1/3 Name"
                    name = name.split(" ", 1)[1]
                out.append(name)
        return out
    els = dim.get("elements") or []
    return list(els) if isinstance(els, (list, dict)) else []


class Client:
    def __init__(self, binary: str, sock: Path):
        self.p = subprocess.Popen([binary, "connect", str(sock), "--wait", "60"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.i = 0

    def call(self, tool: str, args: dict) -> dict:
        self.i += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.p.stdin.flush()
        r = json.loads(self.p.stdout.readline())["result"]
        body = json.loads(r["content"][0]["text"])
        if r["isError"]:
            raise RuntimeError(body)
        return body

    def close(self) -> None:
        self.p.stdin.close()
        self.p.wait(30)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("model")
    ap.add_argument("--binary", required=True)
    ap.add_argument("--rows", type=int, default=2_000_000)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    src = Path(a.model)
    doc = json.loads((src / "model.json").read_text())
    cube = doc["cubes"][0]
    dims = {d["name"]: d for d in doc["dimensions"]}
    names = [leaves(dims[n]) for n in cube["dimensions"]]
    work = Path(tempfile.mkdtemp(prefix="niisa-rdl"))
    try:
        shutil.copytree(src / "engine", work / "engine")
        imp = work / "import"
        imp.mkdir()
        rnd = random.Random(a.seed)
        with open(imp / "rows.csv", "w") as f:
            f.write(",".join(cube["dimensions"]) + ",value\n")
            for _ in range(a.rows):
                f.write(",".join(rnd.choice(n) for n in names) + f",{rnd.randint(1, 99999)}\n")
        sock = work / "s.sock"
        server = subprocess.Popen([a.binary, "serve", str(work / "engine"), "--socket", str(sock)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "NIISA_IMPORT_DIR": str(imp)})
        try:
            loader, reader = Client(a.binary, sock), Client(a.binary, sock)
            cell = {d: n[0] for d, n in zip(cube["dimensions"], names)}
            reader.call("read_cells", {"cube": cube["name"], "cells": [cell]})
            out: dict = {}

            def load() -> None:
                t = time.monotonic()
                r = loader.call("load_data", {"cube": cube["name"], "file": "rows.csv", "skip_refused": True})
                out["load_s"] = round(time.monotonic() - t, 2)
                out["cells_changed"] = r.get("cells_changed")

            th = threading.Thread(target=load)
            th.start()
            lat = []
            while th.is_alive():
                t = time.monotonic()
                reader.call("read_cells", {"cube": cube["name"], "cells": [cell]})
                lat.append((time.monotonic() - t) * 1000)
                time.sleep(0.02)
            th.join()
            lat.sort()
            q = lambda p: round(lat[min(len(lat) - 1, int(p * len(lat)))], 1) if lat else None  # noqa: E731
            out.update({"rows": a.rows, "reads": len(lat), "read_p50_ms": q(0.5), "read_p95_ms": q(0.95), "read_max_ms": q(1.0),
                        "reads_waiting_over_1s": sum(1 for x in lat if x > 1000)})
            print(json.dumps(out))
            loader.close()
            reader.close()
        finally:
            server.send_signal(signal.SIGTERM)
            server.wait(60)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
