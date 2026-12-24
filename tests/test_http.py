# SPDX-License-Identifier: AGPL-3.0-only
"""Milestone 10 step 4, MCP over HTTP (docs/identity-and-access.md): `niisa serve FOLDER --models
--http ADDR:PORT`. A bearer token on every request (a bare 401 without one), sessions by
Mcp-Session-Id used only with the token that started them, the principal from the token alone,
Origin refused unless allowed, a rate per token, TLS from certificate files, no start without
an access store with an admin or off 127.0.0.1 without TLS, and no token in the log."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from test_rights import SALES, cli, model_folder
from test_rust_engine import binary  # noqa: F401 (a fixture)

INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "http-test", "version": "1"}}


class Http:
    """A server answering MCP over HTTP on a free port of 127.0.0.1."""

    def __init__(self, exe, folder, *extra, tls=None):
        self.dir = Path(tempfile.mkdtemp(prefix="niisa"))
        self.logs = self.dir / "logs"
        args = [str(exe), "serve", str(folder), "--models", "--memory-only", "--http", "127.0.0.1:0",
                "--http-url-file", str(self.dir / "url"), "--log-dir", str(self.logs), "--log-level", "debug", *extra]
        if tls:
            args += ["--tls-cert", str(tls[0]), "--tls-key", str(tls[1])]
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        until = time.time() + 60
        while not (self.dir / "url").exists() or not (self.dir / "url").read_text().strip():
            assert self.proc.poll() is None, self.proc.stderr.read()
            assert time.time() < until
            time.sleep(0.05)
        self.url = (self.dir / "url").read_text().strip()
        host, port = self.url.split("://")[1].split("/")[0].split(":")
        self.context = ssl.create_default_context(cafile=str(tls[0])) if tls else None
        self.host, self.port = host, int(port)

    def request(self, method, body=None, token=None, session=None, headers=None):
        c = (http.client.HTTPSConnection(self.host, self.port, context=self.context, timeout=30) if self.context
             else http.client.HTTPConnection(self.host, self.port, timeout=30))
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        if session:
            h["Mcp-Session-Id"] = session
        c.request(method, "/mcp", body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), json.loads(data) if data else None

    def session(self, token, meta=None):
        n = [0]
        status, h, answer = self.request("POST", {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                                  "params": {**INIT, **({"_meta": meta} if meta else {})}}, token)
        assert status == 200 and answer["result"]["serverInfo"], (status, answer)
        sid = h["mcp-session-id"]
        assert self.request("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"}, token, sid)[0] == 202

        def call(tool, **args):
            n[0] += 1
            status, _, r = self.request("POST", {"jsonrpc": "2.0", "id": n[0], "method": "tools/call",
                                                 "params": {"name": tool, "arguments": args}}, token, sid)
            assert status == 200, (status, r)
            return json.loads(r["result"]["content"][0]["text"]), r["result"]["isError"]
        call.sid = sid
        return call

    def log_text(self):
        return "".join(p.read_text() for p in self.logs.rglob("*") if p.is_file())

    def close(self):
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


def folder_with_tokens(exe, root):
    folder = model_folder(exe, root)
    cli(exe, folder, "principal", "boss", "--role", "server-admin")
    cli(exe, folder, "principal", "fc", "--role", "forecasters")
    cli(exe, folder, "grant", "forecasters", "A", "write")
    tokens = {p: cli(exe, folder, "token", "create", "--principal", p)["token"] for p in ("boss", "fc")}
    return folder, tokens


def test_http_does_not_start_without_an_admin_or_off_this_machine_without_tls(binary, tmp_path):  # noqa: F811
    bare = model_folder(binary, tmp_path / "bare")

    def start(folder, addr, *extra):
        r = subprocess.run([str(binary), "serve", str(folder), "--models", "--memory-only", "--http", addr, *extra],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stderr
    code, err = start(bare, "127.0.0.1:0")
    assert code != 0 and "access store" in err
    folder, _ = folder_with_tokens(binary, tmp_path / "models")
    code, err = start(folder, "0.0.0.0:0")
    assert code != 0 and "TLS" in err
    code, err = start(folder, "localhost")
    assert code != 0 and "ADDR:PORT" in err
    code, err = start(folder, "127.0.0.1:0", "--tls-cert", str(tmp_path / "none.pem"))
    assert code != 0 and "go together" in err


def test_an_agent_over_http(binary, tmp_path):  # noqa: F811
    folder, tokens = folder_with_tokens(binary, tmp_path / "models")
    s = Http(binary, folder)
    try:
        hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT}
        status, h, body = s.request("POST", hello)
        assert status == 401 and h["www-authenticate"].startswith("Bearer") and body == {"error": "Unauthorized."}
        assert s.request("POST", hello, "niisa_pat_" + "0" * 64)[0] == 401
        # a body is read only once the token is good: a claimed 60 MB body without one is refused at once
        import socket
        with socket.create_connection((s.host, s.port), timeout=10) as raw:
            raw.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 60000000\r\n\r\n")
            assert raw.recv(64).startswith(b"HTTP/1.1 401")
        with socket.create_connection((s.host, s.port), timeout=10) as raw:
            raw.sendall(b"POST /mcp HTTP/1.1\r\nContent-Length: 2\r\nContent-Length: 40\r\n\r\n{}")
            assert raw.recv(64).startswith(b"HTTP/1.1 400")
        assert s.request("GET", None, tokens["fc"])[0] == 405
        assert s.request("POST", hello, tokens["fc"], headers={"Origin": "https://evil.example"})[0] == 403
        assert s.request("POST", hello, tokens["fc"], headers={"Content-Type": "text/plain"})[0] == 415
        status, _, body = s.request("POST", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, tokens["fc"])
        assert status == 400 and "Mcp-Session-Id" in body["error"]
        assert s.request("POST", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, tokens["fc"], "nope")[0] == 404

        # the principal is the token's, whatever initialize's _meta says
        fc = s.session(tokens["fc"], meta={"niisa/principal": "boss"})
        a, err = fc("describe_model")
        assert not err and [m["name"] for m in a["models"]] == ["A"]
        a, err = fc("write_cells", model="A", cube="Sales", cells=[{"cell": SALES, "value": "5"}])
        assert not err, a
        a, err = fc("read_cells", model="B", cube="Sales", cells=[SALES])
        assert err and a["problem"] == "There is no model 'B'."
        commit = fc("activity", model="A")[0]["commits"][0]["about"]["by"]
        assert (commit["principal"], commit["kind"], commit["client"]) == ("fc", "http", "http-test") and commit["token"]
        # a session is used only with its own token
        _, _, body = s.request("POST", {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}, tokens["boss"], fc.sid)
        assert body == {"error": "There is no such session: initialize again."}
        boss = s.session(tokens["boss"])
        tools = s.request("POST", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, tokens["boss"], boss.sid)[2]["result"]["tools"]
        assert "create_token" in {t["name"] for t in tools}
        assert [m["name"] for m in boss("describe_model")[0]["models"]] == ["A", "B"]
        # a batch of JSON-RPC messages is refused; one message per request
        assert s.request("POST", [hello], tokens["fc"], fc.sid)[0] == 400
        # ended, then gone
        assert s.request("DELETE", None, tokens["fc"], fc.sid)[0] == 200
        assert s.request("POST", {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, tokens["fc"], fc.sid)[0] == 404
        # revoked: refused at the door
        fc2 = s.session(tokens["fc"])
        listed = cli(binary, folder, "token", "list")["tokens"]
        cli(binary, folder, "token", "revoke", next(t["id"] for t in listed if t["principal"] == "fc"))
        assert s.request("POST", {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, tokens["fc"], fc2.sid)[0] == 401
        # nothing in the log could be used to call
        log = s.log_text()
        assert "http_refused" in log and tokens["fc"] not in log and tokens["boss"] not in log and "Bearer niisa" not in log
    finally:
        s.close()


def test_a_token_has_so_many_requests_a_minute(binary, tmp_path):  # noqa: F811
    folder, tokens = folder_with_tokens(binary, tmp_path / "models")
    s = Http(binary, folder, "--http-rate", "4")
    try:
        call = s.session(tokens["fc"])  # two requests: initialize and initialized
        call("describe_model")
        call("describe_model")
        status, h, _ = s.request("POST", {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}, tokens["fc"], call.sid)
        assert status == 429 and h["retry-after"] == "1"
        # another token has its own
        s.session(tokens["boss"])
    finally:
        s.close()


def test_tls_from_certificate_files(binary, tmp_path):  # noqa: F811
    if not shutil.which("openssl"):
        pytest.skip("openssl not installed")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    conf = tmp_path / "san.cnf"
    conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=127.0.0.1\n"
                    "[ext]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=CA:TRUE\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", str(key), "-out", str(cert),
                    "-config", str(conf)], check=True, capture_output=True)
    folder, tokens = folder_with_tokens(binary, tmp_path / "models")
    s = Http(binary, folder, tls=(cert, key))
    try:
        assert s.url.startswith("https://")
        call = s.session(tokens["fc"])
        assert [m["name"] for m in call("describe_model")[0]["models"]] == ["A"]
        # plain HTTP to the TLS port gets no answer
        c = http.client.HTTPConnection(s.host, s.port, timeout=10)
        with pytest.raises((http.client.HTTPException, ConnectionError, OSError)):
            c.request("POST", "/mcp", body="{}", headers={"Authorization": f"Bearer {tokens['fc']}"})
            c.getresponse().read()
    finally:
        s.close()
    bad = subprocess.run([str(binary), "serve", str(folder), "--models", "--memory-only", "--http", "127.0.0.1:0",
                          "--tls-cert", str(key), "--tls-key", str(key)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert bad.returncode != 0 and "--tls-cert" in bad.stderr
