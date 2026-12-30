# SPDX-License-Identifier: AGPL-3.0-only
"""The REST API (docs/rest-api.md; roadmap 0.2 item 9, the user Dec 29: one route per tool first):
on the server `--http` starts, each MCP tool at POST /v1/tools/{tool} with its arguments as the
JSON body and its answer as the body back; GET /v1/openapi.json describes the tools the token may
call, from the same list tools/list gives. The same bearer tokens, rights and rate as /mcp."""

from __future__ import annotations

import http.client
import json

from test_http import Http, folder_with_tokens
from test_rights import SALES, cli
from test_rust_engine import binary  # noqa: F401 (a fixture)


def rest(s, method, path, body=None, token=None, raw=None, headers=None):
    c = http.client.HTTPConnection(s.host, s.port, timeout=30)
    h = {"Content-Type": "application/json", **(headers or {})}
    if token:
        h["Authorization"] = f"Bearer {token}"
    data = raw if raw is not None else (json.dumps(body) if body is not None else None)
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    out = r.read()
    c.close()
    return r.status, json.loads(out) if out else None


def test_tools_over_rest(binary, tmp_path):  # noqa: F811
    folder, tokens = folder_with_tokens(binary, tmp_path / "models")
    cli(binary, folder, "principal", "viewer", "--role", "viewers")
    cli(binary, folder, "grant", "viewers", "A", "read")
    tokens["viewer"] = cli(binary, folder, "token", "create", "--principal", "viewer")["token"]
    s = Http(binary, folder)
    fc, boss = tokens["fc"], tokens["boss"]
    try:
        # the token on every request; the methods each path answers
        assert rest(s, "POST", "/v1/tools/describe_model", {"model": "A"})[0] == 401
        assert rest(s, "GET", "/v1/openapi.json")[0] == 401
        assert rest(s, "GET", "/v1/tools/describe_model", token=fc)[0] == 405
        assert rest(s, "POST", "/v1/openapi.json", {}, token=fc)[0] == 405
        assert rest(s, "POST", "/v1/nothing", {}, token=fc)[0] == 404
        assert rest(s, "POST", "/elsewhere", {}, token=fc)[0] == 404

        # the description: every tool the token may call, the access tools only for a server admin
        status, spec = rest(s, "GET", "/v1/openapi.json", token=fc)
        assert status == 200 and spec["openapi"].startswith("3.1")
        mine = {p.split("/")[-1] for p in spec["paths"] if p.startswith("/v1/tools/")}
        assert {"describe_model", "read_cells", "write_cells", "create_sandbox", "commit_sandbox"} <= mine
        assert "create_token" not in mine and "create_token" in {p.split("/")[-1] for p in rest(s, "GET", "/v1/openapi.json", token=boss)[1]["paths"]}
        op = spec["paths"]["/v1/tools/read_cells"]["post"]
        assert op["operationId"] == "read_cells" and "cells" in op["requestBody"]["content"]["application/json"]["schema"]["properties"]
        # it lists the same tools tools/list gives over MCP
        listed = s.request("POST", {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                                                    "clientInfo": {"name": "t", "version": "1"}}}, fc)
        sid = listed[1]["mcp-session-id"]
        names = {t["name"] for t in s.request("POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, fc, sid)[2]["result"]["tools"]}
        assert names == mine

        # the same answer as the MCP tool
        status, body = rest(s, "POST", "/v1/tools/describe_model", {"model": "A"}, token=fc)
        mcp = s.session(fc)
        same, _ = mcp("describe_model", model="A")
        assert status == 200 and body["cubes"] == same["cubes"] and body["context"] == same["context"]

        # a sandbox opened in one request is the token's in the next
        status, sb = rest(s, "POST", "/v1/tools/create_sandbox", {"model": "A", "name": "rest"}, token=fc)
        assert status == 200, sb
        status, w = rest(s, "POST", "/v1/tools/write_cells", {"model": "A", "sandbox": sb["sandbox"], "cube": "Sales",
                                                              "cells": [{"cell": SALES, "value": "42"}]}, token=fc)
        assert status == 200, w
        status, done = rest(s, "POST", "/v1/tools/commit_sandbox", {"model": "A", "sandbox": sb["sandbox"]}, token=fc)
        assert status == 200 and done["version"] == 1, done
        status, read = rest(s, "POST", "/v1/tools/read_cells", {"model": "A", "cube": "Sales", "cells": [SALES]}, token=fc)
        assert status == 200 and float(read["cells"][0]["value"]) == 42, read

        # refusals: the tool's own error body, with a status for it
        status, bad = rest(s, "POST", "/v1/tools/read_cells", {"model": "A", "cube": "Sales", "cells": [{**SALES, "Month": "Jnu"}]}, token=fc)
        assert status == 400 and bad["error"] and "Jnu" in bad["problem"] and bad["valid_options"], bad
        # a model the token cannot read is unknown to it (as over MCP); a write with read only, 403
        status, hidden = rest(s, "POST", "/v1/tools/create_sandbox", {"model": "B"}, token=fc)
        assert status == 400 and "no model 'B'" in hidden["problem"], hidden
        status, denied = rest(s, "POST", "/v1/tools/create_sandbox", {"model": "A"}, token=tokens["viewer"])
        assert status == 403 and denied["error"] == "AccessDenied", (status, denied)
        status, unknown = rest(s, "POST", "/v1/tools/no_such_tool", {}, token=fc)
        assert status == 404 and "no_such_tool" in unknown["problem"], unknown
        assert rest(s, "POST", "/v1/tools/describe_model", raw="[1]", token=fc)[0] == 400
        assert rest(s, "POST", "/v1/tools/describe_model", raw="{not json", token=fc)[0] == 400
        assert rest(s, "POST", "/v1/tools/describe_model", raw="{}", token=fc, headers={"Content-Type": "text/plain"})[0] == 415
        # an empty body is no arguments
        status, info = rest(s, "POST", "/v1/tools/describe_model", raw="", token=fc)
        assert status == 200 and [m["name"] for m in info["models"]] == ["A"], info
        # no token in the log
        assert fc not in s.log_text() and boss not in s.log_text()
    finally:
        s.close()
