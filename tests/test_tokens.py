# SPDX-License-Identifier: AGPL-3.0-only
"""Milestone 10 step 3, tokens (docs/identity-and-access.md): niisa token create, list and
revoke; a session that gives a token at initialize acting for its principal, cut to its models
and ceiling, and refused from its next call once the token is revoked or expires; the store and
its log keeping only the token's hash; the access tools offered only to a server admin of a
server with a store; niisa init making its user the server admin with a first token; and the
Python reference answering as the Rust server does."""

from __future__ import annotations

import json
import os
import shutil
import stat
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

INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}


class Socket:
    """`niisa serve FOLDER --models --socket`; sessions connect with niisa connect and its options."""

    def __init__(self, exe, folder):
        self.exe, self.dir = exe, Path(tempfile.mkdtemp(prefix="niisa"))
        self.sock = self.dir / "s.sock"
        self.proc = subprocess.Popen([str(exe), "serve", str(folder), "--models", "--memory-only", "--socket", str(self.sock)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.clients = []

    def session(self, *options, env=None):
        c = subprocess.Popen([str(self.exe), "connect", str(self.sock), "--wait", "30", *options], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, **(env or {})})
        self.clients.append(c)
        n = [0]

        def rpc(method, params):
            n[0] += 1
            c.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params}) + "\n")
            c.stdin.flush()
            return json.loads(c.stdout.readline())

        rpc("initialize", INIT)
        return rpc

    def close(self):
        for c in self.clients:
            c.kill()
            c.wait()
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


def call(rpc, tool, **args):
    r = rpc("tools/call", {"name": tool, "arguments": args})["result"]
    return json.loads(r["content"][0]["text"]), r["isError"]


def tools(rpc):
    return {t["name"] for t in rpc("tools/list", {})["result"]["tools"]}


def setup(exe, folder):
    cli(exe, folder, "principal", "boss", "--role", "server-admin")
    cli(exe, folder, "principal", "fc", "--role", "forecasters")
    cli(exe, folder, "grant", "forecasters", "A", "write")
    cli(exe, folder, "grant", "forecasters", "B", "write")


def test_token_commands_keep_only_the_hash(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    setup(binary, folder)
    made = cli(binary, folder, "token", "create", "--principal", "fc", "--only-models", "A", "--read-only", "--expires", "30d")
    secret, tid = made["token"], made["done"]["id"]
    assert secret.startswith("niisa_pat_") and len(secret) == len("niisa_pat_") + 64
    assert made["done"]["models"] == ["A"] and made["done"]["ceiling"] == "read"
    store = (folder / "access" / "access.json").read_text()
    assert secret not in store and secret not in (folder / "access" / "log.jsonl").read_text()
    assert stat.S_IMODE(os.stat(folder / "access").st_mode) == 0o700
    listed = cli(binary, folder, "token", "list")["tokens"]
    assert [(t["id"], t["principal"], t["ceiling"], t["last_used"]) for t in listed] == [(tid, "fc", "read", None)]
    assert "hash" not in listed[0]
    # to a file only its owner can read, never on the terminal
    to_file = cli(binary, folder, "token", "create", "--principal", "fc", "--file", str(tmp_path / "t"))
    assert "token" not in to_file and (tmp_path / "t").read_text().startswith("niisa_pat_")
    assert stat.S_IMODE(os.stat(tmp_path / "t").st_mode) == 0o600
    assert "no principal 'ghost'" in cli(binary, folder, "token", "create", "--principal", "ghost", ok=False)
    assert "never" in cli(binary, folder, "token", "create", "--principal", "fc", "--expires", "soon", ok=False)
    cli(binary, folder, "token", "revoke", tid)
    assert [t["id"] for t in cli(binary, folder, "token", "list")["tokens"]] == [to_file["done"]["id"]]
    assert "no token" in cli(binary, folder, "token", "revoke", tid, ok=False)
    # removing a principal revokes its tokens
    cli(binary, folder, "principal", "fc", "--remove")
    assert cli(binary, folder, "token", "list")["tokens"] == []


def test_a_session_acts_for_its_tokens_principal_within_its_limits(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    setup(binary, folder)
    narrow = cli(binary, folder, "token", "create", "--principal", "fc", "--only-models", "A", "--read-only")["token"]
    full = cli(binary, folder, "token", "create", "--principal", "fc")
    (tmp_path / "full").write_text(full["token"] + "\n")
    s = Socket(binary, folder)
    try:
        ro = s.session("--token", narrow)
        a, err = call(ro, "describe_model")
        assert not err and [m["name"] for m in a["models"]] == ["A"]  # B is out of the token's models
        assert call(ro, "read_cells", model="A", cube="Sales", cells=[SALES])[1] is False
        a, err = call(ro, "write_cells", model="A", cube="Sales", cells=[{"cell": SALES, "value": "1"}])
        assert err and a["error"] == "AccessDenied" and "'fc'" in a["problem"]
        a, err = call(ro, "read_cells", model="B", cube="Sales", cells=[SALES])
        assert err and a["problem"] == "There is no model 'B'."
        # its principal on the commit, and the token's id (never the token) in activity
        rw = s.session("--token-file", str(tmp_path / "full"), "--principal", "someone-else")
        a, err = call(rw, "write_cells", model="B", cube="Sales", cells=[{"cell": SALES, "value": "7"}])
        assert not err, a
        commit = call(rw, "activity", model="B")[0]["commits"][0]
        assert commit["about"]["by"]["principal"] == "fc" and commit["about"]["by"]["token"] == full["done"]["id"]
        assert full["token"] not in json.dumps(commit)
        used = {t["id"]: t["last_used"] for t in cli(binary, folder, "token", "list")["tokens"]}
        assert used[full["done"]["id"]] is not None
        # NIISA_TOKEN works as --token does
        env = s.session(env={"NIISA_TOKEN": narrow})
        assert [m["name"] for m in call(env, "describe_model")[0]["models"]] == ["A"]
        # revoked: refused from the next call
        cli(binary, folder, "token", "revoke", full["done"]["id"])
        a, err = call(rw, "describe_model")
        assert err and a["error"] == "TokenInvalid" and "revoked" in a["problem"]
        # expired: refused
        store = json.loads((folder / "access" / "access.json").read_text())
        for t in store["tokens"]:
            t["expires"] = int(time.time()) - 5
        (folder / "access" / "access.json").write_text(json.dumps(store))
        a, err = call(ro, "describe_model")
        assert err and a["error"] == "TokenInvalid" and "expired" in a["problem"]
        # a token this server never made
        bad = s.session("--token", "niisa_pat_" + "0" * 64)
        a, err = call(bad, "describe_model")
        assert err and a["error"] == "TokenInvalid"
    finally:
        s.close()
    r = subprocess.run([str(binary), "connect", "/nowhere", "--token", "abc"], capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "niisa_pat_" in r.stderr


def test_the_access_tools_are_for_server_admins(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    setup(binary, folder)
    s = Socket(binary, folder)
    try:
        boss, fc = s.session("--principal", "boss"), s.session("--principal", "fc")
        admin = {"list_access", "create_principal", "create_token", "revoke_token", "grant", "revoke"}
        assert admin <= tools(boss) and not admin & tools(fc)
        a, err = call(fc, "list_access")
        assert err and a["error"] == "AccessDenied"
        assert not call(boss, "create_principal", name="drone-1", roles=["drones"])[1]
        assert not call(boss, "grant", role="drones", model="A", right="read")[1]
        made, err = call(boss, "create_token", principal="drone-1", expires="7d")
        assert not err and made["token"].startswith("niisa_pat_")
        listed = call(boss, "list_access")[0]["access"]
        assert listed["principals"]["drone-1"]["roles"] == ["drones"] and made["token"] not in json.dumps(listed)
        log = [json.loads(x) for x in (folder / "access" / "log.jsonl").read_text().splitlines()]
        assert log[-1]["by"] == "boss" and log[-1]["what"]["op"] == "create_token" and made["token"] not in json.dumps(log)
        drone = s.session("--token", made["token"])
        assert [m["name"] for m in call(drone, "describe_model")[0]["models"]] == ["A"]
        a, err = call(boss, "grant", role="drones", model="A", cube="Sales", right="admin")
        assert err and "admin is a model right" in a["problem"]
        a, err = call(boss, "grant", role="drones", model="A", rights="read")
        assert err and a["error"] == "ArgumentError"
        assert not call(boss, "revoke_token", id=made["id"])[1]
        assert call(drone, "describe_model")[0]["error"] == "TokenInvalid"
    finally:
        s.close()
    # no store: nothing is checked; only the tools that see that and turn it on are offered (Dec 29)
    bare = model_folder(binary, tmp_path / "bare")
    s = Socket(binary, bare)
    try:
        offered = tools(s.session())
        assert {"list_access", "create_principal"} <= offered and not {"grant", "create_token", "revoke", "revoke_token"} & offered
    finally:
        s.close()


def test_init_makes_its_user_the_server_admin_with_a_first_token(binary, tmp_path):  # noqa: F811
    from test_getting_started import home, run
    code, out, err = run(binary, tmp_path, "init")
    assert code == 0, err
    out = json.loads(out)
    folder = home(tmp_path) / ".local" / "niisa" / "models"
    token_file = Path(out["access"]["token_file"])
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    store = json.loads((folder / "access" / "access.json").read_text())
    user = out["access"]["admin"]
    assert store["principals"][user]["roles"] == ["server-admin"]
    assert [t["principal"] for t in store["tokens"]] == [user]
    assert token_file.read_text().strip() not in json.dumps(store)
    # init again keeps it
    again = json.loads(run(binary, tmp_path, "init")[1])
    assert again["access"]["kept"] is True and len(json.loads((folder / "access" / "access.json").read_text())["tokens"]) == 1
    s = Socket(binary, folder)
    try:
        assert "list_access" in tools(s.session("--token-file", str(token_file)))
    finally:
        s.close()


def test_both_engines_answer_tokens_alike(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    setup(binary, folder)
    secrets = {"narrow": cli(binary, folder, "token", "create", "--principal", "fc", "--only-models", "A", "--read-only")["token"],
               "full": cli(binary, folder, "token", "create", "--principal", "fc", "--ceiling", "write")["token"],
               "boss": cli(binary, folder, "token", "create", "--principal", "boss")["token"],
               "bad": "niisa_pat_" + "f" * 64}
    calls = [
        ("narrow", "tools/list", None),
        ("boss", "tools/list", None),
        ("narrow", "describe_model", {}),
        ("narrow", "read_cells", {"model": "A", "cube": "Sales", "cells": [SALES]}),
        ("narrow", "write_cells", {"model": "A", "cube": "Sales", "cells": [{"cell": SALES, "value": "1"}]}),
        ("narrow", "read_cells", {"model": "B", "cube": "Sales", "cells": [SALES]}),
        ("full", "write_cells", {"model": "B", "cube": "Sales", "cells": [{"cell": SALES, "value": "4"}]}),
        ("full", "create_sandbox", {"model": "A", "revert_version": 0}),
        ("full", "list_access", {}),
        ("bad", "describe_model", {}),
        ("boss", "create_principal", {"name": "drone", "roles": ["drones"], "kind": "agent"}),
        ("boss", "grant", {"role": "drones", "model": "A", "cube": "Sales", "right": "admin"}),
        ("boss", "grant", {"role": "drones", "model": "A", "right": "read"}),
        ("boss", "revoke", {"role": "drones", "model": "B"}),
        ("boss", "revoke_token", {"id": "nope"}),
        ("boss", "create_token", {"principal": "ghost"}),
        ("boss", "grant", {"role": "drones", "model": "A", "rights": "read"}),
        ("boss", "create_principal", {"name": "drone", "remove": True}),
    ]
    models = {n: Api(*load_model_dir(folder / n)) for n in ("A", "B")}
    # each engine changes its own copy of the store
    py_folder = tmp_path / "py-models"
    shutil.copytree(folder, py_folder)
    py, rust = {}, Socket(binary, folder)
    try:
        sessions = {}
        for who, secret in secrets.items():
            s = mcp_server.Server(models=models, folder=True, access_folder=str(py_folder))
            if py:
                s.models, s.owners = next(iter(py.values())).models, next(iter(py.values())).owners
            py_handle(s, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {**INIT, "_meta": {"niisa/token": secret}}})
            py[who] = s
            sessions[who] = rust.session("--token", secret)
        for i, (who, method, args) in enumerate(calls, start=1):
            message = ({"jsonrpc": "2.0", "id": i, "method": method, "params": {}} if args is None else
                       {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": method, "arguments": args}})
            expected = py_handle(py[who], message)
            got = sessions[who](message["method"], message["params"])
            got["id"] = i
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {who} {method} {json.dumps(args)}\n{exc}\nrust: {json.dumps(got)[:600]}") from None
    finally:
        rust.close()
