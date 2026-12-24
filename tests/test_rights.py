# SPDX-License-Identifier: AGPL-3.0-only
"""Milestone 10 step 2, rights at model and cube level (docs/identity-and-access.md): the access
store in the models folder (niisa access, principal, grant, revoke), each tool's access class,
models and cubes a principal cannot see answering as ones that do not exist, a cube right
overriding the model's, sandboxes used only by their owner, the rights checked again at commit,
batch checked call by call, and a store that cannot be read refusing everything. Without a store
nothing is checked (every other test)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from test_activity import TOKEN, doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_ui_4c import post


def model_folder(exe, root):
    for name in ("A", "B"):
        d = root / name
        d.mkdir(parents=True)
        (d / "model.json").write_text(json.dumps({**doc(), "name": name}))
        subprocess.run([str(exe), "compile", str(d)], check=True, capture_output=True)
    return root


def cli(exe, folder, *args, ok=True):
    r = subprocess.run([str(exe), *args, "--models", str(folder)], capture_output=True, text=True, timeout=30)
    assert (r.returncode == 0) == ok, (args, r.stdout, r.stderr)
    return json.loads(r.stdout) if ok else r.stderr


class Served:
    """`niisa serve FOLDER --models --socket` with the Explorer; agents connect as principals."""

    def __init__(self, exe, folder):
        self.exe, self.dir = exe, Path(tempfile.mkdtemp(prefix="niisa"))
        self.sock = self.dir / "s.sock"
        self.proc = subprocess.Popen([str(exe), "serve", str(folder), "--models", "--memory-only", "--socket", str(self.sock), "--ui", "0",
                                      "--ui-url-file", str(self.dir / "url")], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env={**os.environ, "NIISA_UI_TOKEN": TOKEN})
        until = time.time() + 30
        while not (self.dir / "url").exists() or not (self.dir / "url").read_text().strip():
            assert time.time() < until
            time.sleep(0.05)
        self.base, self.token = (self.dir / "url").read_text().strip().split("/?token=")
        self.clients = []

    def agent(self, principal):
        c = subprocess.Popen([str(self.exe), "connect", str(self.sock), "--wait", "20", "--principal", principal],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.clients.append(c)
        n = [0]

        def rpc(method, params):
            n[0] += 1
            c.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params}) + "\n")
            c.stdin.flush()
            return json.loads(c.stdout.readline())["result"]

        rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": principal, "version": "1"}})

        def call(tool, **args):
            r = rpc("tools/call", {"name": tool, "arguments": args})
            return json.loads(r["content"][0]["text"]), r["isError"]
        return call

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


SALES = {"Product": "P00", "Month": "Jan", "Measure": "Units"}


@pytest.fixture
def setup(binary, tmp_path):  # noqa: F811
    folder = model_folder(binary, tmp_path / "models")
    cli(binary, folder, "principal", "boss", "--role", "server-admin", "--kind", "person")
    cli(binary, folder, "principal", "reader", "--role", "readers")
    cli(binary, folder, "grant", "readers", "A", "read")
    for p in ("fc", "fc2"):
        cli(binary, folder, "principal", p, "--role", "forecasters")
    cli(binary, folder, "grant", "forecasters", "A", "read")
    cli(binary, folder, "grant", "forecasters", "A/Sales", "write")
    cli(binary, folder, "grant", "forecasters", "A/Plan", "none")
    s = Served(binary, folder)
    yield s, folder
    s.stop()


def err(answer):
    body, is_error = answer
    assert is_error, body
    return body


def test_what_a_reader_sees_and_may_do(setup):
    s, _ = setup
    reader = s.agent("reader")
    listed, _ = reader("describe_model")
    assert [m["name"] for m in listed["models"]] == ["A"], listed  # B is not listed
    assert err(reader("describe_model", model="B"))["problem"] == "There is no model 'B'."
    got, bad = reader("read_cells", model="A", cube="Sales", cells=[SALES])
    assert not bad, got
    denied = err(reader("write_cells", model="A", cube="Sales", cells=[{"cell": SALES, "value": "1"}]))
    assert denied["error"] == "AccessDenied" and "needs write on cube 'Sales'" in denied["problem"] and "'reader'" in denied["problem"]
    assert err(reader("create_sandbox", model="A"))["error"] == "AccessDenied"
    assert err(reader("save_rule", model="A", cube="Sales", rule="rule p for leaves: [Price] = 1"))["error"] == "AccessDenied"
    assert err(reader("create_model", name="C"))["error"] == "AccessDenied"
    assert err(reader("server_log"))["error"] == "AccessDenied"
    batch = err(reader("batch", model="A", calls=[{"tool": "read_cells", "arguments": {"cube": "Sales", "cells": [SALES]}},
                                                  {"tool": "write_cells", "arguments": {"cube": "Sales", "cells": [{"cell": SALES, "value": "1"}]}}]))
    assert batch["error"] == "AccessDenied" and batch["problem"].startswith("Call 2: write_cells needs write"), batch  # none of it ran


def test_a_cube_right_overrides_the_models(setup):
    s, _ = setup
    fc = s.agent("fc")
    described, _ = fc("describe_model", model="A")
    # an attribute cube (#_Product) is the dimension's: the model's read reaches it
    assert [c["name"] for c in described["cubes"] if not c["name"].startswith("#_")] == ["Sales"], described["cubes"]
    hidden = err(fc("read_cells", model="A", cube="Plan", cells=[{"Product": "P00", "Measure": "Units"}]))
    assert hidden["problem"] == "There is no cube 'Plan'." and "Plan" not in hidden["valid_options"] and "Sales" in hidden["valid_options"]
    sb, bad = fc("create_sandbox", model="A", name="f1")
    assert not bad, sb
    _, bad = fc("write_cells", model="A", sandbox="f1", cube="Sales", cells=[{"cell": SALES, "value": "5"}])
    assert not bad
    done, bad = fc("commit_sandbox", model="A", sandbox="f1")
    assert not bad, done
    assert err(fc("add_elements", model="A", dimension="Product", under="G0", elements=["P99"]))["error"] == "AccessDenied"
    # the Explorer is server admin: it sees every cube
    assert {c["name"] for c in s.ui("describe_model", model="A")["cubes"]} >= {"Sales", "Plan"}


def test_a_sandbox_is_its_owners_and_rights_are_checked_again_at_commit(setup, binary):  # noqa: F811
    s, folder = setup
    fc, fc2, boss = s.agent("fc"), s.agent("fc2"), s.agent("boss")
    fc("create_sandbox", model="A", name="mine")
    fc("write_cells", model="A", sandbox="mine", cube="Sales", cells=[{"cell": SALES, "value": "7"}])
    other = err(fc2("write_cells", model="A", sandbox="mine", cube="Sales", cells=[{"cell": SALES, "value": "8"}]))
    assert "belongs to 'fc'" in other["problem"]
    assert "belongs to 'fc'" in err(fc2("commit_sandbox", model="A", sandbox="mine"))["problem"]
    listed, _ = fc2("describe_model", model="A")
    assert listed["open_sandboxes"] == [], listed["open_sandboxes"]
    # the right taken away after the write (still writing another cube): the commit is refused
    cli(binary, folder, "grant", "forecasters", "A/Plan", "write")
    cli(binary, folder, "grant", "forecasters", "A/Sales", "read")
    late = err(fc("commit_sandbox", model="A", sandbox="mine"))
    assert "committing them needs write" in late["problem"], late
    # a model admin (the server admin here) may discard it
    _, bad = boss("discard_sandbox", model="A", sandbox="mine")
    assert not bad


def test_a_model_admin_reviews_and_commits_a_workers_sandbox(setup, binary):  # noqa: F811
    s, folder = setup
    cli(binary, folder, "principal", "mgr", "--role", "managers")
    cli(binary, folder, "grant", "managers", "A", "admin")
    fc, mgr = s.agent("fc"), s.agent("mgr")
    fc("create_sandbox", model="A", name="w1")
    fc("write_cells", model="A", sandbox="w1", cube="Sales", cells=[{"cell": SALES, "value": "21"}])
    listed, _ = mgr("describe_model", model="A")
    assert "w1" in json.dumps(listed["open_sandboxes"]), listed["open_sandboxes"]
    diff, bad = mgr("diff_sandbox", model="A", sandbox="w1")
    assert not bad, diff
    assert "only its owner writes into it" in err(mgr("write_cells", model="A", sandbox="w1", cube="Sales",
                                                      cells=[{"cell": SALES, "value": "22"}]))["problem"]
    done, bad = mgr("commit_sandbox", model="A", sandbox="w1")
    assert not bad, done
    commit = [a for a in s.ui("activity", model="A")["commits"] if a.get("version") == done["version"]]
    assert commit, s.ui("activity", model="A")
    about = commit[0].get("about", commit[0])
    assert about["by"]["principal"] == "mgr" and about["opened_by"]["principal"] == "fc", about


def test_strangers_see_nothing_and_admins_everything(setup):
    s, _ = setup
    stranger, boss = s.agent("stranger"), s.agent("boss")
    nothing, _ = stranger("describe_model")
    assert nothing["models"] == []
    assert err(stranger("read_cells", model="A", cube="Sales", cells=[SALES]))["problem"] == "There is no model 'A'."
    both, _ = boss("describe_model")
    assert sorted(m["name"] for m in both["models"]) == ["A", "B"]
    boss("create_sandbox", model="B", name="r")
    _, bad = boss("save_rule", model="B", sandbox="r", cube="Sales", rule="rule p for leaves: [Price] = 1")
    assert not bad


def test_every_change_is_logged_and_a_broken_store_refuses_every_call(setup, binary):  # noqa: F811
    s, folder = setup
    lines = (folder / "access" / "log.jsonl").read_text().splitlines()
    assert len(lines) == 8 and json.loads(lines[-1])["what"]["op"] == "grant"
    shown = cli(binary, folder, "access")
    assert shown["access"]["principals"]["fc"]["roles"] == ["forecasters"]
    assert "admin is a model right" in cli(binary, folder, "grant", "forecasters", "A/Sales", "admin", ok=False)
    reader = s.agent("reader")
    (folder / "access" / "access.json").write_text("{not json")
    broken = err(reader("describe_model", model="A"))
    assert broken["error"] == "AccessStoreBroken"
    assert s.ui("describe_model", model="A")["model"] == "A"  # the Explorer still works


def test_a_hidden_cube_a_rule_reads_is_counted_not_shown(setup):
    s, _ = setup
    boss, fc = s.agent("boss"), s.agent("fc")
    boss("write_cells", model="A", cube="Plan", cells=[{"cell": {"Product": "P00", "Measure": "Units"}, "value": "3"}])
    boss("create_sandbox", model="A", name="r")
    saved, bad = boss("save_rule", model="A", sandbox="r", cube="Sales", rule="rule p for leaves: [Price] = Plan![Measure:Units]")
    assert not bad, saved
    assert not boss("commit_sandbox", model="A", sandbox="r")[1]
    cell = {"Product": "P00", "Month": "Jan", "Measure": "Price"}
    full, _ = boss("explain_cell", model="A", cube="Sales", cell=cell)
    assert any(i["cube"] == "Plan" for i in full["inputs"]), full
    seen, bad = fc("explain_cell", model="A", cube="Sales", cell=cell)
    assert not bad and seen["value"] == full["value"]  # the result is shown
    assert all(i["cube"] != "Plan" for i in seen.get("inputs", [])) and seen["inputs_you_cannot_read"] >= 1, seen
    commits, _ = fc("activity", model="A")
    assert all(c["cube"] != "Plan" for row in commits["commits"] for c in row.get("cells", []))
    assert any(c["cube"] == "Plan" for row in boss("activity", model="A")[0]["commits"] for c in row.get("cells", []))


def test_a_missing_store_gives_no_rights(binary, tmp_path):  # noqa: F811
    """Dec 20: with access.json gone, a principal who could only read could do everything."""
    import subprocess
    folder = tmp_path / "models"

    def niisa(*args):
        return subprocess.run([str(binary), *args, "--models", str(folder)], capture_output=True, text=True, timeout=60)

    def create(name):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "create_model", "arguments": {"name": name}}}
        out = subprocess.run([str(binary), "serve", str(folder), "--models", "--principal", "reader"], input=json.dumps(call) + "\n",
                             capture_output=True, text=True, timeout=60)
        return json.loads(json.loads(out.stdout.splitlines()[0])["result"]["content"][0]["text"])

    folder.mkdir()
    assert create("Open").get("created") is True  # a folder that never had a store checks nothing
    assert niisa("principal", "boss", "--role", "server-admin").returncode == 0
    assert niisa("principal", "reader", "--role", "viewer").returncode == 0
    assert create("A")["error"] == "AccessDenied"
    store = folder / "access" / "access.json"
    kept = json.loads(store.read_text())
    store.unlink()
    refused = create("B")
    assert refused["error"] == "AccessStoreBroken" and "log.jsonl" in refused["problem"], refused
    again = niisa("principal", "reader", "--role", "server-admin")  # nor is a new one started over it
    assert again.returncode != 0 and "missing" in again.stdout + again.stderr and not store.exists()
    # what the message says to do works
    last = json.loads((folder / "access" / "log.jsonl").read_text().splitlines()[-1])
    store.write_text(json.dumps(last["after"]))
    assert last["after"] == kept and create("C")["error"] == "AccessDenied"
