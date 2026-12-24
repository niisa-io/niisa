# SPDX-License-Identifier: AGPL-3.0-only
"""The Engine view (docs/swarm-design.md): what runs, what waits and how long calls took, answered
without the model's lock, so it works while a call runs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import run
from test_rust_server import hand_built_model_dir
from test_rust_socket import CELL, Client
from test_ui_4c import post


class Server:
    def __init__(self, binary, d, env=None):
        self.binary = binary
        self.dir = Path(tempfile.mkdtemp(prefix="niisa"))
        self.sock = self.dir / "s.sock"
        self.proc = subprocess.Popen([str(binary), "serve", str(d), "--memory-only", "--socket", str(self.sock), "--ui", "0", "--ui-url-file", str(self.dir / "url")],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, **(env or {})})
        self.clients = []
        self.log_dir = Path(d) / "logs"
        until = time.time() + 20
        while not (self.dir / "url").exists() or not (self.dir / "url").read_text().strip():
            assert time.time() < until
            time.sleep(0.05)
        self.base, self.token = (self.dir / "url").read_text().strip().split("/?token=")

    def client(self, name=None):
        c = Client(self.binary, self.sock, wait=20)
        self.clients.append(c)
        if name:
            c.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": name, "version": "1"}})
        return c

    def engine(self):
        t = time.time()
        status, r = post(self.base, {"tool": "engine_info"}, self.token)
        assert status == 200 and r["ok"]
        return r["result"], time.time() - t

    def stop(self):
        for c in self.clients:
            c.proc.kill()
            c.proc.wait()
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def start(binary, tmp_path):  # noqa: F811
    d = hand_built_model_dir(tmp_path / "m", text=True)
    run(binary, "compile", d, "--out", d / "engine")
    made = []

    def go(env=None):
        made.append(Server(binary, d / "engine", env))
        return made[-1]
    yield go
    for s in made:
        s.stop()


READ = {"cube": "Finance", "cells": [CELL]}


def test_calls_sessions_and_tools(start):
    s = start()
    x, _ = s.engine()
    assert (x["running"], x["waiting"], x["calls"], x["tools"], x["slow"], x["sessions"]["total"]) == (None, 0, 0, [], [], 0)
    a, b = s.client("planner"), s.client()
    for _ in range(5):
        a.call("read_cells", READ)
    b.call("describe_model", {})
    x, _ = s.engine()
    assert x["calls"] == 6 and {t["tool"]: t["calls"] for t in x["tools"]} == {"read_cells": 5, "describe_model": 1}
    t = next(t for t in x["tools"] if t["tool"] == "read_cells")
    assert 0 < t["work_ms"]["p50"] <= t["work_ms"]["p99"] <= t["work_ms"]["max"] < 5000 and t["wait_ms"]["p50"] >= 0
    assert x["sessions"]["total"] == 2 == x["sessions"]["active"] and x["sessions"]["silent"] == 0
    assert {(y["client"], y["version"], y["calls"]) for y in x["sessions"]["shown"]} == {("planner", "1", 5), (None, None, 1)}
    assert (x["running"], x["waiting"]) == (None, 0) and 0 <= x["busy_percent"] <= 100  # so little work may round to 0
    a.close()
    until = time.time() + 5
    while s.engine()[0]["sessions"]["total"] != 1:
        assert time.time() < until
        time.sleep(0.05)
    assert post(s.base, {"tool": "engine_info"})[0] == 403  # the token, as everywhere


def test_agent_counts(start):
    s = start()
    x = s.engine()[0]["sessions"]
    assert (x["total"], x["most"], x["since_start"], x["last_left_s"]) == (0, 0, 0, None)
    for c in [s.client("a"), s.client("b"), s.client("c")]:
        c.call("describe_model", {})
    x = s.engine()[0]["sessions"]
    assert (x["total"], x["most"], x["since_start"], x["last_left_s"]) == (3, 3, 3, None)
    for c in s.clients:
        c.close()
    until = time.time() + 5
    while s.engine()[0]["sessions"]["total"]:
        assert time.time() < until
        time.sleep(0.05)
    s.client("d").call("describe_model", {})
    x = s.engine()[0]["sessions"]
    assert (x["total"], x["most"], x["since_start"]) == (1, 3, 4) and 0 <= x["last_left_s"] <= 10
    until = time.time() + 15  # the sample keeps agents that left between two samples
    while 3 not in [y["agents"] for y in s.engine()[0]["series"]]:
        assert time.time() < until
        time.sleep(0.2)


def test_the_view_answers_while_a_call_runs_and_others_wait(start):
    # A write holds the hub alone, so the reads and the Explorer wait for it (reads alone would
    # run side by side: docs/concurrency.md, step A). A plain create_sandbox opens beside other
    # calls (docs/create-sandbox-alongside.md); NIISA_CREATE_ALONE=1 makes it such a write here.
    s = start({"NIISA_TEST_HANG": "create_sandbox", "NIISA_CREATE_ALONE": "1"})
    stuck, others = s.client("stuck agent"), [s.client(f"w{i}") for i in range(3)]
    with ThreadPoolExecutor(8) as pool:
        try:
            pool.submit(_ignore, stuck.call, "create_sandbox", {})
            time.sleep(0.5)
            for o in others:
                pool.submit(_ignore, o.call, "describe_model", {})
            pool.submit(_ignore, post, s.base, {"tool": "server_info"}, s.token)  # the rest of the Explorer waits its turn
            until = time.time() + 10
            while s.engine()[0]["waiting"] != 4:
                assert time.time() < until
                time.sleep(0.05)
            first, took = s.engine()
            assert took < 1.0
            assert (first["running"]["client"], first["running"]["tool"]) == ("stuck agent", "create_sandbox")
            assert first["running_calls"] == 1
            # The Agents table's "Now": each session's running call; the waiting ones show none.
            now = {y["client"]: (y["now_tool"], y["now_model"]) for y in first["sessions"]["shown"]}
            assert now["stuck agent"][0] == "create_sandbox" and all(now[f"w{i}"] == (None, None) for i in range(3))
            assert [y["now_ms"] for y in first["sessions"]["shown"] if y["client"] == "stuck agent"][0] >= 400
            time.sleep(0.6)
            later, _ = s.engine()
            assert later["running"]["ms"] - first["running"]["ms"] > 400 and later["longest_wait_ms"] > first["longest_wait_ms"] > 0
            assert later["calls"] == 0  # none has finished
        finally:  # or the pool waits for the stuck call for ever
            s.stop()


def test_a_known_wait_and_a_known_piece_of_work(start):
    s = start({"NIISA_TEST_SLOW": "create_sandbox", "NIISA_CREATE_ALONE": "1"})  # works for 1.5 s, holding the hub alone (a write)
    a, b = s.client("worker"), s.client("waiter")
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(a.call, "create_sandbox", {})
        until = time.time() + 10
        while not s.engine()[0]["running"]:
            assert time.time() < until
            time.sleep(0.02)
        pool.submit(b.call, "describe_model", {}).result()
        first.result()
    x, _ = s.engine()
    t = {y["tool"]: y for y in x["tools"]}
    assert t["create_sandbox"]["work_ms"]["max"] >= 1500 and t["create_sandbox"]["wait_ms"]["max"] < 500
    assert t["describe_model"]["wait_ms"]["max"] > 700 > 500 > t["describe_model"]["work_ms"]["max"]
    assert x["work_ms"]["max"] == t["create_sandbox"]["work_ms"]["max"] and x["wait_ms"]["max"] == t["describe_model"]["wait_ms"]["max"]
    assert x["busy_percent"] <= 100
    slow = {y["tool"]: y for y in x["slow"]}
    assert slow["create_sandbox"]["client"] == "worker" and slow["create_sandbox"]["work_ms"] >= 1500 > 500 > slow["create_sandbox"]["wait_ms"]



def test_a_slow_wait_is_logged_with_what_it_waited_behind(start):
    """The Explorer froze while an agent committed (the user, Dec 3): a call that took a second
    or more, waiting and working, is logged with who made it and what it waited behind."""
    s = start({"NIISA_TEST_SLOW": "create_sandbox", "NIISA_CREATE_ALONE": "1"})  # 1.5 s, holding the hub alone
    a = s.client("worker")
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(a.call, "create_sandbox", {})
        until = time.time() + 10
        while not s.engine()[0]["running"]:
            assert time.time() < until
            time.sleep(0.02)
        status, r = post(s.base, {"tool": "server_info"}, s.token)  # the Explorer, waiting for the hub
        assert status == 200
        first.result()
    s.client("reader").call("describe_model", {})  # quick: not logged
    log = s.log_dir / "niisa.log"
    until = time.time() + 5
    while True:
        holds = [json.loads(x) for x in log.read_text().splitlines() if '"slow_hold"' in x] if log.exists() else []
        if len(holds) >= 2 or time.time() > until:
            break
        time.sleep(0.05)
    by = {h["who"]: h for h in holds}
    assert set(by) == {"worker", "explorer"}, holds
    w, e = by["worker"], by["explorer"]
    assert w["tool"] == "create_sandbox" and w["work_ms"] >= 1500 > 500 > w["wait_ms"] and w["level"] == "warn"
    assert e["tool"] == "server_info" and e["wait_ms"] > 700 and e["work_ms"] < 500
    assert [(x["who"], x["tool"]) for x in e["waited_behind"]] == [("worker", "create_sandbox")]


def test_waiting_is_told_from_working(start, tmp_path):
    """Many clients at once: most of a call's time is spent waiting for the others."""
    s = start()
    cs = [s.client(f"w{i}") for i in range(8)]
    grid = {"cube": "Finance", "rows": {"dimension": "Account", "subset": "#_All"}, "columns": {"dimension": "Department", "subset": "#_All"}, "include_empty": True,
            "filter": {"Measure": "Local Amt", "Scenario": "Actual"}}
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda c: [c.call("read_slice", grid) for _ in range(25)], cs))
    x, _ = s.engine()
    assert x["calls"] == 200 and x["waiting"] == 0 and x["running"] is None
    assert x["wait_ms"]["max"] > 0 and x["work_ms"]["max"] > 0
    assert x["wait_ms"]["p99"] >= x["wait_ms"]["p50"]
    # Reads run side by side (docs/concurrency.md, step A): busy is work per second of time, so
    # at most 100% for each call thread (one per core by default).
    assert 0 < x["busy_percent"] <= 100.5 * (os.cpu_count() or 1)
    work = sum(t["total_s"] for t in x["tools"])  # the window is at least a second, and window_s is whole seconds
    assert 100 * work / max(x["window_s"] + 1, 1) - 0.2 <= x["busy_percent"] <= 100 * work / max(x["window_s"], 1) + 0.2


def test_a_call_that_panics_is_not_left_running(start):
    s = start({"NIISA_TEST_PANIC": "read_cells"})
    c = s.client()
    assert c.rpc("tools/call", {"name": "read_cells", "arguments": READ})["isError"]
    c.call("describe_model", {})
    x, _ = s.engine()
    assert (x["running"], x["waiting"], x["calls"]) == (None, 0, 2)


def test_unknown_tool_names_cannot_fill_the_view(start):
    s = start()
    c = s.client()
    for i in range(80):
        _ignore(c.rpc, "tools/call", {"name": f"made_up_{i}_" + "x" * 500, "arguments": {}})
    x, _ = s.engine()
    assert len(x["tools"]) <= 50 and all(len(t["tool"]) <= 40 for t in x["tools"])


def _ignore(f, *args):
    try:
        f(*args)
    except Exception:
        pass


def explorer(mode):
    """Two minutes of the Explorer's page against a server whose server_info does not answer."""
    here = Path(__file__).parent
    out = subprocess.run(["node", str(here / "explorer_busy.js"), str(here.parent / "engine/src/ui.js"), mode], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


@needs_node
def test_the_page_shows_the_engine_before_a_busy_server_lets_it_connect():
    x = explorer("busy")
    assert "952" in x["engine"] and "97%" in x["engine"]
    assert x["asked"]["engine_info"] >= 50 and x["pending"] == {"server_info": 1}


@needs_node
def test_the_page_does_not_pile_up_requests_on_a_server_that_became_busy():
    x = explorer("answers-once")
    assert "952" in x["engine"] and x["asked"]["engine_info"] >= 50
    assert x["pending"]["server_info"] <= 2  # a browser asks a server about six things at once


@needs_node
def test_the_waiting_line_names_what_holds_the_server():
    """The Explorer froze while an agent committed (the user, Dec 3): the line says who, doing
    what, on which model and for how long, rather than only that a change runs."""
    w = explorer("committing")["waits"]
    assert w[0].startswith("Waiting for the server: a change is running"), w  # at 1 s: the Engine view not asked yet
    assert w[1].startswith("Waiting: forecaster is committing to niisa-finance (2.2 s so far; 2 calls wait for it)."), w  # asked at 4 s: 1.2 s then
    assert "This page has waited 5.0 s" in w[1], w

@needs_node
def test_the_page_asks_nothing_without_a_token():
    assert explorer("disconnected") == {"asked": {}, "pending": {}, "engine": ""}


def test_no_function_of_the_page_is_declared_twice():
    """The later one silently takes the earlier one's place: an import dialog's movable() once did,
    and no cell window or element picker could be dragged."""
    names = re.findall(r"^(?:async )?(?:function|const|let) (\w+)", (Path(__file__).parent.parent / "engine/src/ui.js").read_text(), re.M)
    assert len(names) > 50 and sorted(n for n in set(names) if names.count(n) > 1) == []


@needs_node
def test_a_window_is_dragged_by_its_bar_and_resized_by_its_corner():
    here = Path(__file__).parent
    out = subprocess.run(["node", str(here / "explorer_windows.js"), str(here.parent / "engine/src/ui.js")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout) == {"moved": ["70px", "110px"], "let_go": ["70px", "110px"], "sized": ["520px", "350px"], "least": ["300px", "200px"], "wired": 2}
