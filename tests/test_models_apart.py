# SPDX-License-Identifier: AGPL-3.0-only
"""Each model of a server stands on its own (the user, Dec 20): models open beside the ones already
served, one that is down or still opening stops no other, links to it say so, and a commit the disk
has no room for is refused, or at worst reopens its own model only."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from niisa_ref.export import export_dir
from test_activity import TOKEN, doc
from test_links_4b5 import gearshop_doc, hr_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_ui_4c import post

FTE = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}
LINKED = {"Versions": "Budget", "Years": "2026", "Months": "Jul"}


def add(root, name, document):
    d = root / name
    d.mkdir(parents=True)
    (d / "model.json").write_text(json.dumps({**document, "name": name}))
    export_dir(d, d / "engine")


@pytest.fixture
def folder(tmp_path):
    """Gearshop's links read HR; Alone has no links."""
    root = tmp_path / "models"
    for name, d in [("Alone", doc()), ("Gearshop", gearshop_doc()), ("HR", hr_doc())]:
        add(root, name, d)
    return root


class Server:
    def __init__(self, exe, folder, **env):
        self.dir = Path(tempfile.mkdtemp(prefix="niisa"))
        self.err = open(self.dir / "err", "w+")
        self.p = subprocess.Popen([str(exe), "serve", str(folder), "--models", "--socket", str(self.dir / "s"), "--ui", "0", "--ui-url-file", str(self.dir / "url")],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.err, env={**os.environ, "NIISA_UI_TOKEN": TOKEN, **env})
        self.c = subprocess.Popen([str(exe), "connect", str(self.dir / "s"), "--wait", "20"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def __call__(self, tool, **args):
        self.c.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.c.stdin.flush()
        return json.loads(json.loads(self.c.stdout.readline())["result"]["content"][0]["text"])

    def info(self):
        base, _, token = (self.dir / "url").read_text().strip().partition("/?token=")
        return post(base, {"tool": "server_info", "arguments": {}}, token)[1]

    def until(self, test, secs=20):
        end = time.time() + secs
        while not test():
            assert time.time() < end, (self.dir / "err").read_text()[-1500:]
            time.sleep(0.05)

    def stop(self):
        self.c.stdin.close()
        self.c.wait(10)
        self.p.terminate()
        self.p.wait(20)
        self.err.close()


@pytest.fixture
def serve(binary, folder):  # noqa: F811
    made = []

    def start(**env):
        made.append(Server(binary, folder, **env))
        return made[-1]
    yield start
    for s in made:
        if s.p.poll() is None:
            s.stop()


def units(s, value, **more):
    return s("write_cells", model="Alone", cube="Plan", cells=[{"cell": {"Product": "P00", "Measure": "Units"}, "value": value}], **more)


def unit_value(s):
    return float(s("read_cells", model="Alone", cube="Plan", cells=[{"Product": "P00", "Measure": "Units"}])["cells"][0]["value"])


def linked(s):
    return s("read_cells", model="Gearshop", cube="Payroll Link", cells=[LINKED])


def test_a_model_still_opening_keeps_no_other_waiting(serve, folder):
    (folder / "HR" / "engine" / "large.tmp").write_bytes(bytes(5_000_000))  # the largest, so opened last
    s = serve(NIISA_TEST_SLOW_OPEN="HR=4", NIISA_OPENING_WAIT_SECS="0")
    s.until(lambda: any(m["name"] == "Alone" for m in s("describe_model").get("models", [])))
    assert units(s, "7")["committed_version"] == 1 and unit_value(s) == 7
    listing = s("describe_model")
    assert {u["name"]: u["state"] for u in listing["unavailable"]} == {"Gearshop": "opening", "HR": "opening"}, listing
    assert s("describe_model", model="HR")["error"] == "ModelOpening"
    assert linked(s)["error"] == "ModelOpening"  # its links read HR, so it would show old numbers
    assert s("read_cells", cube="Sales", cells=[])["error"] in ("ModelOpening", "ApiError")  # no model named: not guessed
    assert {u["state"] for u in s.info()["unavailable"]} == {"opening"}
    s.until(lambda: "unavailable" not in s("describe_model"))
    assert [m["name"] for m in s("describe_model")["models"]] == ["Alone", "Gearshop", "HR"]
    assert "model_warnings" not in linked(s) and unit_value(s) == 7


def test_a_call_waits_a_moment_for_a_model_that_is_opening(serve):
    s = serve(NIISA_TEST_SLOW_OPEN="HR=1")
    assert s("describe_model", model="HR")["model"] == "HR"


def test_a_start_serves_no_link_from_before_it(serve, folder):
    s = serve()
    s("write_cells", model="HR", cube="Payroll", cells=[{"cell": FTE, "value": "1"}])
    assert linked(s)["cells"][0]["value"] == "8000.00"
    s.stop()
    # Changed while Gearshop was not served: its link cube on disk is from before.
    other = serve_only(s, folder, "HR")
    other("write_cells", model="HR", cube="Payroll", cells=[{"cell": FTE, "value": "2"}])
    other.stop()
    s = serve(NIISA_TEST_SLOW_OPEN="HR=1", NIISA_OPENING_WAIT_SECS="0")
    seen = []
    s.until(lambda: seen.append(linked(s)) or "cells" in seen[-1])
    assert seen[-1]["cells"][0]["value"] == "16000.00", seen[-1]
    assert any(x.get("error") == "ModelOpening" for x in seen)


def serve_only(s, folder, name):
    class Only(Server):
        def __init__(self):
            self.dir = Path(tempfile.mkdtemp(prefix="niisa"))
            self.err = open(self.dir / "err", "w+")
            exe = s.c.args[0]
            self.p = subprocess.Popen([exe, "serve", str(folder), "--models", "--only", name, "--socket", str(self.dir / "s")], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=self.err)
            self.c = subprocess.Popen([exe, "connect", str(self.dir / "s"), "--wait", "20"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return Only()


def test_a_model_that_is_down_stops_only_the_links_to_it(serve, folder):
    """Before, one model that was not served stopped the links of every model."""
    add(folder, "People", hr_doc())
    shop = json.loads(json.dumps(gearshop_doc()).replace('"HR"', '"People"'))
    add(folder, "Shop", shop)
    s = serve()
    s("write_cells", model="HR", cube="Payroll", cells=[{"cell": FTE, "value": "1"}])
    assert linked(s)["cells"][0]["value"] == "8000.00"
    s.stop()
    good = (folder / "HR" / "engine" / "model.json").read_bytes()
    (folder / "HR" / "engine" / "model.json").write_text("{")
    s = serve()
    s.until(lambda: not s.p.poll() and {u["state"] for u in s("describe_model")["unavailable"]} == {"down"})
    s("write_cells", model="People", cube="Payroll", cells=[{"cell": FTE, "value": "3"}])
    fresh = s("read_cells", model="Shop", cube="Payroll Link", cells=[LINKED])
    assert fresh["cells"][0]["value"] == "24000.00" and "model_warnings" not in fresh
    old = linked(s)
    assert old["cells"][0]["value"] == "8000.00" and "'HR', which is down" in old["model_warnings"][0], old
    listed = {m["name"]: m.get("warnings") for m in s.info()["models"]}
    assert listed["Gearshop"] and not listed["Shop"] and not listed["Alone"]
    # Mended, it opens again beside the others, and the links follow it.
    (folder / "HR" / "engine" / "model.json").write_bytes(good)
    base, _, token = (s.dir / "url").read_text().strip().partition("/?token=")
    assert post(base, {"tool": "open_model", "arguments": {"model": "HR"}}, token)[1]["ok"]
    s.until(lambda: "unavailable" not in s("describe_model"))
    assert "model_warnings" not in linked(s)


def test_structure_waits_for_a_model_that_may_link_to_it(serve, folder):
    (folder / "Gearshop" / "engine" / "model.json").write_text("{")
    s = serve()
    for model, taken in (("HR", False), ("Alone", True)):
        s("create_sandbox", model=model, name="r")
        dim, old = ("Employee", "E1") if model == "HR" else ("Product", "P00")
        renamed = s("rename", model=model, sandbox="r", kind="element", dimension=dim, **{"from": old, "to": "New name"})
        assert "error" not in renamed, renamed
        done = s("commit_sandbox", model=model, sandbox="r")
        assert ("version" in done) == taken, done
        if not taken:
            assert done["error"] == "ModelUnavailable" and done["valid_options"] == ["Gearshop (down)"]
    assert "committed_version" in s("write_cells", model="HR", cube="Payroll", cells=[{"cell": FTE, "value": "1"}])  # values commit as usual


def test_commits_stop_before_the_disk_is_full(serve):
    s = serve()
    assert units(s, "3", op_id="one")["committed_version"] == 1
    s.stop()
    s = serve(NIISA_MIN_FREE_MB="1000000000")
    refused = units(s, "4")
    assert refused["error"] == "DiskFull" and "Nothing was changed" in refused["problem"], refused
    assert units(s, "3", op_id="one")["replayed"] is True  # what was committed is still said to be
    sb = s("create_sandbox", model="Alone", name="w")["sandbox"]
    assert "error" not in units(s, "5", sandbox=sb)
    assert s("commit_sandbox", model="Alone", sandbox=sb)["error"] == "DiskFull"
    assert "5.00" in json.dumps(s("diff_sandbox", model="Alone", sandbox=sb))  # still open, with its change
    assert unit_value(s) == 3
    assert "nearly full" in s("describe_model", model="Alone")["model_warnings"][0]
    assert all("nearly full" in m["warnings"][0] for m in s.info()["models"])


@pytest.mark.parametrize("beside", [False, True])
def test_a_commit_that_cannot_be_saved_reopens_its_own_model_only(serve, tmp_path, beside):
    full = tmp_path / "full"
    env = {"NIISA_TEST_DISK_FULL": str(full), **({"NIISA_REOPEN_INLINE_MB": "0"} if beside else {})}
    s = serve(**env)
    first = units(s, "3")
    assert first.get("committed_version") == 1, first
    s("create_sandbox", model="HR", name="kept")
    full.touch()
    failed = units(s, "4")
    assert failed["error"] == "NotSaved" and "No space left" in failed["problem"], failed
    assert failed["models_reopened"][0]["model"] == "Alone"
    assert s("describe_model", model="HR")["open_sandboxes"], "another model lost its sandbox"
    s.until(lambda: "cells" in s("read_cells", model="Alone", cube="Plan", cells=[{"Product": "P00", "Measure": "Units"}]))
    assert unit_value(s) == 3 and s.p.poll() is None
    full.unlink()
    assert units(s, "6")["committed_version"] == 2
    s.stop()
    s = serve()
    assert unit_value(s) == 6 and {m["name"]: m["version"] for m in s.info()["models"]}["Alone"] == 2
