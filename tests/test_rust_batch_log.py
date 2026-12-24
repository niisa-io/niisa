# SPDX-License-Identifier: AGPL-3.0-only
"""A batch stopped by a refused call logs which call it was and why (Nov 29: Claude Desktop
showed a batch as failed, and the server log could not say which of its calls)."""

from __future__ import annotations

import json
import subprocess

from test_rules_4b2c import model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)


def test_a_refused_batch_call_is_logged_with_its_reason(binary, tmp_path):  # noqa: F811
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    calls = [{"tool": "create_sandbox", "arguments": {"name": "s"}},
             {"tool": "write_cells", "arguments": {"sandbox": "s", "cube": "Nope", "cells": []}},
             {"tool": "commit_sandbox", "arguments": {"sandbox": "s"}}]
    msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "batch", "arguments": {"calls": calls}}})
    out = subprocess.run([str(binary), "serve", str(path / "engine"), "--memory-only", "--log-dir", str(tmp_path / "logs")],
                         input=msg + "\n", capture_output=True, text=True, timeout=60).stdout
    answer = json.loads(json.loads(out.splitlines()[-1])["result"]["content"][0]["text"])
    assert answer["completed"] == 1 and answer["not_run"] == 1
    events = [json.loads(line) for line in (tmp_path / "logs" / "niisa.log").read_text().splitlines()]
    refused = [e for e in events if e["kind"] == "refused" and e["tool"] == "batch"]
    assert len(refused) == 1, events
    assert refused[0]["problem"].startswith("call 2 of 3 (write_cells): ") and "Nope" in refused[0]["problem"]
