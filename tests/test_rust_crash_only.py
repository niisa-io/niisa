# SPDX-License-Identifier: AGPL-3.0-only
"""Crash-only writes (docs/roadmap.md, Dec 1): a panic in a call that holds a model alone may
leave it part changed, so the model is opened again from disk (its open sandboxes are lost)
before anything reads it. A model that is part changed is never served."""

from __future__ import annotations

import json
import os

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import run
from test_rust_server import RustServer, hand_built_model_dir
from test_rust_socket import CELL


class Calls:
    def __init__(self, server):
        self.server, self.i = server, 0

    def raw(self, tool, args):
        self.i += 1
        r = self.server.handle({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(r["result"]["content"][0]["text"]), r["result"]["isError"]

    def ok(self, tool, args):
        body, err = self.raw(tool, args)
        assert not err, body
        return body

    def value(self, sandbox=None):
        args = {"cube": "Finance", "cells": [CELL], **({"sandbox": sandbox} if sandbox else {})}
        return self.ok("read_cells", args)["cells"][0]["value"]


def engine_dir(binary, tmp_path):  # noqa: F811
    d = hand_built_model_dir(tmp_path / "m")
    run(binary, "compile", d, "--out", d / "engine")
    return d / "engine"


def panic_midway(binary, engine, durable):  # noqa: F811
    env = dict(os.environ, NIISA_TEST_PANIC_MIDWAY="commit_sandbox")
    s = RustServer(binary, engine, durable=durable, env=env)
    c = Calls(s)
    before = c.value()
    c.ok("create_sandbox", {"name": "first"})
    c.ok("create_sandbox", {"name": "other"})
    c.ok("write_cells", {"sandbox": "first", "cube": "Finance", "cells": [{"cell": CELL, "value": 777}]})
    assert float(c.value("first")) == 777
    body, err = c.raw("commit_sandbox", {"sandbox": "first"})
    assert err and body["error"] == "InternalError" and "NIISA_TEST_PANIC_MIDWAY" in body["problem"], body
    [note] = body["models_reopened"]
    # The commit had written 777 into the base and logged nothing: it is not served.
    assert c.value() == before
    if durable:
        # Durable sandboxes (docs/durable-sandboxes.md): both come back from their files as their
        # last answered calls left them; "first", whose commit failed, still holds 777.
        assert note["sandboxes_lost"] == [], note
        assert float(c.value("first")) == 777
        _, err = c.raw("read_cells", {"sandbox": "other", "cube": "Finance", "cells": [CELL]})
        assert not err
        c.ok("discard_sandbox", {"sandbox": "first"})
        c.ok("discard_sandbox", {"sandbox": "other"})
    else:
        assert note["sandboxes_lost"] == ["other"], note  # "first" went with its failed commit
        assert c.ok("describe_model", {}).get("sandboxes", []) == [], "the open sandboxes went with the model"
        _, err = c.raw("read_cells", {"sandbox": "other", "cube": "Finance", "cells": [CELL]})
        assert err
    s.close()
    return before


def test_a_panic_partway_through_a_commit_is_not_served(binary, tmp_path):  # noqa: F811
    engine = engine_dir(binary, tmp_path)
    before = panic_midway(binary, engine, durable=True)
    # What was served after the panic is what the disk holds: a restart agrees.
    s = RustServer(binary, engine, durable=True)
    c = Calls(s)
    assert c.value() == before
    c.ok("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 5}]})
    assert float(c.value()) == 5
    s.close()


def test_a_memory_only_model_is_opened_again_from_its_folder(binary, tmp_path):  # noqa: F811
    panic_midway(binary, engine_dir(binary, tmp_path), durable=False)


def test_a_panic_before_any_change_also_reopens_and_the_server_goes_on(binary, tmp_path):  # noqa: F811
    """A panic at the very start of a sandbox call: niisa cannot tell how far a call got, so the
    model is opened again all the same; the server keeps answering (it is not a protocol error,
    which makes clients such as Claude Desktop restart it)."""
    env = dict(os.environ, NIISA_TEST_PANIC="write_cells")
    s = RustServer(binary, engine_dir(binary, tmp_path), durable=True, env=env)
    c = Calls(s)
    before = c.value()
    c.ok("create_sandbox", {"name": "sb1"})
    body, err = c.raw("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": CELL, "value": 1}]})
    assert err and body["error"] == "InternalError", body
    # sb1 comes back from its file as before the call (docs/durable-sandboxes.md)
    assert body["models_reopened"][0]["sandboxes_lost"] == [], body
    assert c.value() == before and c.value("sb1") == before
    c.ok("create_sandbox", {"name": "sb2"})
    c.ok("commit_sandbox", {"sandbox": "sb2"})
    s.close()


def test_nothing_more_in_a_batch_runs_after_a_panic(binary, tmp_path):  # noqa: F811
    """Over stdio a batch runs inside the model's own server: after a call in it panics, the
    batch's later calls are not run on the model, which may be part changed."""
    env = dict(os.environ, NIISA_TEST_PANIC="save_rule")
    s = RustServer(binary, engine_dir(binary, tmp_path), durable=True, env=env)
    c = Calls(s)
    before = c.value()
    write = {"cube": "Finance", "cells": [{"cell": CELL, "value": 9}]}
    body, err = c.raw("batch", {"calls": [{"tool": "create_sandbox", "arguments": {"name": "b"}},
                                          {"tool": "save_rule", "arguments": {"sandbox": "b", "cube": "Finance", "rule": "rule x for leaves: [Reporting Amt] = [Local Amt]"}},
                                          {"tool": "write_cells", "arguments": write}]})
    assert err, body
    assert "not run" in json.dumps(body), body
    assert c.value() == before
    s.close()
