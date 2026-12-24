# SPDX-License-Identifier: AGPL-3.0-only
"""A plain create_sandbox opens beside other calls (docs/create-sandbox-alongside.md): with the
server taken shared, it takes a number from the block reserved in the log and an empty overlay
over the base as it is now, which waits apart until the server is next taken alone; that pins its
version before anything changes. A sandbox opened while a load plans reads the base as at its
open, not the load; numbers stay unique across opens at once and a restart; and NIISA_CREATE_ALONE=1
opens every sandbox alone, as before. Planted bugs (an overlay taken in without its pin, a number
read and then stored) fail these tests."""

from __future__ import annotations

import threading
import time

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_socket import CELL, Client, engine, start, stop, value  # noqa: F401 (engine is a fixture)

TOTAL = {**CELL, "Department": "All Departments"}


def read(client, cells, sandbox=None):
    args = {"cube": "Finance", "cells": cells}
    if sandbox:
        args["sandbox"] = sandbox
    return [c["value"] for c in client.call("read_cells", args)["cells"]]


@pytest.mark.parametrize("alone", ["0", "1"])
def test_sandboxes_open_while_a_sandbox_write_runs(binary, engine, alone):  # noqa: F811
    """A sandbox write that takes 1.5 s (NIISA_TEST_SLOW) holds the server shared: four sandboxes
    open meanwhile at once. With NIISA_CREATE_ALONE=1 each waits for the write, as before."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_TEST_SLOW": "write_cells", "NIISA_CALL_THREADS": "6", "NIISA_CREATE_ALONE": alone})
    try:
        writer = Client(binary, sock, wait=30)
        openers = [Client(binary, sock, wait=30) for _ in range(4)]
        sb = writer.call("create_sandbox", {"name": "slow"})["sandbox"]
        th = threading.Thread(target=lambda: writer.call("write_cells", {"cube": "Finance", "sandbox": sb, "cells": [{"cell": CELL, "value": 5}]}))
        th.start()
        time.sleep(0.4)  # the write is running
        opened, took, errors = [], [], []

        def open_one(c, i):
            t = time.monotonic()
            try:
                opened.append(c.call("create_sandbox", {"name": f"beside {i}"})["sandbox"])
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)
            took.append(time.monotonic() - t)

        threads = [threading.Thread(target=open_one, args=(c, i)) for i, c in enumerate(openers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        th.join(30)
        assert not errors, errors
        if alone == "0":
            assert max(took) < 0.6, f"opens beside a 1.5 s write took {max(took):.2f} s: they waited for it"
        else:
            assert min(took) > 0.6, f"NIISA_CREATE_ALONE=1: an open took {min(took):.2f} s, so it did not wait for the write"
        assert len(set(opened)) == 4 and sb not in opened
        listed = writer.call("describe_model", {})["open_sandboxes"]
        assert set(opened) | {sb} <= {s["id"] for s in listed}, listed
        for i, o in enumerate(opened):  # each works as any sandbox: a write, a read, a commit
            openers[i].call("write_cells", {"cube": "Finance", "sandbox": o, "cells": [{"cell": {**CELL, "Time": "Feb"}, "value": i + 1}]})
            assert read(openers[i], [{**CELL, "Time": "Feb"}], o) == [f"{i + 1}.00"]
        writer.call("commit_sandbox", {"sandbox": opened[0]})
        assert read(writer, [{**CELL, "Time": "Feb"}]) == ["1.00"]
        assert read(writer, [CELL], sb) == ["5.00"]
        for c in openers + [writer]:
            c.close()
    finally:
        stop(server)


def test_a_sandbox_opened_while_a_load_plans_reads_the_base_as_at_its_open(binary, engine):  # noqa: F811
    """The load plans beside readers (1.5 s, NIISA_TEST_SLOW_PREPARE), then takes the server alone
    to commit: the sandbox opened during its planning is taken in first, its version pinned, so it
    goes on reading the base from before the load, its totals too, while the base has the load."""
    engine_dir, sock = engine
    imp = sock.parent / "import"
    imp.mkdir()
    dims = list(CELL)
    (imp / "one.csv").write_text(",".join(dims) + ",value\n" + ",".join(CELL[d] for d in dims) + ",42\n")
    server = start(binary, engine_dir, sock, env={"NIISA_TEST_SLOW_PREPARE": "load_data", "NIISA_CALL_THREADS": "4", "NIISA_IMPORT_DIR": str(imp)})
    try:
        loader, agent = Client(binary, sock, wait=30), Client(binary, sock, wait=30)
        before = read(agent, [CELL, TOTAL])
        done = {}
        th = threading.Thread(target=lambda: done.update(load=loader.call("load_data", {"cube": "Finance", "file": "one.csv"})))
        th.start()
        time.sleep(0.4)  # the load is planning
        t = time.monotonic()
        sb = agent.call("create_sandbox", {"name": "during the load"})["sandbox"]
        took = time.monotonic() - t
        assert took < 0.8, f"an open during the load's planning took {took:.2f} s: it waited for the load"
        th.join(30)
        assert done["load"]["cells_changed"] == 1
        assert read(agent, [CELL]) == ["42.00"]
        assert read(agent, [CELL, TOTAL], sb) == before, "the sandbox sees the load committed after it opened"
        # A write in the sandbox works from what it sees.
        feb = {**CELL, "Time": "Feb"}
        agent.call("write_cells", {"cube": "Finance", "sandbox": sb, "cells": [{"cell": feb, "value": 3}]})
        assert read(agent, [CELL, feb], sb) == [before[0], "3.00"]
        loader.close()
        agent.close()
    finally:
        stop(server)


def test_sandbox_numbers_stay_unique_across_opens_at_once_and_a_restart(binary, engine):  # noqa: F811
    """Eight clients open ten sandboxes each at once; every number is different, and after a
    restart new numbers come after them (the block reserved in the log)."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "8"})
    ids, errors = [], []
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(8)]
        clients[0].call("create_sandbox", {})  # the first opens alone and reserves a block

        def opens(c):
            try:
                for _ in range(10):
                    ids.append(c.call("create_sandbox", {})["sandbox"])
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=opens, args=(c,)) for c in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not errors, errors
        assert len(ids) == 80 and len(set(ids)) == 80, f"{80 - len(set(ids))} numbers given twice"
        assert len(clients[0].call("describe_model", {})["open_sandboxes"]) == 81
        for c in clients:
            c.close()
    finally:
        stop(server)
    server = start(binary, engine_dir, sock)
    try:
        c = Client(binary, sock, wait=30)
        new = int(c.call("create_sandbox", {})["sandbox"][2:])
        assert new > max(int(i[2:]) for i in ids)
        c.close()
    finally:
        stop(server)


def test_many_opens_beside_writes_and_commits_leave_a_base_the_plain_check_agrees_with(binary, engine):  # noqa: F811
    """Opens at once beside sandbox writes and commits, each sandbox written once and committed or
    discarded; then the plain check works out every cell of the base again."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "6", "NIISA_AUDIT": "1"})
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(6)]
        errors = []
        months = ["Jan", "Feb"]

        def agent(c, k):
            try:
                for r in range(10):
                    sb = c.call("create_sandbox", {"name": f"{k}-{r}"})["sandbox"]
                    cell = {**CELL, "Entity": ["AU01", "NZ01"][k % 2], "Department": ["Sales Dept", "Ops", "Corporate"][k % 3], "Time": months[r % 2]}
                    c.call("write_cells", {"cube": "Finance", "sandbox": sb, "cells": [{"cell": cell, "value": k * 100 + r}]})
                    out = c.rpc("tools/call", {"name": "commit_sandbox", "arguments": {"sandbox": sb}})
                    if out["isError"]:
                        c.call("discard_sandbox", {"sandbox": sb})
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=agent, args=(c, i)) for i, c in enumerate(clients)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(300)
        assert not errors, errors
        assert clients[0].call("describe_model", {})["open_sandboxes"] == []
        audit = clients[0].call("audit", {"sample": 1000})
        assert audit["ok"], audit["first_mismatches"]
        for c in clients:
            c.close()
    finally:
        stop(server)
