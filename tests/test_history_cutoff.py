# SPDX-License-Identifier: AGPL-3.0-only
"""The history cutoff (Dec 8; the user: "even in the open source, we need to have a cutoff. We
cannot grow disk size with old commits forever"; 90 days, a hard limit in open source). At a
checkpoint, history older than the cutoff leaves the disk: the history files, load files and
set-asides that hold only older versions. Such a commit can no longer be undone, nor the model
restored to before it, and the refusal names the oldest version kept; activity still lists every
commit with its cell counts; an open sandbox keeps the history after the version it stands on;
all of it holds across restarts.

NIISA_HISTORY_DAYS=0 makes every commit old at once (it can only shorten the 90 days)."""

import json
import os
import time

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_load_data_8a6 import HEADER, cell, row, setup  # noqa: F401 (setup is a fixture)
from test_rust_server import RustServer


def call(srv, tool, args):
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    return json.loads(r["result"]["content"][0]["text"]), bool(r["result"].get("isError"))


def write(srv, account, value, **kw):
    out, err = call(srv, "write_cells", {"cube": "Finance", "cells": [{"cell": cell(account), "value": value}], **kw})
    assert not err, out
    call(srv, "describe_model", {})  # the checkpoint the commit made due comes after its answer
    time.sleep(0.02)  # the next commit's checkpoint sees this one as old (NIISA_HISTORY_DAYS=0)
    return out


def state(engine):
    return json.loads((engine / "state.json").read_text())


def history_bytes(engine):
    folder = engine / "loads"
    return sum(f.stat().st_size for f in folder.iterdir()) if folder.exists() else 0


def counts(listed):
    """Each commit's version and cell counts per cube (times differ between runs)."""
    return [(c["version"], [{k: x[k] for k in ("cube", "cells", "text_cells") if k in x} for x in c.get("cells", [])]) for c in listed["commits"]]


def run(binary, engine, imp, days):
    env = {**os.environ, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_VERIFY": "1"}
    if days is not None:
        env["NIISA_HISTORY_DAYS"] = days
    srv = RustServer(binary, engine, durable=True, env=env)
    try:
        for i, v in enumerate(["100", "200", "300"]):
            write(srv, "Sales", v)
            write(srv, "Comment", f"note {i}")
        (imp / "a.csv").write_text("\n".join([HEADER, row("Services", "25.5"), row("Materials", "7"), ""]) + "\n")
        out, err = call(srv, "load_data", {"cube": "Finance", "file": "a.csv"})
        assert not err, out
        time.sleep(0.02)
        write(srv, "Salaries", "50")
        write(srv, "Salaries", "60")
        listed, _ = call(srv, "activity", {"limit": 200})
    finally:
        srv.close()
    return listed, env


def test_old_history_leaves_the_disk_and_activity_keeps_the_commits(binary, setup, tmp_path):  # noqa: F811
    d, imp = setup
    kept_engine, cut_engine = export_dir(d, tmp_path / "kept"), export_dir(d, tmp_path / "cut")
    kept, _ = run(binary, kept_engine, imp, None)
    cut, env = run(binary, cut_engine, imp, "0")
    assert counts(cut) == counts(kept), (counts(cut), counts(kept))
    s = state(cut_engine)
    floor = s["history_floor"]
    version = s["version"]
    assert version == 9 and 7 <= floor <= version, (floor, version)
    assert "history_floor" not in state(kept_engine)
    # the disk: only history after the floor stays named, and the files are gone
    for desc in s["loads"]:
        assert (desc["to"] if desc["kind"] == "history" else desc["v"]) > floor, desc
    named = {desc["file"] for desc in s["loads"]}
    assert {f"loads/{f.name}" for f in (cut_engine / "loads").iterdir()} == named
    assert history_bytes(cut_engine) < history_bytes(kept_engine)
    # activity: the same commits and counts as with every history kept
    assert counts(cut) == counts(kept) and len(cut["commits"]) == version

    srv = RustServer(binary, cut_engine, durable=True, env=env)
    try:
        for attempt in range(2):  # before and after a restart
            out, err = call(srv, "create_sandbox", {"revert_version": 2})
            assert err and "can no longer be undone" in out["problem"] and out["valid_options"] == [str(floor + 1)], out
            out, err = call(srv, "create_sandbox", {"restore_version": floor - 1})
            assert err and "can no longer be restored" in out["problem"] and out["valid_options"] == [str(floor)], out
            page, err = call(srv, "activity", {"version": 1, "cube": "Finance"})
            assert not err and page["cells"] == [] and "not kept" in page["note"], page
            listed, _ = call(srv, "activity", {"limit": 200})
            assert listed == cut
            if floor < version:  # the versions after the floor still undo and restore
                out, err = call(srv, "create_sandbox", {"revert_version": version})
                assert not err, out
                call(srv, "discard_sandbox", {"sandbox": out["sandbox"]})
            out, err = call(srv, "create_sandbox", {"restore_version": floor})
            if floor < version:
                assert not err, out
                call(srv, "discard_sandbox", {"sandbox": out["sandbox"]})
            else:
                assert err and out["valid_options"] == ["(no history kept: every commit is older than the cutoff)"], out
            srv.close()
            srv = RustServer(binary, cut_engine, durable=True, env=env)
    finally:
        srv.close()


def test_an_open_sandbox_keeps_the_history_it_stands_on(binary, setup, tmp_path):  # noqa: F811
    d, _ = setup
    engine = export_dir(d, tmp_path / "e")
    env = {**os.environ, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_VERIFY": "1", "NIISA_HISTORY_DAYS": "0"}
    srv = RustServer(binary, engine, durable=True, env=env)
    try:
        write(srv, "Sales", "1")
        write(srv, "Sales", "2")
        sb, err = call(srv, "create_sandbox", {})
        assert not err
        stands_on = sb["context"]["base_version"]
        call(srv, "write_cells", {"sandbox": sb["sandbox"], "cube": "Finance", "cells": [{"cell": cell("Sales"), "value": "9"}]})
        for v in ["3", "4", "5"]:
            write(srv, "Sales", v)
        assert state(engine).get("history_floor", 0) <= stands_on
        # the refresh reads the commits after the sandbox's base: their history is there
        out, err = call(srv, "refresh_sandbox", {"sandbox": sb["sandbox"]})
        assert not err and out["conflicts_count"] == 1, out
        call(srv, "discard_sandbox", {"sandbox": sb["sandbox"]})
        write(srv, "Sales", "6")
        assert state(engine)["history_floor"] > stands_on
    finally:
        srv.close()


def test_the_cutoff_cannot_be_lengthened(binary, setup, tmp_path):  # noqa: F811
    """NIISA_HISTORY_DAYS above 90 keeps 90 (open source's hard limit): the refusal says so."""
    d, _ = setup
    engine = export_dir(d, tmp_path / "e")
    srv = RustServer(binary, engine, durable=True, env={**os.environ, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_HISTORY_DAYS": "0"})
    try:
        write(srv, "Sales", "1")
        write(srv, "Sales", "2")
    finally:
        srv.close()
    srv = RustServer(binary, engine, durable=True, env={**os.environ, "NIISA_HISTORY_DAYS": "100000"})
    try:
        out, err = call(srv, "create_sandbox", {"revert_version": 1})
        assert err and "older than 90 days" in out["problem"], out
    finally:
        srv.close()


def test_recent_commits_keep_their_history(binary, setup, tmp_path):  # noqa: F811
    """Older commits past the cutoff, recent ones not: the recent ones undo, the model restores to
    the floor, and explain_cell still shows the recent changes."""
    d, _ = setup
    engine = export_dir(d, tmp_path / "e")
    env = {**os.environ, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_VERIFY": "1", "NIISA_HISTORY_DAYS": str(1.0 / 86_400)}
    srv = RustServer(binary, engine, durable=True, env=env)
    try:
        for v in ["1", "2", "3"]:
            write(srv, "Sales", v)
        time.sleep(1.5)
        write(srv, "Sales", "4")
        write(srv, "Sales", "5")
        floor = state(engine)["history_floor"]
        assert floor == 3, floor
        for _ in range(2):  # before and after a restart
            out, err = call(srv, "create_sandbox", {"revert_version": 5})
            assert not err, out
            got, _ = call(srv, "read_cells", {"sandbox": out["sandbox"], "cube": "Finance", "cells": [cell("Sales")]})
            assert got["cells"][0]["value"] in ("4", "4.00", 4), got
            call(srv, "discard_sandbox", {"sandbox": out["sandbox"]})
            out, err = call(srv, "create_sandbox", {"restore_version": 3})
            assert not err, out
            call(srv, "discard_sandbox", {"sandbox": out["sandbox"]})
            out, err = call(srv, "create_sandbox", {"revert_version": 3})
            assert err and out["valid_options"] == ["4"], out
            explained, _ = call(srv, "explain_cell", {"cube": "Finance", "cell": cell("Sales")})
            assert [h["version"] for h in explained.get("history", [])][-2:] in ([4, 5], [5, 4]), explained
            srv.close()
            srv = RustServer(binary, engine, durable=True, env=env)
    finally:
        srv.close()
