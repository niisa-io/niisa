# SPDX-License-Identifier: AGPL-3.0-only
"""Checkpoints give way to writes (the user, Dec 29; engine/src/checkpointer.rs): a checkpoint a
commit made due waits for a quiet moment, and a write that comes while it runs goes first, the
checkpoint made again later; once the log is four times its checkpoint size it no longer gives
way. Nothing is lost at any point: a kill afterwards comes back with every commit."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_logging import CELL, Server, engine, events, kinds

QUIET = {"NIISA_CHECKPOINT_QUIET_MS": "300", "NIISA_LOG_LEVEL": "debug"}


def write(s, value):
    t = time.time()
    r = s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": value}])
    assert r.get("error") is None, r
    return time.time() - t


def value(binary, d):
    s = Server(binary, d)
    v = float(s.call("read_cells", cube="Finance", cells=[CELL])["cells"][0]["value"])
    s.close()
    return v


def commit_bytes(binary, tmp_path):
    """The size of one write's commit record, so a threshold can make one commit due and two not overdue."""
    d = engine(tmp_path / "size")
    s = Server(binary, d, env={"NIISA_CHECKPOINT_BYTES": str(10**9)})
    before = (d / "commits.log").stat().st_size if (d / "commits.log").exists() else 0
    write(s, 1)
    size = (d / "commits.log").stat().st_size - before
    s.kill()
    return size


def test_back_to_back_writes_go_first(binary, tmp_path):  # noqa: F811
    d = engine(tmp_path)
    s = Server(binary, d, env={**QUIET, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_QUIET_MS": "1500"})
    for v in range(1, 6):
        write(s, v)
    time.sleep(2.5)  # quiet: now it is made, once, for all five
    s.kill()
    cps = [e for e in events(d / "logs") if e["kind"] == "checkpoint"]
    assert len(cps) == 1 and cps[0]["commits_folded"] == 5, kinds(events(d / "logs"))
    assert value(binary, d) == 5


def test_a_write_during_a_checkpoint_goes_first(binary, tmp_path):  # noqa: F811
    t = int(commit_bytes(binary, tmp_path) * 0.8)  # one commit due; two not yet four times it
    d = engine(tmp_path)
    s = Server(binary, d, env={**QUIET, "NIISA_CHECKPOINT_BYTES": str(t), "NIISA_TEST_SLOW_CHECKPOINT": "1"})
    write(s, 7)
    time.sleep(0.6)  # quiet: the checkpoint has started, and takes 1.5 s
    took = write(s, 8)
    assert took < 0.6, f"the write waited {took:.2f} s for the checkpoint"
    time.sleep(2.5)  # quiet again: made, with both commits
    s.kill()
    evs = events(d / "logs")
    assert "checkpoint_gave_way" in kinds(evs), kinds(evs)
    cps = [e for e in evs if e["kind"] == "checkpoint"]
    assert len(cps) == 1 and cps[0]["version"] == 2, cps
    assert value(binary, d) == 8


def test_an_overdue_checkpoint_does_not_give_way(binary, tmp_path):  # noqa: F811
    d = engine(tmp_path)
    s = Server(binary, d, env={**QUIET, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_TEST_SLOW_CHECKPOINT": "1"})
    write(s, 7)
    time.sleep(0.6)
    took = write(s, 8)
    assert took > 0.7, f"the write took {took:.2f} s: the overdue checkpoint gave way"
    s.close()
    assert "checkpoint_gave_way" not in kinds(events(d / "logs"))
    assert value(binary, d) == 8


def test_a_kill_while_it_gives_way_loses_nothing(binary, tmp_path):  # noqa: F811
    t = int(commit_bytes(binary, tmp_path) * 0.8)
    d = engine(tmp_path)
    s = Server(binary, d, env={**QUIET, "NIISA_CHECKPOINT_BYTES": str(t), "NIISA_TEST_SLOW_CHECKPOINT": "1"})
    write(s, 7)
    time.sleep(0.6)
    write(s, 9)  # the checkpoint gives way; killed before it is made again
    s.kill()
    assert "checkpoint" not in kinds(events(d / "logs"))
    assert value(binary, d) == 9


def test_the_shared_server_gives_way_too(binary, tmp_path):  # noqa: F811
    t = int(commit_bytes(binary, tmp_path) * 0.8)
    d = engine(tmp_path)
    short = Path(tempfile.mkdtemp(prefix="niisa"))  # a socket's path has at most 104 bytes on macOS
    sock = short / "s.sock"
    env = {k: v for k, v in os.environ.items() if not k.startswith("NIISA_")}
    env.update({**QUIET, "NIISA_CHECKPOINT_BYTES": str(t), "NIISA_TEST_SLOW_CHECKPOINT": "1"})
    proc = subprocess.Popen([str(binary), "serve", str(d), "--socket", str(sock)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=env)
    client = subprocess.Popen([str(binary), "connect", str(sock), "--wait", "30"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True)
    n = [0]

    def put(v):
        n[0] += 1
        msg = {"jsonrpc": "2.0", "id": n[0], "method": "tools/call",
               "params": {"name": "write_cells", "arguments": {"cube": "Finance", "cells": [{"cell": CELL, "value": v}]}}}
        start = time.time()
        client.stdin.write(json.dumps(msg) + "\n")
        client.stdin.flush()
        r = json.loads(client.stdout.readline())
        assert r["result"]["isError"] is False, r
        return time.time() - start

    try:
        put(7)
        time.sleep(0.6)
        took = put(8)
        assert took < 0.6, f"the write waited {took:.2f} s for the checkpoint"
        time.sleep(2.5)
    finally:
        client.kill()
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        shutil.rmtree(short, ignore_errors=True)
    evs = events(d / "logs")
    assert "checkpoint_gave_way" in kinds(evs), kinds(evs)
    assert [e["version"] for e in evs if e["kind"] == "checkpoint"] == [2]
    assert value(binary, d) == 8
