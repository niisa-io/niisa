# SPDX-License-Identifier: AGPL-3.0-only
"""Agent speed (stage plan 8a.5c): calls, answer characters and server time for a fixed set of
tasks taken from Claude Desktop sessions' call logs, run against niisa binaries.

    .venv/bin/python scripts/agent_speed.py OLD_BINARY NEW_BINARY

The old binary does each task one call per step, as agents did in the logs (and refreshes and
commits again when a commit is refused because the base moved). The new one uses batch where an
agent makes several calls in a row. Each run starts from the same small model."""

from __future__ import annotations

import json
from decimal import Decimal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from test_rust_server import hand_built_model_dir  # noqa: E402

from niisa_ref.export import export_dir  # noqa: E402

AT = {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
ACCOUNTS = ["Sales", "Services", "Materials", "Salaries"]


class Run:
    def __init__(self, binary: str, engine: Path) -> None:
        self.proc = subprocess.Popen([binary, "serve", str(engine), "--memory-only"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.calls = self.chars = 0
        self.seconds = 0.0
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})

    def send(self, message: dict) -> dict:
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def call(self, tool: str, **args) -> tuple:
        start = time.perf_counter()
        r = self.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
        self.seconds += time.perf_counter() - start
        text = r["content"][0]["text"]
        self.calls += 1
        self.chars += len(text)
        return json.loads(text), r["isError"]

    def steps(self, calls: list, batch: bool) -> None:
        """Calls in a row: one batch, or one by one."""
        if batch:
            _, err = self.call("batch", calls=[{"tool": t, "arguments": a} for t, a in calls])
            assert not err
        else:
            for t, a in calls:
                _, err = self.call(t, **a)
                assert not err, (t, a)

    def commit(self, sandbox: str) -> None:
        """As an agent does: when the base moved, an old server refuses; refresh, then commit again."""
        answer, err = self.call("commit_sandbox", sandbox=sandbox)
        if err and "refresh_sandbox" in answer["valid_options"]:
            self.call("refresh_sandbox", sandbox=sandbox)
            answer, err = self.call("commit_sandbox", sandbox=sandbox)
        assert not err, answer

    def close(self) -> None:
        self.proc.stdin.close()
        self.proc.wait(timeout=30)


def build_model(r: Run, batch: bool) -> None:
    """Five structure calls in a row into one sandbox, then commit (the Gearshop build)."""
    dims = [{"name": f"D{i}", "hierarchies": {f"All D{i}": [f"All D{i}"] + [f"  D{i} {j}" for j in range(12)]}} for i in range(4)]
    calls = [("create_sandbox", {"name": "build"})] + [("add_dimension", {"sandbox": "build", "dimension": d}) for d in dims]
    calls += [("add_cube", {"sandbox": "build", "cube": {"name": "Plan", "dimensions": [d["name"] for d in dims]}}),
              ("commit_sandbox", {"sandbox": "build"})]
    r.steps(calls, batch)


def compare_drills(r: Run, batch: bool) -> None:
    """drill_through on the same total for each entity and account (five calls in the logs)."""
    r.steps([("drill_through", {"cube": "Finance", "cell": {"Account": a, "Measure": "Local Amt"}, "limit": 10}) for a in ACCOUNTS], batch)


def read_cells(r: Run, batch: bool) -> None:
    """One read of 16 cells that differ in two dimensions (one call either way; the answer shrinks)."""
    cells = [{**AT, "Account": a, "Time": t, "Entity": e} for a in ACCOUNTS for t in ("Jan", "Feb") for e in ("AU01", "NZ01")]
    r.call("read_cells", cube="Finance", cells=cells)


def small_edit(r: Run, batch: bool) -> None:
    """Open a sandbox, write four cells, check them, commit."""
    calls = [("create_sandbox", {"name": "edit"}),
             ("write_cells", {"sandbox": "edit", "cube": "Finance", "cells": [{"cell": {**AT, "Account": a}, "value": "10"} for a in ACCOUNTS]}),
             ("read_cells", {"sandbox": "edit", "cube": "Finance", "cells": [{**AT, "Account": a} for a in ("Revenue", "COGS", "Opex", "EBITDA")]}),
             ("commit_sandbox", {"sandbox": "edit"})]
    r.steps(calls, batch)


def three_agents(r: Run, batch: bool) -> None:
    """Three agents, each in its own sandbox on its own cells, commit in turn. Separate agents: no batch."""
    for i, a in enumerate(ACCOUNTS[:3]):
        r.call("create_sandbox", name=f"agent{i}")
        r.call("write_cells", sandbox=f"agent{i}", cube="Finance", cells=[{"cell": {**AT, "Account": a, "Time": "Feb"}, "value": "5"}])
    for i in range(3):
        r.commit(f"agent{i}")


def session_start(r: Run, batch: bool) -> None:
    """describe_model, then the model document (how sessions in the logs begin)."""
    r.call("describe_model")
    r.call("describe_model", document=True)


def scale_totals(r: Run, batch: bool) -> None:
    """One write scaling every total that holds data by 1.08 (seeding years in the logs). The
    totals are found first, in a read not counted."""
    cells = [{**AT, "Account": a, "Entity": e, "Time": t, "Department": d, "Currency": "All Currencies"}
             for a in ("Revenue", "COGS", "Opex", "Sales", "Salaries") for e in ("AU01", "NZ01") for t in ("Jan", "Feb", "FY")
             for d in ("All Departments", "Sales Dept", "Ops")]
    found, _ = r.call("read_cells", cube="Finance", cells=cells)
    r.calls, r.chars = r.calls - 1, r.chars - len(json.dumps(found))
    full = [{**found.get("fixed", {}), **c["cell"]} for c in found["cells"] if c["value"] not in (None, "0.00")]
    answer, err = r.call("write_cells", cube="Finance", spread="proportional", mode="scale", cells=[{"cell": c, "value": "1.08"} for c in full])
    assert not err, answer


def seed_month(r: Run, batch: bool) -> None:
    """Make Feb from Jan times 1.08 (seeding years and versions in the logs). Before: read Jan's totals
    by entity and account, then write each onto Feb with a shape_from spread. After: one copy_slice."""
    if batch:
        answer, err = r.call("copy_slice", cube="Finance", source={"Time": "Jan"}, target={"Time": "Feb"},
                             filter={"Measure": "Local Amt"}, factor="1.08")
        assert not err, answer
        return
    totals = [{**AT, "Account": a, "Entity": e, "Currency": c, "Department": "All Departments"}
              for a in ("Sales", "Services", "Materials", "Salaries", "Shared Services Pool") for e, c in (("AU01", "AUD"), ("NZ01", "NZD"))]
    found, _ = r.call("read_cells", cube="Finance", cells=totals)
    cells = []
    for c in found["cells"]:
        if c["value"] not in (None, "0.00"):
            cell = {**found.get("fixed", {}), **c["cell"], "Time": "Feb"}
            cells.append({"cell": cell, "value": str((Decimal(c["value"]) * Decimal("1.08")).quantize(Decimal("0.01")))})
    answer, err = r.call("write_cells", cube="Finance", spread="proportional", shape_from={"Time": "Jan"}, cells=cells)
    assert not err, answer


TASKS = [session_start, build_model, compare_drills, read_cells, scale_totals, seed_month, small_edit, three_agents]


def measure(binary: str, batch: bool, base: Path) -> dict:
    out = {}
    for task in TASKS:
        engine = Path(tempfile.mkdtemp(dir=base)) / "engine"
        export_dir(hand_built_model_dir(engine.parent / "m"), engine)
        r = Run(binary, engine)
        task(r, batch)
        r.close()
        out[task.__name__] = (r.calls, r.chars, r.seconds)
    return out


def main() -> None:
    old, new = sys.argv[1], sys.argv[2]
    with tempfile.TemporaryDirectory() as tmp:
        before, after = measure(old, False, Path(tmp)), measure(new, True, Path(tmp))
    print(f"| Task | Calls before | Calls after | Answer chars before | Answer chars after | Server ms before | after |")
    print("|---|---|---|---|---|---|---|")
    totals = [0] * 6
    for name in before:
        (c0, b0, s0), (c1, b1, s1) = before[name], after[name]
        for i, v in enumerate((c0, c1, b0, b1, s0 * 1e3, s1 * 1e3)):
            totals[i] += v
        print(f"| {name} | {c0} | {c1} | {b0:,} | {b1:,} | {s0 * 1e3:.1f} | {s1 * 1e3:.1f} |")
    t = totals
    print(f"| total | {t[0]} | {t[1]} | {t[2]:,} | {t[3]:,} | {t[4]:.1f} | {t[5]:.1f} |")


if __name__ == "__main__":
    main()
