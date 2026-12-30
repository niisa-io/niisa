# SPDX-License-Identifier: AGPL-3.0-only
"""Restart from Niisa Explorer: the server runs its binary again with the same arguments (a newer
installed build takes over). Open sandboxes come back (durable sandboxes), so a restart is refused
only while one is open that would not. An agent's `niisa connect` session
reconnects by itself and carries on; the page's token stays valid."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.request

from test_rust_engine import binary  # noqa: F401 (a fixture)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post(base, token, tool, arguments=None):
    req = urllib.request.Request(base + "/call", data=json.dumps({"tool": tool, "arguments": arguments or {}}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Niisa-Token": token})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


class Session:
    """An agent's session through `niisa connect`, as Claude Desktop runs it."""

    def __init__(self, binary, sock):
        self.proc = subprocess.Popen([str(binary), "connect", str(sock), "--wait", "10"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        self.i = 0
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                   "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, self.proc.stderr.read()
        return json.loads(line)

    def call(self, tool, **args):
        self.i += 1
        r = self.send({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        assert r["id"] == self.i
        return json.loads(r["result"]["content"][0]["text"])

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


def test_restart_runs_the_binary_again_and_sessions_carry_on(binary, tmp_path, keep_none=False):  # noqa: F811
    folder = tmp_path / "models"
    subprocess.run([str(binary), "init", str(folder / "demo"), "--name", "Demo"], check=True, capture_output=True)
    import pathlib
    sock = pathlib.Path(f"/tmp/niisa-rt-{os.getpid()}.sock")  # a socket path must be short (about 104 bytes)
    url_file, port = tmp_path / "ui.url", free_port()
    env = {**os.environ, **({"NIISA_NO_SANDBOX_FILES": "1"} if keep_none else {})}
    server = subprocess.Popen([str(binary), "serve", str(folder), "--models", "--socket", str(sock), "--ui", str(port), "--ui-url-file", str(url_file)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        deadline = time.time() + 20
        while not (url_file.exists() and url_file.read_text().strip()) and time.time() < deadline:
            time.sleep(0.1)
        base, token = url_file.read_text().strip().split("/?token=")
        agent = Session(binary, sock)
        before = agent.call("describe_model", model="Demo")["context"]["base_version"]
        first = post(base, token, "server_info")
        assert first["details"]["pid"] == server.pid

        sb = agent.call("create_sandbox", model="Demo", name="open")["sandbox"]
        listed = post(base, token, "sandboxes")["result"]["sandboxes"]
        assert [(x["id"], x["restored"], x["lost_on_restart"]) for x in listed] == [(sb, None, keep_none)], listed
        if keep_none:
            # no sandbox files kept: the open sandbox would be lost, so the restart is refused
            refused = post(base, token, "restart")
            assert not refused["ok"] and "would not come back" in refused["result"]["problem"] and sb in refused["result"]["problem"], refused
            agent.call("discard_sandbox", model="Demo", sandbox=sb)
            agent.close()
            return

        r = post(base, token, "restart")
        assert r["ok"] and r["result"]["restarting"]
        deadline, info = time.time() + 30, None
        while time.time() < deadline:
            time.sleep(0.3)
            try:
                info = post(base, token, "server_info")  # the same token works after the restart
                if info["instance"] != first["instance"]:
                    break
            except OSError:
                pass
        # exec keeps the process id: the same process runs the binary afresh
        assert info is not None and info["instance"] != first["instance"]
        assert info["details"]["pid"] == server.pid and server.poll() is None
        # the agent's session carries on through the restart, on the same connection
        assert agent.call("describe_model", model="Demo")["context"]["base_version"] == before
        # the open sandbox came back, and the Explorer's list says so
        listed = post(base, token, "sandboxes")["result"]["sandboxes"]
        assert [x["id"] for x in listed] == [sb] and listed[0]["restored"]["refreshed_from"] is None and listed[0]["restored"]["at"] > 0, listed
        assert "error" not in agent.call("discard_sandbox", model="Demo", sandbox=sb)
        agent.close()
    finally:
        server.terminate()
        server.wait(timeout=15)
        sock.unlink(missing_ok=True)


def test_restart_is_refused_while_a_sandbox_would_not_come_back(binary, tmp_path):  # noqa: F811
    test_restart_runs_the_binary_again_and_sessions_carry_on(binary, tmp_path, keep_none=True)
