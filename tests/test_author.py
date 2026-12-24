# SPDX-License-Identifier: AGPL-3.0-only
"""Milestone 10 step 1, the author (docs/identity-and-access.md): every commit records the
principal its session acted for. `niisa serve --principal NAME` names the stdio session's (and
the Explorer's), by default the operating-system user; a socket session acts for the user at the
other end of the socket, or for the name `niisa connect --principal` gave. Activity shows it and
filters by it, the engine view lists it, and it survives a restart."""

from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from test_activity import TOKEN, Server, compiled, sales
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_ui_4c import post


def principals(rows):
    return [c["about"]["by"].get("principal") for c in rows["commits"]]


def test_the_stdio_session_acts_for_the_servers_principal(binary, tmp_path):  # noqa: F811
    engine = compiled(binary, tmp_path)
    s = Server(binary, engine, tmp_path / "a.err", durable=True, extra=["--principal", "forecast-lead"])
    s.tool("write_cells", cube="Sales", cells=sales(3, "1"))
    s.tool("create_sandbox", name="q3")
    s.tool("write_cells", sandbox="q3", cube="Sales", cells=sales(3, "2"))
    s.tool("commit_sandbox", sandbox="q3")
    rows = s.ui("activity", model="act")
    assert principals(rows) == ["forecast-lead"] * 2, rows
    assert [c["about"]["by"]["kind"] for c in rows["commits"]] == ["stdio", "stdio"]
    assert len(s.ui("activity", model="act", by="FORECAST")["commits"]) == 2
    assert s.ui("activity", model="act", by="someone-else")["commits"] == []
    s.close()
    # the record is in the log: another principal after a restart does not change it
    s = Server(binary, engine, tmp_path / "b.err", durable=True)
    s.tool("write_cells", cube="Plan", cells=[{"cell": {"Product": "P01", "Measure": "Units"}, "value": "5"}])
    rows = s.ui("activity", model="act")
    assert principals(rows) == [getpass.getuser()] + ["forecast-lead"] * 2
    s.close()


class Sock:
    """`niisa serve --socket` with the Explorer, and `niisa connect` clients."""

    def __init__(self, binary, engine):
        self.binary, self.dir = binary, Path(tempfile.mkdtemp(prefix="niisa"))
        self.sock = self.dir / "s.sock"
        self.proc = subprocess.Popen([str(binary), "serve", str(engine), "--memory-only", "--socket", str(self.sock), "--ui", "0",
                                      "--ui-url-file", str(self.dir / "url")], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env={**os.environ, "NIISA_UI_TOKEN": TOKEN})
        until = time.time() + 20
        while not (self.dir / "url").exists() or not (self.dir / "url").read_text().strip():
            assert time.time() < until
            time.sleep(0.05)
        self.base, self.token = (self.dir / "url").read_text().strip().split("/?token=")
        self.clients = []

    def client(self, name, principal=None):
        c = subprocess.Popen([str(self.binary), "connect", str(self.sock), "--wait", "20"] + (["--principal", principal] if principal else []),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.clients.append(c)
        n = [0]

        def rpc(method, params):
            n[0] += 1
            c.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params}) + "\n")
            c.stdin.flush()
            r = json.loads(c.stdout.readline())
            assert "result" in r, r
            return r["result"]

        rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": name, "version": "1"}})
        return lambda tool, **a: json.loads(rpc("tools/call", {"name": tool, "arguments": a})["content"][0]["text"])

    def ui(self, tool, **args):
        status, r = post(self.base, {"tool": tool, "arguments": args}, self.token)
        assert status == 200 and r["ok"], r
        return r["result"]

    def stop(self):
        for c in self.clients:
            c.kill()
            c.wait()
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


def test_a_socket_session_acts_for_its_peer_or_the_name_connect_gives(binary, tmp_path):  # noqa: F811
    s = Sock(binary, compiled(binary, tmp_path))
    try:
        named = s.client("drone-au", principal="drone-au@forecast")
        plain = s.client("planner")
        named("write_cells", cube="Sales", cells=sales(2, "1"))
        plain("write_cells", cube="Sales", cells=sales(2, "3"))
        rows = s.ui("activity", model="act")
        assert principals(rows) == [getpass.getuser(), "drone-au@forecast"], rows
        assert [c["about"]["by"]["client"] for c in rows["commits"]] == ["planner", "drone-au"]
        shown = {x["client"]: x["principal"] for x in s.ui("engine_info")["sessions"]["shown"]}
        assert shown == {"drone-au": "drone-au@forecast", "planner": getpass.getuser()}, shown
    finally:
        s.stop()


def test_a_name_niisa_does_not_take_is_refused(binary, tmp_path):  # noqa: F811
    engine = compiled(binary, tmp_path)
    for args in (["serve", str(engine), "--memory-only", "--principal", "two words"],
                 ["connect", str(tmp_path / "none.sock"), "--principal", "x" * 65]):
        r = subprocess.run([str(binary), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        assert r.returncode != 0 and "Principal '" in r.stderr and "1 to 64" in r.stderr, (args, r.stderr)
