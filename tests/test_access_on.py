# SPDX-License-Identifier: AGPL-3.0-only
"""Turning access control on made plain (the user, Dec 29: "How will normal users/agents know what
to do here? This seems complicated"; docs/access.md, Turning it on). A models folder with no access
store says access control is off, to every agent at connect, in list_access and in refusals; it
turns on with niisa access on, the Explorer's and Niisa Control's button, or create_principal with
turn_on; the first change to a store keeps whoever made it as server admin; niisa access off moves
the store aside; the store's files are readable by their owner only; both engines answer alike."""

from __future__ import annotations

import json
import os
import shutil
import stat

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from test_rights import Served, cli, model_folder
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import py_handle, same
from test_tokens import INIT, Socket, call, tools
from test_ui_4c import post

OFF = "Access control is off on this server"
ADMIN = {"list_access", "create_principal", "create_token", "revoke_token", "grant", "revoke"}


def test_the_first_change_keeps_whoever_made_it_server_admin(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    me = cli(binary, folder, "access")
    assert me["exists"] is False
    # niisa principal OTHER as the very first command no longer locks out the person running it
    done = cli(binary, folder, "principal", "fc", "--role", "forecasters")
    user = done["done"]["turned_on"]["server_admin"]
    assert user and done["access"]["principals"][user]["roles"] == ["server-admin"], done
    assert done["access"]["principals"]["fc"]["roles"] == ["forecasters"]
    # the store's files are its owner's only
    for f in ("access.json", "log.jsonl"):
        assert stat.S_IMODE(os.stat(folder / "access" / f).st_mode) == 0o600, f
    assert stat.S_IMODE(os.stat(folder / "access").st_mode) == 0o700
    # a second change says nothing of turning on
    assert "turned_on" not in cli(binary, folder, "grant", "forecasters", "A", "read")["done"]


def test_access_on_and_off(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    on = cli(binary, folder, "access", "on", "--admin", "boss")
    assert on["access"]["principals"]["boss"] == {"kind": "person", "roles": ["server-admin"]} and "boss is server admin" in on["note"]
    again = cli(binary, folder, "access", "on", ok=False)
    assert "already on" in again
    off = cli(binary, folder, "access", "off")
    assert not (folder / "access").exists() and os.path.exists(off["done"]["kept"]) and "every right" in off["note"]
    assert cli(binary, folder, "access")["exists"] is False
    assert "already off" in cli(binary, folder, "access", "off", ok=False)
    assert "usage" in cli(binary, folder, "access", "sideways", ok=False)


def test_an_agent_is_told_and_can_turn_it_on(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    s = Socket(binary, folder)
    try:
        pat = s.session("--principal", "pat")
        hello = pat("initialize", INIT)["result"]
        assert hello["instructions"].startswith(OFF), hello["instructions"][:200]
        offered = tools(pat)
        assert {"list_access", "create_principal"} <= offered and "grant" not in offered
        listed, err = call(pat, "list_access")
        assert not err and listed["note"].startswith(OFF) and "turn_on: true" in listed["turn_on"] and "(pat)" in listed["turn_on"]
        refused, err = call(pat, "grant", role="r", model="A", right="read")
        assert err and refused["error"] == "AccessControlOff" and "turn_on: true" in refused["suggestion"]
        refused, err = call(pat, "create_principal", name="drone", roles=["drones"])
        assert err and refused["error"] == "AccessControlOff" and not (folder / "access").exists()
        done, err = call(pat, "create_principal", name="drone", roles=["drones"], kind="agent", turn_on=True)
        assert not err and done["done"]["turned_on"]["server_admin"] == "pat", done
        store = json.loads((folder / "access" / "access.json").read_text())
        assert store["principals"]["pat"]["roles"] == ["server-admin"] and store["principals"]["drone"]["roles"] == ["drones"]
        # now on: pat is a server admin with every tool; a principal the store does not hold may do nothing
        assert ADMIN <= tools(pat) and not pat("initialize", INIT)["result"]["instructions"].startswith(OFF)
        stranger = s.session("--principal", "stranger")
        seen, _ = call(stranger, "describe_model")
        assert seen.get("models") == [] or seen.get("error") == "AccessDenied", seen
    finally:
        s.close()


def test_the_explorer_turns_it_on(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    s = Served(binary, folder)
    try:
        def ui(tool, **args):
            status, body = post(s.base, {"tool": tool, "arguments": args}, s.token)
            assert status == 200, (status, body)
            return body
        info = ui("access_info")["result"]
        assert info["folder"] and info["store"] is False and info["server_principal"]
        done = ui("access_on")
        assert done["ok"], done
        info = ui("access_info")["result"]
        assert info["store"] and info["access"]["principals"][info["server_principal"]]["roles"] == ["server-admin"]
        assert not ui("access_on")["ok"]  # already on
    finally:
        s.stop()


def test_both_engines_answer_alike_while_off_and_turning_on(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    py_folder = tmp_path / "py-models"
    shutil.copytree(folder, py_folder)
    calls = [
        ("tools/list", None),
        ("list_access", {}),
        ("grant", {"role": "r", "model": "A", "right": "read"}),
        ("create_token", {"principal": "pat"}),
        ("create_principal", {"name": "drone", "roles": ["drones"]}),
        ("create_principal", {"name": "drone", "roles": ["drones"], "kind": "agent", "turn_on": True}),
        ("tools/list", None),
        ("grant", {"role": "drones", "model": "A", "right": "read"}),
    ]
    models = {n: Api(*load_model_dir(folder / n)) for n in ("A", "B")}
    py = mcp_server.Server(models=models, folder=True, access_folder=str(py_folder))
    first = py_handle(py, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {**INIT, "_meta": {"niisa/principal": "pat"}}})
    rust = Socket(binary, folder)
    try:
        session = rust.session("--principal", "pat")
        assert first["result"]["instructions"] == session("initialize", INIT)["result"]["instructions"]
        for i, (method, args) in enumerate(calls, start=1):
            message = ({"jsonrpc": "2.0", "id": i, "method": method, "params": {}} if args is None else
                       {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": method, "arguments": args}})
            expected = py_handle(py, message)
            got = session(message["method"], message["params"])
            got["id"] = i
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {method} {json.dumps(args)}\n{exc}\nrust: {json.dumps(got)[:600]}") from None
    finally:
        rust.close()
