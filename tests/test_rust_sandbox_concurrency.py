# SPDX-License-Identifier: AGPL-3.0-only
"""Writes into different sandboxes run side by side (docs/concurrency.md, Step E): write_cells and
copy_slice into a sandbox without a model of its own take the server shared and the sandbox's own
call lock. Random scripts run at once end where the same scripts run one after another do; two
clients adding to one cell of the same sandbox lose no update; the base never moves."""

from __future__ import annotations

import json
import random
import threading
import time

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_socket import CELL, Client, engine, start, stop  # noqa: F401 (engine is a fixture)

LEAVES = {
    "Entity": ["AU01", "NZ01"],
    "Account": ["Sales", "Services", "Materials", "Salaries"],
    "Department": ["Sales Dept", "Ops", "Corporate"],
    "Time": ["Jan", "Feb"],
    "Currency": ["AUD", "NZD"],
}

# Totals and rule cells each sandbox is read at in the end.
GRID = [
    {"Entity": e, "Account": a, "Department": "All Departments", "Time": t, "Scenario": "Actual", "Currency": "All Currencies", "Measure": m}
    for e in ["Group", "AU01"] for a in ["EBITDA", "Gross Margin", "Revenue", "Margin %"] for t in ["FY", "Jan"] for m in ["Local Amt", "Reporting Amt"]
] + [
    {"Entity": e, "Account": a, "Department": d, "Time": t, "Scenario": "Actual", "Currency": c, "Measure": "Local Amt"}
    for e in LEAVES["Entity"] for a in LEAVES["Account"] for d in LEAVES["Department"] for t in LEAVES["Time"] for c in LEAVES["Currency"]
]


def leaf(r):
    cell = {d: r.choice(v) for d, v in LEAVES.items()}
    return {**cell, "Scenario": "Actual", "Measure": "Local Amt"}


def script(seed, n=40):
    """A client's calls into its sandbox: sets, adds, a spread onto a total, a retried op_id, reads."""
    r = random.Random(seed)
    calls = []
    for i in range(n):
        kind = r.random()
        if kind < 0.45:
            cells = [{"cell": leaf(r), "value": f"{r.randint(-500, 5000)}.{r.randint(0, 99):02d}"} for _ in range(r.randint(1, 12))]
            calls.append(("write_cells", {"cube": "Finance", "cells": cells, "op_id": f"{seed}-{i}"}))
        elif kind < 0.7:
            cells = [{"cell": leaf(r), "value": r.randint(1, 300)} for _ in range(r.randint(1, 6))]
            calls.append(("write_cells", {"cube": "Finance", "cells": cells, "mode": "add"}))
        elif kind < 0.8:
            total = {**leaf(r), "Account": "Revenue", "Department": "All Departments"}
            calls.append(("write_cells", {"cube": "Finance", "cells": [{"cell": total, "value": r.randint(100, 9000)}], "spread": "equal"}))
        elif kind < 0.88 and calls and calls[-1][0] == "write_cells" and "op_id" in calls[-1][1]:
            calls.append(calls[-1])  # a retry: answered from the sandbox's op answers, changing nothing
        else:
            calls.append(("read_cells", {"cube": "Finance", "cells": [leaf(r), GRID[r.randrange(16)]]}))
    return calls


def run(client, sandbox, calls):
    for tool, args in calls:
        client.call(tool, {**args, "sandbox": sandbox})


def grid(client, sandbox=None):
    args = {"cube": "Finance", "cells": GRID}
    if sandbox:
        args["sandbox"] = sandbox
    return [c["value"] for c in client.call("read_cells", args)["cells"]]


def test_writes_into_different_sandboxes_run_side_by_side(binary, engine):  # noqa: F811
    """Four writes that each take 1.5 s (NIISA_TEST_SLOW), each into its own sandbox, finish
    together; with NIISA_SANDBOX_WRITES_ALONE=1 they take turns, as every write did before."""
    engine_dir, sock = engine
    for alone, bound in (("0", lambda t: t < 4.0), ("1", lambda t: t >= 5.5)):
        server = start(binary, engine_dir, sock, env={"NIISA_TEST_SLOW": "write_cells", "NIISA_CALL_THREADS": "4", "NIISA_SANDBOX_WRITES_ALONE": alone})
        try:
            clients = [Client(binary, sock, wait=30) for _ in range(4)]
            boxes = [c.call("create_sandbox", {})["sandbox"] for c in clients]
            errors = []

            def write(c, sb):
                try:
                    c.call("write_cells", {"cube": "Finance", "sandbox": sb, "cells": [{"cell": CELL, "value": 5}]})
                except Exception as e:  # noqa: BLE001 (reported below)
                    errors.append(e)

            t = time.monotonic()
            threads = [threading.Thread(target=write, args=(c, sb)) for c, sb in zip(clients, boxes)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(60)
            took = time.monotonic() - t
            assert not errors, errors
            assert bound(took), f"NIISA_SANDBOX_WRITES_ALONE={alone}: 4 sandbox writes of 1.5 s took {took:.1f} s"
            for c, sb in zip(clients, boxes):
                assert c.call("read_cells", {"cube": "Finance", "sandbox": sb, "cells": [CELL]})["cells"][0]["value"] == "5.00"
                c.close()
        finally:
            stop(server)


def test_random_scripts_side_by_side_end_as_one_after_another(binary, engine):  # noqa: F811
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "6", "NIISA_AUDIT": "1"})
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(6)]
        base = grid(clients[0])
        scripts = [script(seed) for seed in range(6)]
        boxes = [c.call("create_sandbox", {"name": f"side by side {i}"})["sandbox"] for i, c in enumerate(clients)]
        errors = []

        def go(c, sb, calls):
            try:
                run(c, sb, calls)
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=go, args=a) for a in zip(clients, boxes, scripts)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(300)
        assert not errors, errors
        together = [grid(clients[0], sb) for sb in boxes]
        # The same scripts again, one after another, in fresh sandboxes.
        alone = []
        for i, calls in enumerate(scripts):
            sb = clients[0].call("create_sandbox", {"name": f"alone {i}"})["sandbox"]
            run(clients[0], sb, calls)
            alone.append(grid(clients[0], sb))
        for i, (a, b) in enumerate(zip(together, alone)):
            diff = [(GRID[k], x, y) for k, (x, y) in enumerate(zip(a, b)) if x != y]
            assert not diff, f"script {i}: {len(diff)} cells differ, first {diff[:3]}"
        assert grid(clients[0]) == base, "the base moved"
        # Each sandbox still validates and commits as before.
        assert clients[1].call("validate_sandbox", {"sandbox": boxes[1]})["valid"] is True
        clients[1].call("commit_sandbox", {"sandbox": boxes[1]})
        assert grid(clients[0]) == together[1]
        audit = clients[0].call("audit", {"sample": 500})  # the plain check on the base as committed
        assert audit["ok"], audit["first_mismatches"]
        for c in clients:
            c.close()
    finally:
        stop(server)


def test_adds_into_one_sandbox_lose_nothing(binary, engine):  # noqa: F811
    """Two clients add 1 to the same cell of one sandbox 30 times each, at once: the sandbox's
    call lock lets each add plan from the value the one before it left (NIISA_TEST_SLOW_APPLY
    widens the gap between a write's plan and its apply, where an unlocked add would be lost)."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "4", "NIISA_TEST_SLOW_APPLY": "1"})
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(2)]
        sb = clients[0].call("create_sandbox", {})["sandbox"]
        clients[0].call("write_cells", {"cube": "Finance", "sandbox": sb, "cells": [{"cell": CELL, "value": 0}]})
        errors = []

        def add(c):
            try:
                for _ in range(30):
                    c.call("write_cells", {"cube": "Finance", "sandbox": sb, "mode": "add", "cells": [{"cell": CELL, "value": 1}]})
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=add, args=(c,)) for c in clients]
        for th in threads:
            th.start()
        for th in threads:
            th.join(120)
        assert not errors, errors
        assert clients[0].call("read_cells", {"cube": "Finance", "sandbox": sb, "cells": [CELL]})["cells"][0]["value"] == "60.00"
        for c in clients:
            c.close()
    finally:
        stop(server)


def test_a_panic_in_a_sandbox_write_over_a_socket_reopens_the_model(binary, engine):  # noqa: F811
    """Crash-only on the shared path: a sandbox write that panics may leave its sandbox half
    changed, so the model is opened again before the answer goes back, as with the server alone."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_TEST_PANIC": "write_cells"})
    try:
        c = Client(binary, sock, wait=30)
        before = c.call("read_cells", {"cube": "Finance", "cells": [CELL]})["cells"][0]["value"]
        sb = c.call("create_sandbox", {"name": "sb1"})["sandbox"]
        r = c.rpc("tools/call", {"name": "write_cells", "arguments": {"cube": "Finance", "sandbox": sb, "cells": [{"cell": CELL, "value": 1}]}})
        body = json.loads(r["content"][0]["text"])
        assert r["isError"] and body["error"] == "InternalError", body
        # the sandbox comes back from its file as before the write (docs/durable-sandboxes.md)
        assert body["models_reopened"][0]["sandboxes_lost"] == [], body
        assert c.call("read_cells", {"cube": "Finance", "cells": [CELL]})["cells"][0]["value"] == before
        assert c.call("read_cells", {"cube": "Finance", "sandbox": sb, "cells": [CELL]})["cells"][0]["value"] == before
        sb2 = c.call("create_sandbox", {"name": "sb2"})["sandbox"]
        c.call("commit_sandbox", {"sandbox": sb2})
        c.close()
    finally:
        stop(server)


def test_writes_and_commits_at_once_leave_a_base_the_plain_check_agrees_with(binary, engine):  # noqa: F811
    """Six clients each open a sandbox, write into it at random and commit, eight times over, at
    once: sandbox writes run beside each other and beside commits (by fold) of other sandboxes.
    The plain check then works out every cell of the base again (docs/plain-check.md)."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "6", "NIISA_AUDIT": "1"})
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(6)]
        errors, committed, refused = [], [], []

        def agent(c, seed):
            r = random.Random(seed)
            try:
                for round_ in range(8):
                    sb = c.call("create_sandbox", {"name": f"agent {seed} round {round_}"})["sandbox"]
                    for _ in range(r.randint(1, 4)):
                        cells = [{"cell": leaf(r), "value": f"{r.randint(-900, 9000)}.{r.randint(0, 99):02d}"} for _ in range(r.randint(1, 8))]
                        c.call("write_cells", {"cube": "Finance", "sandbox": sb, "cells": cells, "mode": r.choice(["set", "add"])})
                    out = c.rpc("tools/call", {"name": "commit_sandbox", "arguments": {"sandbox": sb}})
                    if out["isError"]:  # a conflict with another agent's commit: give the sandbox up
                        refused.append(json.loads(out["content"][0]["text"]))
                        c.call("discard_sandbox", {"sandbox": sb})
                    else:
                        committed.append(sb)
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=agent, args=(c, 100 + i)) for i, c in enumerate(clients)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(300)
        assert not errors, errors
        # 96 leaf cells, so agents often write the same ones: a refusal is a conflict, never anything else.
        assert all("has since changed what it changes" in r.get("problem", "") for r in refused), refused[:3]
        assert len(committed) >= 12, f"only {len(committed)} of 48 sandboxes committed"
        audit = clients[0].call("audit", {"sample": 1000})
        assert audit["ok"], audit["first_mismatches"]
        for c in clients:
            c.close()
    finally:
        stop(server)
