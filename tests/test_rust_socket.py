# SPDX-License-Identifier: AGPL-3.0-only
"""Several MCP clients share one durable server (`niisa serve DIR --socket PATH`), each through
`niisa connect PATH`, as Claude Desktop's sessions do through its launcher: a client can wait for
the server to start, sees what another committed, and can leave without stopping the server or
the other clients; a stopped server keeps its commits."""

from __future__ import annotations

import json
import os
import threading
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import run
from test_rust_server import hand_built_model_dir

CELL = {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}


class Client:
    def __init__(self, binary, sock, wait=0):
        self.proc = subprocess.Popen([str(binary), "connect", str(sock), "--wait", str(wait)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.i = 0

    def rpc(self, method, params=None):
        self.i += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.i, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        r = json.loads(self.proc.stdout.readline())
        assert r["id"] == self.i
        return r["result"]

    def call(self, tool, args):
        r = self.rpc("tools/call", {"name": tool, "arguments": args})
        body = json.loads(r["content"][0]["text"])
        assert not r["isError"], body
        return body

    def close(self):
        self.proc.stdin.close()
        assert self.proc.wait(10) == 0


@pytest.fixture
def engine(tmp_path, binary):  # noqa: F811
    d = hand_built_model_dir(tmp_path / "m", text=True)
    run(binary, "compile", d, "--out", d / "engine")
    # A Unix socket path must be short (104 bytes on macOS), shorter than pytest's tmp_path.
    short = Path(tempfile.mkdtemp(prefix="niisa"))
    yield d / "engine", short / "s.sock"
    shutil.rmtree(short, ignore_errors=True)


def start(binary, engine_dir, sock, env=None):  # noqa: F811
    return subprocess.Popen([str(binary), "serve", str(engine_dir), "--socket", str(sock)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                            env=None if env is None else {**os.environ, **env})


def stop(server):
    server.send_signal(signal.SIGTERM)
    assert server.wait(10) == 0


def value(client):
    return client.call("read_cells", {"cube": "Finance", "cells": [CELL]})["cells"][0]["value"]


def test_clients_share_one_server(binary, engine):  # noqa: F811
    engine_dir, sock = engine
    assert subprocess.run([str(binary), "connect", str(sock), "--probe"]).returncode == 1
    a = Client(binary, sock, wait=30)  # before the server: it waits
    time.sleep(0.3)
    server = start(binary, engine_dir, sock)
    try:
        assert a.rpc("initialize", {"protocolVersion": "2025-06-18"})["serverInfo"]
        b = Client(binary, sock, wait=30)
        assert b.rpc("initialize", {"protocolVersion": "2025-06-18"})["serverInfo"]
        assert any(t["name"] == "load_data" for t in b.rpc("tools/list")["tools"])
        assert a.call("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 42}]})["committed_version"] == 1
        assert value(b) == "42.00"
        # A second server cannot take the directory while this one holds it.
        assert subprocess.run([str(binary), "serve", str(engine_dir), "--socket", str(sock) + "2"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30).returncode != 0
        a.close()  # one session leaves; the server and the other session stay
        assert value(b) == "42.00"
        c = Client(binary, sock)
        assert c.call("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 43}]})["committed_version"] == 2
        assert value(b) == "43.00"
        assert subprocess.run([str(binary), "connect", str(sock), "--probe"]).returncode == 0
        b.close()
        c.close()
    finally:
        stop(server)
    server = start(binary, engine_dir, sock)  # the commits survive, and a stale socket file is replaced
    try:
        d = Client(binary, sock, wait=30)
        assert value(d) == "43.00"
        d.close()
    finally:
        stop(server)


def test_more_sessions_than_call_threads(binary, engine):  # noqa: F811
    """Calls run on a fixed pool of call threads (socket.rs call_pool): with 2 threads, 12 sessions
    writing at once each get their own answers, in order, and every write counts."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "2"})
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(12)]
        errors = []

        def work(c):
            try:
                for _ in range(5):
                    c.call("write_cells", {"cube": "Finance", "mode": "add", "cells": [{"cell": CELL, "value": 1}]})
                    float(value(c))
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=work, args=(c,)) for c in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        assert not errors, errors
        assert value(clients[0]) == "60.00"
        # Several requests sent at once on one session are answered in the order sent.
        c = clients[1]
        for i in range(1, 6):
            c.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 100 + i, "method": "tools/list", "params": {}}) + "\n")
        c.proc.stdin.flush()
        assert [json.loads(c.proc.stdout.readline())["id"] for _ in range(5)] == [101, 102, 103, 104, 105]
        for c in clients:
            c.close()
    finally:
        stop(server)


def test_reads_run_side_by_side(binary, engine):  # noqa: F811
    """Reads share the hub (docs/concurrency.md, step A): four reads that each take 1.5 s
    (NIISA_TEST_SLOW) finish together, not one after another (6 s); a write waits for them."""
    engine_dir, sock = engine
    server = start(binary, engine_dir, sock, env={"NIISA_TEST_SLOW": "read_cells", "NIISA_CALL_THREADS": "4"})
    try:
        clients = [Client(binary, sock, wait=30) for _ in range(4)]
        for c in clients:
            c.rpc("ping")
        seen, errors = [], []

        def read(c):
            try:
                seen.append(value(c))
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        t = time.monotonic()
        threads = [threading.Thread(target=read, args=(c,)) for c in clients]
        for th in threads:
            th.start()
        for th in threads:
            th.join(60)
        took = time.monotonic() - t
        assert not errors, errors
        assert len(seen) == 4 and len(set(seen)) == 1
        assert took < 4.0, f"4 reads of 1.5 s took {took:.1f} s: they did not run side by side"
        w = Client(binary, sock)
        assert w.call("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 7}]})["committed_version"] == 1
        assert value(clients[0]) == "7.00"
        for c in clients + [w]:
            c.close()
    finally:
        stop(server)


def test_reads_go_on_while_a_load_plans(binary, engine):  # noqa: F811
    """A load plans beside readers and takes the hub alone only to commit (docs/concurrency.md,
    step B): while its planning takes 1.5 s (NIISA_TEST_SLOW_PREPARE), a read answers at once
    with the value from before the load, and a write waits for the load and commits after it."""
    engine_dir, sock = engine
    imp = sock.parent / "import"
    imp.mkdir()
    dims = list(CELL)
    (imp / "one.csv").write_text(",".join(dims) + ",value\n" + ",".join(CELL[d] for d in dims) + ",42\n")
    server = start(binary, engine_dir, sock, env={"NIISA_TEST_SLOW_PREPARE": "load_data", "NIISA_CALL_THREADS": "4",
                                                  "NIISA_IMPORT_DIR": str(imp)})
    try:
        loader, reader, writer = (Client(binary, sock, wait=30) for _ in range(3))
        before = value(reader)
        done = {}

        def load():
            done["load"] = loader.call("load_data", {"cube": "Finance", "file": "one.csv"})

        def write():
            done["write"] = writer.call("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 7}]})

        th = threading.Thread(target=load)
        th.start()
        time.sleep(0.4)  # the load is planning
        t = time.monotonic()
        assert value(reader) == before
        took = time.monotonic() - t
        assert took < 0.8, f"a read during the load's planning took {took:.2f} s: it waited for the load"
        tw = threading.Thread(target=write)
        tw.start()
        th.join(30)
        tw.join(30)
        assert done["load"]["committed_version"] == 1 and done["load"]["cells_changed"] == 1
        assert done["write"]["committed_version"] == 2, "the write went before the load it waited for"
        assert value(reader) == "7.00"
        for c in (loader, reader, writer):
            c.close()
    finally:
        stop(server)


def test_no_reader_sees_part_of_a_commit(binary, engine):  # noqa: F811
    """A writer moves 1 from AU01 to NZ01 in each commit while readers read their total, Group:
    every read sees the total it had before, never a commit half applied."""
    engine_dir, sock = engine
    calls = sock.parent / "calls.jsonl"
    server = start(binary, engine_dir, sock, env={"NIISA_CALL_THREADS": "6", "NIISA_CALL_LOG": str(calls)})
    try:
        au, nz, group = dict(CELL, Entity="AU01"), dict(CELL, Entity="NZ01"), dict(CELL, Entity="Group")
        w = Client(binary, sock, wait=30)
        w.call("write_cells", {"cube": "Finance", "cells": [{"cell": au, "value": 1000}, {"cell": nz, "value": 1000}]})
        total = w.call("read_cells", {"cube": "Finance", "cells": [group]})["cells"][0]["value"]
        readers = [Client(binary, sock) for _ in range(5)]
        done, errors, reads = threading.Event(), [], []

        def write():
            try:
                for _ in range(60):
                    w.call("write_cells", {"cube": "Finance", "mode": "add", "cells": [{"cell": au, "value": -1}, {"cell": nz, "value": 1}]})
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)
            finally:
                done.set()

        def read(c):
            try:
                while not done.is_set():
                    cells = c.call("read_cells", {"cube": "Finance", "cells": [group, au, nz]})["cells"]
                    reads.append(tuple(x["value"] for x in cells))
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)

        threads = [threading.Thread(target=write)] + [threading.Thread(target=read, args=(c,)) for c in readers]
        for th in threads:
            th.start()
        for th in threads:
            th.join(120)
        assert not errors, errors
        assert reads
        for g, a, n in reads:
            assert g == total, (g, a, n)
            assert float(a) + float(n) == 2000.0, (g, a, n)
        assert value(w) is not None
        final = w.call("read_cells", {"cube": "Finance", "cells": [au, nz]})["cells"]
        assert [x["value"] for x in final] == ["940.00", "1060.00"]
        for c in readers + [w]:
            c.close()
    finally:
        stop(server)
    # Calls answered side by side write whole records to the call log, one after another.
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(records) >= len(reads) + 60


def test_reads_answer_between_a_batchs_calls(binary, engine):  # noqa: F811
    """Over a socket a batch runs call by call (socket.rs answer_batch), each call taking the hub
    for itself (Nov 29: the Explorer showed "Reading…" until an agent's whole batch was done).
    Three writes in a sandbox that each take 1.5 s (NIISA_TEST_SLOW): a read of the base answers
    in well under the batch's 4.5 s, and the batch's answer is the one it gives over stdio."""
    engine_dir, sock = engine
    other = {**CELL, "Time": "Feb"}
    calls = [{"tool": "create_sandbox", "arguments": {"name": "b"}}]
    calls += [{"tool": "write_cells", "arguments": {"sandbox": "b", "cube": "Finance", "cells": [{"cell": c, "value": v}]}}
              for c, v in ((CELL, 5), (other, 6), (CELL, 7))]
    calls += [{"tool": "commit_sandbox", "arguments": {"sandbox": "b"}}]
    server = start(binary, engine_dir, sock, env={"NIISA_TEST_SLOW": "write_cells", "NIISA_CALL_THREADS": "4"})
    try:
        agent, reader = Client(binary, sock, wait=30), Client(binary, sock, wait=30)
        before = value(reader)
        done = {}
        th = threading.Thread(target=lambda: done.update(batch=agent.call("batch", {"calls": calls})))
        t0 = time.monotonic()
        th.start()
        time.sleep(0.5)  # the batch is in its first write
        t = time.monotonic()
        assert value(reader) == before  # the sandbox is not the base
        took = time.monotonic() - t
        th.join(30)
        batch_took = time.monotonic() - t0
        assert took < 2.0, f"a read during a batch took {took:.2f} s: it waited for the whole batch ({batch_took:.1f} s)"
        assert batch_took > 4.0
        assert value(reader) == "7.00"
        socket_answer = done["batch"]
        agent.close()
        reader.close()
    finally:
        stop(server)
    # The same batch on a fresh copy over stdio gives the same answer.
    fresh = engine_dir.parent / "fresh"
    shutil.copytree(engine_dir.parent, fresh, ignore=shutil.ignore_patterns("engine"))
    run(binary, "compile", fresh, "--out", fresh / "engine")
    out = subprocess.run([str(binary), "serve", str(fresh / "engine"), "--memory-only"], capture_output=True, text=True, timeout=60,
                         input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "batch", "arguments": {"calls": calls}}}) + "\n")
    stdio_answer = json.loads(json.loads(out.stdout.splitlines()[0])["result"]["content"][0]["text"])
    assert socket_answer == stdio_answer


def test_a_refused_call_in_a_batch_over_a_socket(binary, engine):  # noqa: F811
    """Split or whole, a batch stops at its first refused call with the same answer, and the
    calls before it stay done."""
    engine_dir, sock = engine
    calls = [{"tool": "write_cells", "arguments": {"cube": "Finance", "cells": [{"cell": CELL, "value": 3}]}},
             {"tool": "write_cells", "arguments": {"cube": "Finance", "cells": [{"cell": {**CELL, "Entity": "Nowhere"}, "value": 4}]}},
             {"tool": "write_cells", "arguments": {"cube": "Finance", "cells": [{"cell": CELL, "value": 9}]}}]
    server = start(binary, engine_dir, sock)
    try:
        c = Client(binary, sock, wait=30)
        r = c.rpc("tools/call", {"name": "batch", "arguments": {"calls": calls}})
        body = json.loads(r["content"][0]["text"])
        assert r["isError"]
        assert body["completed"] == 1 and body["not_run"] == 1
        assert [list(x) for x in body["results"]] == [["tool", "result"], ["tool", "error"]]
        assert value(c) == "3.00"
        c.close()
    finally:
        stop(server)


@pytest.mark.parametrize("plan", [True, False])
def test_reads_go_on_while_a_sandbox_rebuilds(binary, engine, plan):  # noqa: F811
    """A sandbox's structure call rebuilds beside readers (docs/sandbox-rebuilds.md, 5b.1): while
    its rebuild takes 1.5 s (NIISA_TEST_SLOW_PREPARE), a read of the base answers at once, a
    write waits for the call, and the sandbox has the change after it. With NIISA_NO_PLAN=1 the
    read waits for the rebuild, as before 5b.1 (so this test sees the difference)."""
    engine_dir, sock = engine
    env = {"NIISA_TEST_SLOW_PREPARE": "rebuild", "NIISA_CALL_THREADS": "4", "NIISA_CHECK_PLAN": "1"}
    if not plan:
        env["NIISA_NO_PLAN"] = "1"
    server = start(binary, engine_dir, sock, env=env)
    try:
        agent, reader, writer = (Client(binary, sock, wait=30) for _ in range(3))
        sb = agent.call("create_sandbox", {"name": "build"})["sandbox"]
        before = value(reader)
        done = {}

        def structure():
            # A setting with it, so it rebuilds: a description alone no longer does (texts-before-rules.md, fix 2).
            done["structure"] = agent.call("set_metadata", {"sandbox": sb, "description": "rebuilt beside readers", "settings": {"max_new_spread_cells": 5}})

        def write():
            done["write"] = writer.call("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 7}]})

        th = threading.Thread(target=structure)
        th.start()
        time.sleep(0.4)  # the sandbox is rebuilding
        t = time.monotonic()
        assert value(reader) == before
        took = time.monotonic() - t
        if plan:
            assert took < 0.8, f"a read during a sandbox's rebuild took {took:.2f} s: it waited for the rebuild"
        else:
            assert took > 0.8, f"without 5b.1 the read should wait for the rebuild ({took:.2f} s)"
        tw = threading.Thread(target=write)
        tw.start()
        th.join(30)
        tw.join(30)
        assert "error" not in done["structure"], done["structure"]
        assert done["write"]["committed_version"] == 1
        desc = agent.call("describe_model", {"sandbox": sb})
        assert "rebuilt beside readers" in json.dumps(desc)
        assert value(reader) == "7.00"
        for c in (agent, reader, writer):
            c.close()
    finally:
        stop(server)
