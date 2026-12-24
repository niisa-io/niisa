# SPDX-License-Identifier: AGPL-3.0-only
"""History to disk (Nov 27): at each checkpoint the commits' history goes into one file per cube
(loads/h<version>-<cube>.hist) and leaves memory and state.json. explain_cell, reverts, diff and
refresh, and activity answer as before, across restarts, and as the reference (which keeps every
entry in memory) answers."""

import json
import os
import random

import pytest

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_load_data_8a6 import cell, ids, setup  # noqa: F401 (setup is a fixture)
from test_rust_server import RustServer, py_handle, same

LEAVES = ["Sales", "Services", "Materials", "Salaries"]
MONTHS = ["Jan", "Feb"]


def calls_for(seed):
    """A random run: direct writes, sandboxes committed or left stale, reverts, text, restarts,
    and the reads of history between them."""
    rnd = random.Random(seed)
    calls, version, n = [], 0, 0
    some = lambda: cell(rnd.choice(LEAVES), Time=rnd.choice(MONTHS))  # noqa: E731
    for _ in range(40):
        k = rnd.random()
        if k < 0.35:
            cells = [{"cell": some(), "value": rnd.choice([rnd.randint(-50, 500), round(rnd.uniform(0, 99), 2)])} for _ in range(rnd.randint(1, 4))]
            calls.append(("write_cells", {"cube": "Finance", "cells": cells, "op_id": f"w{len(calls)}"}))
            version += 1
        elif k < 0.45:
            calls.append(("write_cells", {"cube": "Finance", "cells": [{"cell": cell("Comment", Time=rnd.choice(MONTHS)), "value": rnd.choice(["ok", "check", ""])}]}))
            version += 1
        elif k < 0.6:
            n += 1
            sb = f"s{n}"
            calls += [("create_sandbox", {"name": sb}),
                      ("write_cells", {"sandbox": sb, "cube": "Finance", "cells": [{"cell": some(), "value": rnd.randint(1, 99)} for _ in range(3)]})]
            if rnd.random() < 0.7:
                calls.append(("commit_sandbox", {"sandbox": sb}))
                version += 1
            else:  # commits after the sandbox's: refresh and diff read them, some from history files
                for j in range(rnd.randint(2, 4)):
                    calls.append(("write_cells", {"cube": "Finance", "cells": [{"cell": some(), "value": 7 + j}]}))
                    version += 1
                calls += [("diff_sandbox", {"sandbox": sb}), ("refresh_sandbox", {"sandbox": sb}), ("discard_sandbox", {"sandbox": sb})]
        elif k < 0.7 and version:
            n += 1
            calls += [("create_sandbox", {"name": f"r{n}", "revert_version": rnd.randint(1, version)}), ("commit_sandbox", {"sandbox": f"r{n}"})]
            version += 1
        elif k < 0.9:
            calls.append(("explain_cell", {"cube": "Finance", "cell": rnd.choice([some(), cell("Comment", Time="Jan")])}))
        else:
            calls.append(("restart", None))
    calls += [("explain_cell", {"cube": "Finance", "cell": cell(a, Time=t)}) for a in LEAVES + ["Comment"] for t in MONTHS]
    return calls


def text_of(r):
    return json.loads(r["result"]["content"][0]["text"])


# Every commit checkpointed (a file per commit), or every few (files holding several commits, and
# cells with several entries in one file).
EVERY = ["1", "4000"]


@pytest.mark.parametrize("every", EVERY)
@pytest.mark.parametrize("seed", range(6))
def test_history_in_files_answers_as_the_reference(binary, setup, seed, every):  # noqa: F811
    from niisa_ref import mcp_server
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    d, _ = setup
    model, data = load_model_dir(d)
    py = mcp_server.Server(Api(model, data))
    engine = export_dir(d)
    # Every checkpoint is made from memory and compared with one made from the log in full (a
    # difference stops the server): Nov 27, checkpoint_from.
    env = {**os.environ, "NIISA_CHECKPOINT_BYTES": every, "NIISA_CHECKPOINT_VERIFY": "1"}
    rust = RustServer(binary, engine, durable=True, env=env)
    try:
        for i, (tool, args) in enumerate(calls_for(seed), start=1):
            if tool == "restart":
                rust.close()
                rust = RustServer(binary, engine, durable=True, env=env)
                continue
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            expected, got = py_handle(py, message), rust.handle(message)
            for r in (expected, got):
                r["result"]["content"][0]["text"] = json.dumps(ids(text_of(r)))
            try:
                same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"seed {seed} call {i}: {tool} {json.dumps(args)}\n{exc}") from None
    finally:
        rust.close()
    state = json.loads((engine / "state.json").read_text())
    assert state["history"] == {}
    hist = [x for x in state["loads"] if x.get("kind") == "history"]
    assert hist and all((engine / x["file"]).exists() for x in hist)


@pytest.mark.parametrize("every", EVERY)
@pytest.mark.parametrize("seed", range(3))
def test_activity_is_the_same_with_history_in_files(binary, setup, seed, every, tmp_path):  # noqa: F811
    """activity (Rust only): its commit list and each commit's cells, paged, and every cell's
    explain_cell with its sandbox ids as they are (the reference numbers sandboxes otherwise),
    with history files and with none."""
    d, _ = setup
    answers = []
    for bytes_ in (every, str(1 << 40)):
        engine = export_dir(d, tmp_path / f"engine-{bytes_}")
        env = {**os.environ, "NIISA_CHECKPOINT_BYTES": bytes_, "NIISA_CHECKPOINT_VERIFY": "1"}
        rust = RustServer(binary, engine, durable=True, env=env)
        got = []
        try:
            for i, (tool, args) in enumerate(calls_for(seed), start=1):
                if tool == "restart":
                    rust.close()
                    rust = RustServer(binary, engine, durable=True, env=env)
                    continue
                rust.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
            listed = text_of(rust.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "activity", "arguments": {"limit": 200}}}))
            got.append(listed)
            for a in LEAVES + ["Comment"]:
                for t in MONTHS:
                    got.append(text_of(rust.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": "explain_cell", "arguments": {"cube": "Finance", "cell": cell(a, Time=t)}}})))
            for c in listed.get("commits", []):
                for offset in (0, 1, 3):
                    page = text_of(rust.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                        "name": "activity", "arguments": {"version": c["version"], "cube": "Finance", "offset": offset, "limit": 2}}}))
                    got.append(page)
        finally:
            rust.close()
        answers.append(got)
    def strip(v):  # when each commit was made differs between the two runs
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items() if k not in ("at", "ts", "seconds")}
        return [strip(x) for x in v] if isinstance(v, list) else v
    assert strip(answers[0]) == strip(answers[1])
