# SPDX-License-Identifier: AGPL-3.0-only
"""Milestone 10 step 2 in both engines (docs/identity-and-access.md, "Both engines"): rights
decide what an answer holds, so the reference (niisa_ref/access.py, mcp_server.py) and the Rust
server must refuse the same calls and leave the same things out. Several principals share one
server: Rust over its socket (niisa connect --principal), the reference as sessions over the same
models. Every answer is compared."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from test_rights import SALES, cli, model_folder
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import py_handle, same

PEOPLE = ("boss", "reader", "fc", "fc2", "stranger", "mgr")


class RustSessions:
    def __init__(self, exe, folder):
        self.exe, self.dir = exe, Path(tempfile.mkdtemp(prefix="niisa"))
        self.sock = self.dir / "s.sock"
        self.proc = subprocess.Popen([str(exe), "serve", str(folder), "--models", "--memory-only", "--socket", str(self.sock)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.clients = {}
        for p in PEOPLE:
            c = subprocess.Popen([str(exe), "connect", str(self.sock), "--wait", "30", "--principal", p],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.clients[p] = c
            self.handle(p, {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": p, "version": "1"}}})

    def handle(self, who, message):
        c = self.clients[who]
        c.stdin.write(json.dumps(message) + "\n")
        c.stdin.flush()
        return json.loads(c.stdout.readline())

    def close(self):
        for c in self.clients.values():
            c.kill()
            c.wait()
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


def reference_sessions(folder):
    models = {n: Api(*load_model_dir(folder / n)) for n in ("A", "B")}
    first = mcp_server.Server(models=models, folder=True, access_folder=str(folder), principal=PEOPLE[0])
    sessions = {PEOPLE[0]: first}
    for p in PEOPLE[1:]:
        s = mcp_server.Server(models=models, folder=True, access_folder=str(folder), principal=p)
        s.models, s.owners = first.models, first.owners  # one server's models and sandboxes
        sessions[p] = s
    return sessions


def test_both_engines_refuse_and_filter_alike(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin")
    cli(binary, folder, "principal", "reader", "--role", "readers")
    cli(binary, folder, "grant", "readers", "A", "read")
    for p in ("fc", "fc2"):
        cli(binary, folder, "principal", p, "--role", "forecasters")
    cli(binary, folder, "grant", "forecasters", "A", "read")
    cli(binary, folder, "grant", "forecasters", "A/Sales", "write")
    cli(binary, folder, "grant", "forecasters", "A/Plan", "none")
    cli(binary, folder, "principal", "mgr", "--role", "managers")
    cli(binary, folder, "grant", "managers", "A", "admin")
    plan = {"Product": "P00", "Measure": "Units"}
    price = {"Product": "P00", "Month": "Jan", "Measure": "Price"}
    calls = [
        ("reader", "describe_model", {}),
        ("reader", "describe_model", {"model": "B"}),
        ("reader", "describe_model", {"model": "A"}),
        ("reader", "read_cells", {"model": "A", "cube": "Sales", "cells": [SALES]}),
        ("reader", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": SALES, "value": "1"}]}),
        ("reader", "create_sandbox", {"model": "A"}),
        ("reader", "create_model", {"name": "C"}),
        ("reader", "export_model", {"model": "A"}),
        ("reader", "export", {"model": "A", "what": "cube", "name": "Sales", "file": "x.csv"}),
        ("reader", "batch", {"model": "A", "calls": [{"tool": "read_cells", "arguments": {"cube": "Sales", "cells": [SALES]}},
                                                     {"tool": "write_cells", "arguments": {"cube": "Sales", "cells": [{"cell": SALES, "value": "1"}]}}]}),
        ("stranger", "guide", {}),
        ("stranger", "guide", {"topic": "swarm"}),
        ("reader", "guide", {"topic": "nope"}),
        ("fc", "batch", {"model": "A", "calls": [{"tool": "guide", "arguments": {}}]}),
        ("stranger", "describe_model", {}),
        ("stranger", "read_cells", {"model": "A", "cube": "Sales", "cells": [SALES]}),
        ("fc", "describe_model", {"model": "A"}),
        ("fc", "read_cells", {"model": "A", "cube": "Plan", "cells": [plan]}),
        ("fc", "create_sandbox", {"model": "A", "name": "f1"}),
        ("fc", "write_cells", {"model": "A", "sandbox": "f1", "cube": "Sales", "cells": [{"cell": SALES, "value": "5"}]}),
        ("fc", "write_cells", {"model": "A", "sandbox": "f1", "cube": "Plan", "cells": [{"cell": plan, "value": "5"}]}),
        ("fc2", "write_cells", {"model": "A", "sandbox": "f1", "cube": "Sales", "cells": [{"cell": SALES, "value": "6"}]}),
        ("fc2", "diff_sandbox", {"model": "A", "sandbox": "f1"}),
        ("fc2", "describe_model", {"model": "A"}),
        ("fc", "describe_model", {"model": "A"}),
        ("fc", "save_rule", {"model": "A", "sandbox": "f1", "cube": "Sales", "rule": "rule p for leaves: [Price] = 1"}),
        ("fc", "create_sandbox", {"model": "A", "revert_version": 0}),
        ("fc", "commit_sandbox", {"model": "A", "sandbox": "f1"}),
        ("boss", "write_cells", {"model": "A", "cube": "Plan", "cells": [{"cell": plan, "value": "3"}]}),
        ("boss", "create_sandbox", {"model": "A", "name": "r"}),
        ("boss", "save_rule", {"model": "A", "sandbox": "r", "cube": "Sales", "rule": "rule p for leaves: [Price] = Plan![Measure:Units]"}),
        ("boss", "commit_sandbox", {"model": "A", "sandbox": "r"}),
        ("boss", "explain_cell", {"model": "A", "cube": "Sales", "cell": price}),
        ("fc", "explain_cell", {"model": "A", "cube": "Sales", "cell": price}),
        ("reader", "explain_cell", {"model": "A", "cube": "Sales", "cell": price}),
        ("fc", "create_sandbox", {"model": "A", "name": "f2"}),
        ("fc", "write_cells", {"model": "A", "sandbox": "f2", "cube": "Sales", "cells": [{"cell": SALES, "value": "9"}]}),
        ("boss", "discard_sandbox", {"model": "A", "sandbox": "f2"}),
        # a model admin reviews and commits a worker's sandbox, but does not write into it
        ("fc", "create_sandbox", {"model": "A", "name": "f3"}),
        ("fc", "write_cells", {"model": "A", "sandbox": "f3", "cube": "Sales", "cells": [{"cell": SALES, "value": "11"}]}),
        ("mgr", "describe_model", {"model": "A"}),
        ("mgr", "diff_sandbox", {"model": "A", "sandbox": "f3"}),
        ("mgr", "read_cells", {"model": "A", "sandbox": "f3", "cube": "Sales", "cells": [SALES]}),
        ("mgr", "write_cells", {"model": "A", "sandbox": "f3", "cube": "Sales", "cells": [{"cell": SALES, "value": "12"}]}),
        ("fc2", "commit_sandbox", {"model": "A", "sandbox": "f3"}),
        ("mgr", "commit_sandbox", {"model": "A", "sandbox": "f3"}),
        ("mgr", "read_cells", {"model": "A", "cube": "Sales", "cells": [SALES]}),
        ("boss", "describe_model", {}),
        ("boss", "copy_to_model", {"model": "A", "to_model": "B", "dimension": "Month"}),
        ("fc", "copy_to_model", {"model": "A", "to_model": "B", "dimension": "Month"}),
    ]
    py = reference_sessions(folder)
    rust = RustSessions(binary, folder)
    try:
        refused = 0
        for i, (who, tool, args) in enumerate(calls, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py[who], message), rust.handle(who, message)
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {tool} {json.dumps(args)}\n{exc}") from None
            refused += "AccessDenied" in expected["result"]["content"][0]["text"]
        assert refused >= 10, refused  # not a vacuous pass
    finally:
        rust.close()
