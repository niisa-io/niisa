# SPDX-License-Identifier: AGPL-3.0-only
"""Writes prepare beside readers (docs/concurrency.md, step B), on a models folder served on a
socket: a link fill reads its source with readers still answered, and takes the hub alone only
to write the link's cells. Each fill reads as a step of its own after the write that caused it."""

from __future__ import annotations

import subprocess
import threading
import time

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import fte, folder, wages
from test_rust_socket import Client, stop

import os
import tempfile
from pathlib import Path


def gearshop_wages(c):
    tool, args = wages()
    return [x["value"] for x in c.call(tool, args)["cells"]]


def hr_fte(c):
    return c.call("read_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E1", "CC1", "")["cell"]]})["cells"][0]["value"]


def test_reads_go_on_while_a_link_fills(binary, tmp_path):  # noqa: F811
    root, _ = folder(tmp_path)
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    server = subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "NIISA_TEST_SLOW_FILL": "1", "NIISA_CALL_THREADS": "4"})
    try:
        writer, reader = Client(binary, sock, wait=60), Client(binary, sock, wait=60)
        before = gearshop_wages(reader)
        done = {}

        def write():
            done["w"] = writer.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E1", "CC1", "3")]})

        th = threading.Thread(target=write)
        th.start()
        time.sleep(0.5)  # HR is committed; Gearshop's link is reading it (1.5 s)
        t = time.monotonic()
        assert hr_fte(reader) == "3.00"  # the write is published
        assert gearshop_wages(reader) == before  # its fill is not yet
        took = time.monotonic() - t
        assert took < 0.8, f"reads during a link fill took {took:.2f} s: they waited for it"
        th.join(30)
        assert done["w"]["committed_version"] == 1
        after = gearshop_wages(reader)
        assert after != before  # the fill is in once the write has answered
        writer.close()
        reader.close()
    finally:
        stop(server)


def test_an_empty_commit_does_not_fill_links_again(binary, tmp_path):  # noqa: F811
    """A sandbox commit that changed nothing leaves every link's source as it was, so no link is
    filled again (Nov 29: a 0-cell commit refilled Sales by CC for 25 s at full size). A commit that
    changes a cell still fills, and the link follows it."""
    root, _ = folder(tmp_path)
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    server = subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "NIISA_TEST_SLOW_FILL": "1"})
    try:
        c = Client(binary, sock, wait=60)
        before = gearshop_wages(c)

        def commit(cells):
            sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
            if cells:
                c.call("write_cells", {"model": "HR", "sandbox": sb, "cube": "Payroll", "cells": cells})
            t = time.monotonic()
            r = c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
            return r, time.monotonic() - t

        r, took = commit([])
        assert took < 1.0, f"an empty commit took {took:.2f} s: the links were filled again"
        assert gearshop_wages(c) == before
        r, took = commit([fte("Budget", "Jul-26", "E1", "CC1", "3")])
        assert took >= 1.4, f"a real commit took {took:.2f} s: its link was not filled"
        assert gearshop_wages(c) != before
        after = gearshop_wages(c)
        r, took = commit([])
        assert took < 1.0 and gearshop_wages(c) == after
        c.close()
    finally:
        stop(server)


def checkpoint_server(binary, root, sock, mode):
    env = {**os.environ, "NIISA_TEST_SLOW_CHECKPOINT": "1", "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CALL_THREADS": "4",
           **({"NIISA_CHECKPOINT_INLINE": "1"} if mode == "inline" else {}),
           **({"NIISA_CHECKPOINT_BEFORE_ANSWER": "1"} if mode == "before" else {})}
    return subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)


def log_emptied(root, within=0.0):
    deadline = time.monotonic() + within
    while True:
        logs = list(root.glob("hr/**/commits.log"))
        if logs and all(f.stat().st_size == 0 for f in logs):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@pytest.mark.parametrize("mode", ["after", "before", "inline"], ids=["after-answer", "before-answer", "inline"])
def test_reads_go_on_while_a_checkpoint_is_written(binary, tmp_path, mode):  # noqa: F811
    """A commit making a checkpoint due writes it after the call, with readers let in (Dec 4), and
    after its answer is sent (Dec 8: a committing agent waited 6.7 to 16.4 s for it at full size).
    NIISA_CHECKPOINT_BEFORE_ANSWER=1 writes it before the answer; NIISA_CHECKPOINT_INLINE=1 (the
    old way, inside the commit) also holds readers out: the test tells the three apart. The
    checkpoint is 1.5 s long here (NIISA_TEST_SLOW_CHECKPOINT)."""
    root, _ = folder(tmp_path)
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    server = checkpoint_server(binary, root, sock, mode)
    try:
        writer, reader = Client(binary, sock, wait=60), Client(binary, sock, wait=60)
        assert hr_fte(reader) != "4.00"
        done = {}

        def write():
            t = time.monotonic()
            done["w"] = writer.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E1", "CC1", "4")]})
            done["took"], done["emptied"] = time.monotonic() - t, log_emptied(root)

        th = threading.Thread(target=write)
        th.start()
        time.sleep(0.5)  # committed; the checkpoint is being written (1.5 s)
        t = time.monotonic()
        value = hr_fte(reader)
        took = time.monotonic() - t
        if mode == "inline":
            assert took > 0.6, f"NIISA_CHECKPOINT_INLINE=1: a read took {took:.2f} s, so it did not wait for the checkpoint"
        else:
            assert value == "4.00"  # the commit is published before its checkpoint
            assert took < 0.8, f"a read during a checkpoint took {took:.2f} s: it waited for it"
        th.join(30)
        assert done["w"]["committed_version"] == 1
        if mode == "after":
            assert done["took"] < 1.2, f"the commit answered after {done['took']:.2f} s: it waited for its checkpoint"
            assert log_emptied(root, within=10), "the checkpoint was never written"
            # The next write waits for the checkpoint, as before: writers stay held out.
            r = writer.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E1", "CC1", "5")]})
            assert r["committed_version"] == 2
        else:
            assert done["took"] >= 1.4, f"the commit answered after {done['took']:.2f} s, before its checkpoint"
            assert done["emptied"], "the checkpoint had not emptied the log when the commit answered"
        writer.close()
        reader.close()
    finally:
        stop(server)

    # The checkpoint stands on its own: a fresh server reads the committed value from it.
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    server = checkpoint_server(binary, root, sock, mode)
    try:
        c = Client(binary, sock, wait=60)
        assert hr_fte(c) == ("5.00" if mode == "after" else "4.00")
        c.close()
    finally:
        stop(server)
