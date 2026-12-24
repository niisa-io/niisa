# SPDX-License-Identifier: AGPL-3.0-only
"""The plain check (docs/plain-check.md): every cell worked out again independently and compared
with the engine's. Offline (`niisa audit`, a model as opened from disk) and live (the hidden
`audit` call of a NIISA_AUDIT=1 server, after the writes and commits it served), and a planted
bug (NIISA_TEST_SKIP_RULE leaves one rule's cells stale) that it must catch."""

from __future__ import annotations

import json
import os
import random
import subprocess

import pytest

import test_allocate
import test_rules_4b3a
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import run
from test_rust_server import RustServer, hand_built_model_dir
from test_rust_socket import CELL


def compiled(binary, d):  # noqa: F811
    run(binary, "compile", d, "--out", d / "engine")
    return d / "engine"


ALLOC_ROWS = [["North", "Pool Holder", "Pool", "100"], ["South", "Pool Holder", "Pool", "7"]] + \
    [[r, f"C{i}", "Sales", str(i)] for r in ("North", "South") for i in (1, 2, 3)]

MODELS = {
    "hand_built": lambda p: hand_built_model_dir(p),
    "graph_text_attributes": lambda p: hand_built_model_dir(p, graph=True, text=True, attributes=True),
    "lookups": lambda p: test_rules_4b3a.model_dir(p),
    "allocate": lambda p: test_allocate.model_dir(p, ALLOC_ROWS, region=True),
}


@pytest.mark.parametrize("name", sorted(MODELS))
def test_offline_audit_agrees(binary, tmp_path, name):  # noqa: F811
    engine = compiled(binary, MODELS[name](tmp_path / "m"))
    r = subprocess.run([str(binary), "audit", str(engine), "--sample", "300"], capture_output=True, text=True)
    report = json.loads(r.stdout)
    assert r.returncode == 0 and report["ok"], report["first_mismatches"]
    assert sum(c["leaf_cells"] for c in report["cubes"]) > 0


class Calls:
    def __init__(self, server):
        self.s, self.i = server, 0

    def call(self, tool, args):
        self.i += 1
        r = self.s.handle({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(r["result"]["content"][0]["text"]), r["result"]["isError"]


def session(c, rng, cells, steps=60):
    """Random writes in the base and in sandboxes (committed, discarded, or left open)."""
    sb = None
    for _ in range(steps):
        if sb is None and rng.random() < 0.2:
            sb = c.call("create_sandbox", {})[0]["sandbox"]
        cube, cell = rng.choice(cells)
        value = rng.choice([None, rng.randint(-500, 5000), rng.randint(1, 9999) / 100])
        c.call("write_cells", {"cube": cube, "cells": [{"cell": cell, "value": value}], **({"sandbox": sb} if sb else {})})
        if sb and rng.random() < 0.15:
            c.call("commit_sandbox" if rng.random() < 0.7 else "discard_sandbox", {"sandbox": sb})
            sb = None


def live(binary, engine, env=None):  # noqa: F811
    return RustServer(binary, engine, env={**os.environ, "NIISA_AUDIT": "1", **(env or {})})


@pytest.mark.parametrize("seed", [1, 2])
def test_live_audit_agrees_after_writes_and_commits(binary, tmp_path, seed):  # noqa: F811
    rng = random.Random(seed)
    engine = compiled(binary, hand_built_model_dir(tmp_path / "m"))
    s = live(binary, engine)
    c = Calls(s)
    accounts = ["Sales", "Salaries", "Rent"]
    cells = [("Finance", {**CELL, "Account": a, "Entity": e}) for a in accounts for e in ("AU01", "NZ01")]
    session(c, rng, cells)
    report, bad = c.call("audit", {"sample": 500})
    assert not bad and report["ok"], report["first_mismatches"]
    s.close()


def test_live_audit_agrees_on_allocations(binary, tmp_path):  # noqa: F811
    rng = random.Random(5)
    engine = compiled(binary, test_allocate.model_dir(tmp_path / "m", ALLOC_ROWS, customers=3, region=True))
    s = live(binary, engine)
    c = Calls(s)
    cells = [("Sales", {"Region": r, "Customer": k, "Measure": m}) for r in ("North", "South")
             for k, m in [("Pool Holder", "Pool")] + [(f"C{i}", "Sales") for i in (1, 2, 3)]]
    session(c, rng, cells, 80)
    report, bad = c.call("audit", {"sample": 300})
    assert not bad and report["ok"], report["first_mismatches"]
    s.close()


def test_the_plain_check_catches_a_stale_rule_cell(binary, tmp_path):  # noqa: F811
    engine = compiled(binary, hand_built_model_dir(tmp_path / "m"))
    s = live(binary, engine, {"NIISA_TEST_SKIP_RULE": "fx_reporting"})
    c = Calls(s)
    _, bad = c.call("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 1234}]})
    assert not bad
    report, bad = c.call("audit", {"sample": 100})
    assert bad and not report["ok"] and report["mismatches"] >= 1, report
    assert any(m["rule"] == "fx_reporting" for m in report["first_mismatches"]), report["first_mismatches"]
    s.close()


def test_audit_is_hidden_without_the_switch(binary, tmp_path):  # noqa: F811
    s = RustServer(binary, compiled(binary, hand_built_model_dir(tmp_path / "m")))
    r = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "audit", "arguments": {}}})
    assert "error" in r and "Unknown tool" in r["error"]["message"], r
    s.close()
