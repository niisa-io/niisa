# SPDX-License-Identifier: AGPL-3.0-only
"""Saved subsets survive restarts and crashes (stage plan 8a.1): commit records carry each
committed structure operation with its resolved definition (persist.rs, structure.rs
restore_structure), checkpoints fold them into state.json, and a restart restores the subsets,
their history (revert, diff_sandbox) and owner and scope.

A durable Rust server and the reference run the same random calls; the Rust server is closed,
killed, or crashed at the persistence crash points between segments. Open sandboxes with their
subsets come back after a restart (durable sandboxes, steps 2 and 3; refreshed when the base's
structure changed since they opened) and stay open on both sides. Sandbox
numbers differ after a restart (the log reserves blocks), so Rust's are mapped to the
reference's before comparing."""

from __future__ import annotations

import json
import os
import random
import re
import signal

import pytest

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_saved_subsets import DEFS, NAMES, model_dir, read
from test_rust_server import RustServer, hand_built_model_dir, py_handle, same
from test_rust_server_writes import body_of

CRASHES = ["after-log", "log-partial", "checkpoint-bin", "checkpoint-state"]
SB = re.compile(r"\bsb\d+\b")


def message(i, tool, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}


class Pair:
    def __init__(self, binary, mdir, tmp, seed):
        model, data = load_model_dir(mdir)
        self.binary, self.tmp, self.engine_dir = binary, tmp, export_dir(mdir)
        self.api = Api(model, data)
        self.py = mcp_server.Server(self.api)
        self.rng = random.Random(seed)
        self.rust, self.i = None, 0
        self.handles = {}  # handle -> (reference sandbox, Rust sandbox), open ones only
        self.to_py = {}  # every Rust sandbox number seen -> the reference's
        self.next_handle = 0
        self.stats = {}

    def count(self, key):
        self.stats[key] = self.stats.get(key, 0) + 1

    def start(self, crash=None, checkpoint_bytes=None):
        env = {k: v for k, v in os.environ.items() if k != "NIISA_CRASH_AT"}
        if crash:
            env["NIISA_CRASH_AT"] = crash
        if checkpoint_bytes:
            env["NIISA_CHECKPOINT_BYTES"] = str(checkpoint_bytes)
        self.stderr = self.tmp / f"stderr-{self.i}.txt"
        self.rust = RustServer(self.binary, self.engine_dir, durable=True, env=env, stderr_path=self.stderr)

    def mapped(self, value):
        return json.loads(SB.sub(lambda m: self.to_py.get(m.group(0), m.group(0)), json.dumps(value)))

    def rust_raw(self, tool, args):
        self.i += 1
        self.rust.proc.stdin.write(json.dumps(message(self.i, tool, args)) + "\n")
        self.rust.proc.stdin.flush()
        line = self.rust.proc.stdout.readline()
        return json.loads(line) if line else None

    def call(self, tool, args, handle=None):
        """Both servers, compared after mapping sandbox numbers. Returns False when the Rust
        server ended during the call (the reference has not run it)."""
        py_args, rust_args = dict(args), dict(args)
        if handle is not None:
            py_args["sandbox"], rust_args["sandbox"] = self.handles[handle]
        got = self.rust_raw(tool, rust_args)
        if got is None:
            self.in_flight = (tool, py_args, handle)
            return False
        expected = py_handle(self.py, message(self.i, tool, py_args))
        if tool == "create_sandbox" and not body_of(expected).get("error"):
            pid, rid = body_of(expected)["sandbox"], body_of(got)["sandbox"]
            self.to_py[rid] = pid
            self.handles[self.next_handle] = (pid, rid)
            self.next_handle += 1
        try:
            same(body_of(expected), self.mapped(body_of(got)))
        except AssertionError as exc:
            raise AssertionError(f"call {self.i}: {tool} {json.dumps(py_args)}\n{exc}") from None
        if tool in ("commit_sandbox", "discard_sandbox") and handle is not None:
            if not body_of(expected).get("error") or tool == "discard_sandbox":
                self.handles.pop(handle, None)
        return True

    def stop(self, how):
        if how == "close":
            self.rust.close()
        else:
            self.rust.proc.send_signal(signal.SIGKILL)
            self.rust.proc.wait(timeout=30)

    def restarted(self):
        """After a restart: bring the reference to what the Rust server holds, then compare
        the committed subsets."""
        probe = self.rust_raw("create_sandbox", {"name": "probe"})
        if probe is None:  # a crash point fired in the checkpoint made at start
            self.rust.proc.wait(timeout=30)
            assert self.rust.proc.returncode == 86, open(self.stderr).read()[-2000:]
            self.count("crashed_starting")
            self.start()
            probe = self.rust_raw("create_sandbox", {"name": "probe"})
        probe = body_of(probe)
        rust_version = probe["context"]["base_version"]
        self.cut = None
        if self.in_flight is not None:
            tool, py_args, handle = self.in_flight
            if tool == "commit_sandbox" and rust_version == self.api.version:
                self.cut = self.in_flight
            if rust_version == self.api.version + 1:
                assert tool == "commit_sandbox", self.in_flight
                py_handle(self.py, message(self.i, tool, py_args))
                self.count("in_flight_kept")
            else:
                self.count("in_flight_lost")
            self.in_flight = None
        assert rust_version == self.api.version, (rust_version, self.api.version)
        # Durable sandboxes (docs/durable-sandboxes.md, steps 1 to 2): sandboxes with saved subsets
        # come back too, on their own version. They stay open on both sides and the calls after
        # compare them; a sandbox the restart did not bring back is discarded in the reference.
        for h, (pid, rid) in list(self.handles.items()):
            got = body_of(self.rust_raw("diff_sandbox", {"sandbox": rid}))
            if "error" in got:
                py_handle(self.py, message(self.i, "discard_sandbox", {"sandbox": pid}))
                self.handles.pop(h)
                continue
            branched, was = got["context"]["branched_at_version"], self.api.sandboxes[pid].base_version
            if branched == self.api.version != was and any(x["version"] > was for x in self.api.structure_history):
                # step 3: the base's structure changed since it opened, so it came back refreshed onto
                # the base as it is now; the reference refreshes it too
                py_handle(self.py, message(self.i, "refresh_sandbox", {"sandbox": pid}))
                self.count("refreshed_back")
            elif branched != was and self.cut is not None and self.cut[2] == h:
                # a commit cut short after it refreshed this sandbox and refused for a clash (8a.5c):
                # its file kept the refresh; the reference runs the call too
                py_handle(self.py, message(self.i, self.cut[0], self.cut[1]))
                self.count("in_flight_refreshed")
            assert got["context"]["branched_at_version"] == self.api.sandboxes[pid].base_version, (rid, got["context"], self.api.sandboxes[pid].base_version)
            self.count("sandboxes_back")
            if self.api.sandboxes[pid].structure:
                self.count("structure_back")
        kept = {pid for pid, _ in self.handles.values()}
        for sid in [x for x in self.api.sandboxes if x not in kept]:
            py_handle(self.py, message(self.i, "discard_sandbox", {"sandbox": sid}))
        kept = {rid for _, rid in self.handles.values()}
        for sb in body_of(self.rust_raw("describe_model", {})).get("open_sandboxes", []):
            if sb["id"] not in kept:
                self.rust_raw("discard_sandbox", {"sandbox": sb["id"]})
        self.cut = None
        self.check_base()

    def check_base(self):
        self.call("describe_model", {})
        for name in NAMES[:4] + ["Model Kiwis"]:
            self.call(*read(name))
        self.call("diff_sandbox", {"sandbox": "sb0"})  # an error both ways; keeps numbering honest

    def random_call(self):
        r = self.rng.random()
        version = self.api.version
        if not self.handles or r < 0.1:
            args = {"revert_version": self.rng.randint(1, version)} if version and self.rng.random() < 0.3 else {}
            return self.call("create_sandbox", args)
        h = self.rng.choice(list(self.handles))
        if r < 0.55:
            args = {"dimension": self.rng.choice(["Entity", "Entity", "Account"]), "name": self.rng.choice(NAMES[:4])}
            if self.rng.random() < 0.2:
                args["delete"] = True
            else:
                args["definition"] = self.rng.choice(DEFS if args["dimension"] == "Entity" else [{"hierarchy": {"below": "EBITDA"}}])
            return self.call("save_subset", args, h)
        if r < 0.65:
            return self.call(*read(self.rng.choice(NAMES[:4] + ["Model Kiwis"])))
        if r < 0.7:
            return self.call("diff_sandbox", {}, h)
        if r < 0.75:
            return self.call("refresh_sandbox", {}, h)
        if r < 0.95:
            return self.call("commit_sandbox", {}, h)
        return self.call("discard_sandbox", {}, h)


def run(binary, mdir, tmp, seed, segments):
    p = Pair(binary, mdir, tmp, seed)
    rng = random.Random(seed + 7)
    p.in_flight = None
    for n in range(segments + 1):
        last = n == segments
        stop = "close" if last else rng.choice(["close", "kill"] + CRASHES * 2)
        crash = f"{stop}:{rng.randint(1, 3)}" if stop in CRASHES else None
        p.start(crash=crash, checkpoint_bytes=rng.choice([1, 2000, 10**9]))
        if n:
            p.restarted()
        if last:
            break
        p.count(stop)
        for _ in range(rng.randint(20, 60)):
            if not p.random_call():
                p.rust.proc.wait(timeout=30)
                assert p.rust.proc.returncode in (86, -9), open(p.stderr).read()[-2000:]
                p.count("ended_in_a_call")
                break
        else:
            p.stop("close" if stop == "close" else "kill")
    p.rust.close()
    return p


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_saved_subsets_survive_restarts_and_crashes(binary, tmp_path, seed):
    p = run(binary, model_dir(tmp_path), tmp_path, seed, segments=8)
    # Guard against a vacuous pass: subsets were committed, and crashes cut some calls short.
    assert p.api.version >= 3 and any(h["op"] == "save_subset" for h in p.api.structure_history), p.stats
    assert p.stats.get("ended_in_a_call", 0) >= 1, p.stats
    assert p.stats.get("structure_back", 0) >= 1, p.stats  # sandboxes with subsets came back (step 2)


def test_resolved_definitions_survive_alias_changes(binary, tmp_path):
    """A picklist names an element by alias. The alias then moves to another element; after a
    restart the subset still holds the element it was saved with, as the reference does."""
    mdir = hand_built_model_dir(tmp_path / "m", attributes=True)
    p = Pair(binary, mdir, tmp_path, 0)
    p.in_flight = None
    p.start()
    p.call("create_sandbox", {})
    p.call("save_subset", {"dimension": "Entity", "name": "Coded", "definition": {"picklist": {"elements": ["E02"], "mode": "only"},
                                                                                     "scope": "private", "owner": "ana"}}, 0)
    p.call("commit_sandbox", {}, 0)
    p.call("create_sandbox", {})
    cell = {"Entity": "NZ01", "#_Entity_": "Code"}
    p.call("write_cells", {"cube": "#_Entity", "cells": [{**cell, "value": "X02"}]}, 1)
    p.call("write_cells", {"cube": "#_Entity", "cells": [{"Entity": "AU01", "#_Entity_": "Code", "value": "E02"}]}, 1)
    p.call("commit_sandbox", {}, 1)
    before = body_of(p.rust.handle(message(0, "read_slice", read("Coded")[1])))
    p.stop("kill")
    p.start()
    p.restarted()
    p.call(*read("Coded"))
    after = body_of(p.rust.handle(message(0, "read_slice", read("Coded")[1])))
    assert [r["row"] for r in after["rows"]] == [r["row"] for r in before["rows"]] == ["NZ01"], after
    # Revert after the restart puts the subset's absence back.
    p.call("create_sandbox", {"revert_version": 1})
    p.call("commit_sandbox", {}, 2)
    p.check_base()
    p.rust.close()


def test_state_without_structure_still_loads(binary, tmp_path):
    """A state.json written before 8a.1 has no structure key; it loads, with no saved subsets."""
    p = Pair(binary, model_dir(tmp_path), tmp_path, 0)
    p.in_flight = None
    p.start(checkpoint_bytes=1)
    p.call("write_cells", {"cube": "Finance", "cells": [{"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Time": "Jan",
                                                         "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt", "value": 5}]})
    p.rust.close()
    state_path = p.engine_dir / "state.json"
    state = json.loads(state_path.read_text())
    assert state["structure"] == [], state.keys()
    del state["structure"]
    state_path.write_text(json.dumps(state))
    p.start()
    p.restarted()
    p.rust.close()
