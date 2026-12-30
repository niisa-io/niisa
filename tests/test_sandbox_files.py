# SPDX-License-Identifier: AGPL-3.0-only
"""Durable sandboxes (docs/durable-sandboxes.md), build steps 1 and 1b: open sandboxes come back after
a kill, as their last whole call left them, on the base as at their own version; committed and
discarded ones do not."""

import json
import signal
import time

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, hand_built_model_dir
from test_rust_server_writes import body_of

CELL = {"Entity": "AU01", "Account": "Sales", "Department": "Sales Dept", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}


class Box:
    def __init__(self, binary, tmp):
        self.binary, self.tmp, self.i = binary, tmp, 0
        self.engine = export_dir(hand_built_model_dir(tmp / "m"))
        self.start()

    def start(self):
        self.i += 1
        self.s = RustServer(self.binary, self.engine, durable=True, stderr_path=self.tmp / f"e{self.i}.txt")

    def kill(self):
        self.s.proc.send_signal(signal.SIGKILL)
        self.s.proc.wait(timeout=30)

    def call(self, tool, args):
        self.i += 1
        return body_of(self.s.handle({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}}))

    def value(self, sandbox=None, cell=CELL):
        args = {"cube": "Finance", "cells": [cell]}
        if sandbox:
            args["sandbox"] = sandbox
        v = self.call("read_cells", args)["cells"][0]["value"]
        return None if v is None else float(v)

    def write(self, sandbox, value, op_id=None, cell=CELL):
        args = {"sandbox": sandbox, "cube": "Finance", "cells": [{"cell": cell, "value": value}]}
        if op_id:
            args["op_id"] = op_id
        return self.call("write_cells", args)

    def files(self):
        d = self.engine / "sandboxes"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_open_sandboxes_come_back_after_a_kill(binary, tmp_path):  # noqa: F811
    b = Box(binary, tmp_path)
    base = b.value()
    a = b.call("create_sandbox", {"name": "plan a"})["sandbox"]
    c = b.call("create_sandbox", {})["sandbox"]
    first = b.write(a, "111", op_id="w1")
    b.write(a, "222")
    b.write(c, "7")
    spread = b.call("write_cells", {"sandbox": c, "cube": "Finance", "cells": [{"cell": {**CELL, "Account": "Revenue"}, "value": "600"}], "spread": "equal"})
    assert "error" not in spread, spread
    values = {s: b.value(s) for s in (a, c)}
    assert values[a] == 222 and values[c] == 300  # the spread gave c's cell 600 / 2
    before = {s: b.call("diff_sandbox", {"sandbox": s}) for s in (a, c)}
    reads = {s: b.call("read_slice", {"cube": "Finance", "sandbox": s, "rows": {"dimension": "Account", "parent": "Revenue"}, "columns": {"dimension": "Time"}}) for s in (a, c)}
    b.kill()
    b.start()
    assert {s: b.value(s) for s in (a, c)} == values and b.value() == base
    for s in (a, c):
        assert b.call("diff_sandbox", {"sandbox": s}) == before[s]
        assert b.call("read_slice", {"cube": "Finance", "sandbox": s, "rows": {"dimension": "Account", "parent": "Revenue"}, "columns": {"dimension": "Time"}}) == reads[s]
    # by name too, and a retried op_id gives the first answer again
    assert b.value("plan a") == 222
    retried = b.write(a, "111", op_id="w1")
    assert retried.pop("replayed") is True and retried == first
    # the spread pattern came back: last_pattern repeats it
    again = b.call("write_cells", {"sandbox": c, "cube": "Finance", "cells": [{"cell": {**CELL, "Account": "Revenue"}, "value": "900"}], "spread": "last_pattern"})
    assert "error" not in again, again
    # new sandboxes get new numbers
    new = b.call("create_sandbox", {})["sandbox"]
    assert new not in (a, c)
    # committed and discarded: their files go, and they do not come back
    assert b.call("commit_sandbox", {"sandbox": a})["version"] == 1
    b.call("discard_sandbox", {"sandbox": new})
    # (a committed sandbox's file goes off the call's path, within a second; a discarded one at once)
    assert f"{new}.log" not in b.files()
    time.sleep(1.5)
    assert b.files() == [f"{c}.log"]
    c_seen = (b.value(c), b.call("diff_sandbox", {"sandbox": c}))
    b.kill()
    b.start()
    assert b.value() == 222
    assert "error" in b.call("diff_sandbox", {"sandbox": a}) and "error" in b.call("diff_sandbox", {"sandbox": new})
    # c branched at version 0 and the base is at 1 now: back on version 0 (build step 1b)
    assert (b.value(c), b.call("diff_sandbox", {"sandbox": c})) == c_seen and c_seen[0] == 450
    b.s.close()


def test_sandboxes_on_a_base_that_moved_on_come_back_exactly(binary, tmp_path):  # noqa: F811
    """Build step 1b: sandboxes standing on older versions of the base come back reading the base
    as at their own versions (totals and rules too), spread patterns as they saw them; a refresh
    then brings them onto the base as it is."""
    b = Box(binary, tmp_path)
    feb, mar = {**CELL, "Time": "Feb"}, {**CELL, "Account": "Revenue", "Time": "Feb"}
    slice_of = lambda s: b.call("read_slice", {"cube": "Finance", "sandbox": s, "rows": {"dimension": "Account", "parent": "Revenue"}, "columns": {"dimension": "Time"}})
    old = b.call("create_sandbox", {"name": "old"})["sandbox"]  # on version 0
    b.write(old, "5", cell=feb)
    x = b.call("create_sandbox", {})["sandbox"]
    b.write(x, "100")
    assert "error" not in b.call("write_cells", {"sandbox": x, "cube": "Finance", "cells": [{"cell": mar, "value": "600"}], "spread": "equal"})
    assert b.call("commit_sandbox", {"sandbox": x})["version"] == 1
    mid = b.call("create_sandbox", {"name": "mid"})["sandbox"]  # on version 1
    b.write(mid, "9", cell=feb)
    y = b.call("create_sandbox", {})["sandbox"]
    b.write(y, "55")
    assert b.call("commit_sandbox", {"sandbox": y})["version"] == 2
    seen = {s: (slice_of(s), b.value(s), b.value(s, feb), b.call("diff_sandbox", {"sandbox": s})) for s in (old, mid)}
    assert seen[old][1] == 1000 and seen[mid][1] == 100  # each reads the base as at its own version
    # no pattern at version 0, so old cannot repeat one
    repeat = {"sandbox": old, "cube": "Finance", "cells": [{"cell": mar, "value": "900"}], "spread": "last_pattern"}
    refused = b.call("write_cells", repeat)
    assert "error" in refused, refused
    base_now = (slice_of(None), b.value())
    b.kill()
    b.start()
    for s in (old, mid):
        assert (slice_of(s), b.value(s), b.value(s, feb), b.call("diff_sandbox", {"sandbox": s})) == seen[s], s
    assert (slice_of(None), b.value()) == base_now  # and the base is as it was
    assert b.call("write_cells", repeat) == refused
    log = (tmp_path / f"e{b.i - 0}.txt")
    assert any("sandboxes_rewound" in p.read_text() for p in tmp_path.glob("e*.txt")), log
    # again after a second stop, now that the files were written whole at the start
    b.kill()
    b.start()
    assert b.value(old) == 1000 and b.value(mid) == 100 and b.value() == 55
    # a refresh brings old onto the base as it is, keeping its own write
    r = b.call("refresh_sandbox", {"sandbox": old})
    assert "error" not in r, r
    assert b.value(old) == 55 and b.value(old, feb) == 5
    done = b.call("commit_sandbox", {"sandbox": old, "keep_mine": True})  # its Feb write wins over the spread committed since
    assert done.get("version") == 3, done
    assert b.value(None, feb) == 5 and b.value(mid) == 100
    b.s.close()


def test_a_torn_last_record_is_dropped(binary, tmp_path):  # noqa: F811
    b = Box(binary, tmp_path)
    a = b.call("create_sandbox", {})["sandbox"]
    b.write(a, "5")
    b.write(a, "6")
    b.kill()
    path = b.engine / "sandboxes" / f"{a}.log"
    lines = path.read_bytes().splitlines(keepends=True)
    assert len(lines) == 3, lines
    path.write_bytes(b"".join(lines[:2]) + lines[2][: len(lines[2]) // 2])
    b.start()
    assert b.value(a) == 5
    # written whole again at the start: one record, no torn end
    assert len(path.read_bytes().splitlines()) == 1
    b.s.close()


def test_a_commit_cut_short_before_its_file_went(binary, tmp_path):  # noqa: F811
    """The commit is in the log but the stop came before the sandbox's file was removed: the
    sandbox does not come back (its commit names it)."""
    b = Box(binary, tmp_path)
    a = b.call("create_sandbox", {})["sandbox"]
    b.write(a, "5")
    path = b.engine / "sandboxes" / f"{a}.log"
    kept = path.read_bytes()
    b.call("commit_sandbox", {"sandbox": a})
    b.kill()
    path.write_bytes(kept)
    b.start()
    assert "error" in b.call("diff_sandbox", {"sandbox": a})
    assert b.value() == 5
    assert not path.exists()
    b.s.close()


def test_a_memory_only_server_writes_no_files(binary, tmp_path):  # noqa: F811
    engine = export_dir(hand_built_model_dir(tmp_path / "m"))
    s = RustServer(binary, engine)
    s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "create_sandbox", "arguments": {}}})
    assert not (engine / "sandboxes").exists()
    s.close()
    json.dumps({})


def test_sandboxes_that_changed_structure_come_back(binary, tmp_path):  # noqa: F811
    """Build step 2: a sandbox with structure changes (a new element, a subset) gets its own model
    and engine again at the start, with its writes to them, on a base that moved on or not."""
    b = Box(binary, tmp_path)
    s = b.call("create_sandbox", {"name": "restructure"})["sandbox"]
    assert "error" not in b.call("add_elements", {"sandbox": s, "dimension": "Account", "elements": ["Bonus"], "under": "Revenue"})
    assert "error" not in b.call("save_subset", {"sandbox": s, "dimension": "Account", "name": "Mine", "definition": {"picklist": {"elements": ["Sales", "Bonus"]}}})
    bonus = {**CELL, "Account": "Bonus"}
    b.write(s, "40", cell=bonus)
    b.write(s, "6")
    # a plain one beside it, and a commit after both opened
    t = b.call("create_sandbox", {})["sandbox"]
    b.write(t, "9", cell={**CELL, "Time": "Feb"})
    y = b.call("create_sandbox", {})["sandbox"]
    b.write(y, "55")
    assert b.call("commit_sandbox", {"sandbox": y})["version"] == 1
    slice_of = lambda x: b.call("read_slice", {"cube": "Finance", "sandbox": x, "rows": {"dimension": "Account", "parent": "Revenue"}, "columns": {"dimension": "Time"}})
    seen = {x: (slice_of(x), b.call("diff_sandbox", {"sandbox": x})) for x in (s, t)}
    subset = b.call("describe_model", {"sandbox": s})
    assert b.value(s, bonus) == 40 and b.value(s) == 6
    b.kill()
    b.start()
    for x in (s, t):
        assert (slice_of(x), b.call("diff_sandbox", {"sandbox": x})) == seen[x], x
    assert b.call("describe_model", {"sandbox": s}) == subset
    assert b.value(s, bonus) == 40 and b.value() == 55
    assert "error" in b.call("read_cells", {"cube": "Finance", "cells": [bonus]})  # not in the base
    # a second stop, then commit: the new element and its value reach the base
    b.kill()
    b.start()
    assert "error" not in b.call("refresh_sandbox", {"sandbox": s})
    done = b.call("commit_sandbox", {"sandbox": s, "keep_mine": True})  # its Sales write wins over the commit since
    assert "error" not in done, done
    assert b.value(None, bonus) == 40 and b.value() == 6
    b.s.close()


def test_sandboxes_on_a_base_whose_structure_changed_come_back_refreshed(binary, tmp_path):  # noqa: F811
    """Build step 3: when the base's structure changes while a sandbox is open, its file keeps its
    cells by name; at the next start it comes back on the base as it is then, as a refresh would
    put it, its own structure changes made again; cells that no longer exist are dropped and
    the log says so."""
    b = Box(binary, tmp_path)
    feb = {**CELL, "Time": "Feb"}
    s = b.call("create_sandbox", {"name": "plain"})["sandbox"]
    b.write(s, "6")
    b.write(s, "8", cell=feb)
    own = b.call("create_sandbox", {"name": "own"})["sandbox"]
    assert "error" not in b.call("add_elements", {"sandbox": own, "dimension": "Account", "elements": ["Mine"], "under": "Revenue"})
    mine = {**CELL, "Account": "Mine"}
    b.write(own, "3", cell=mine)
    # the base changes structure after both opened, then data
    x = b.call("create_sandbox", {})["sandbox"]
    assert "error" not in b.call("add_elements", {"sandbox": x, "dimension": "Account", "elements": ["Extra"], "under": "Revenue"})
    b.write(x, "50", cell={**CELL, "Account": "Extra"})
    v = b.call("commit_sandbox", {"sandbox": x})
    assert v.get("version") == 1, v
    y = b.call("create_sandbox", {})["sandbox"]
    b.write(y, "7", cell={**CELL, "Time": "Feb", "Account": "Extra"})
    assert b.call("commit_sandbox", {"sandbox": y})["version"] == 2
    before = (b.value(s), b.value(s, feb), b.value(own, mine))
    assert before == (6, 8, 3)
    b.kill()
    b.start()
    assert (b.value(s), b.value(s, feb), b.value(own, mine)) == before
    extra = {**CELL, "Account": "Extra"}
    for sid in (s, own):
        d = b.call("diff_sandbox", {"sandbox": sid})
        assert d["context"]["branched_at_version"] == 2, d["context"]  # on the base as it is now
        assert b.value(sid, extra) == 50 and b.value(sid, {**extra, "Time": "Feb"}) == 7
    refreshed = [json.loads(line) for line in (b.engine / "logs" / "niisa.log").read_text().splitlines() if "sandbox_refreshed_at_restore" in line]
    assert sorted(e["sandbox"] for e in refreshed) == sorted([s, own]) and all(e["from_version"] == 0 and e["to_version"] == 2 for e in refreshed)
    # both commit, the own element reaching the base
    assert b.call("commit_sandbox", {"sandbox": s})["version"] == 3
    done = b.call("commit_sandbox", {"sandbox": own})
    assert done.get("version") == 4, done
    assert b.value(None, mine) == 3 and b.value() == 6 and b.value(None, extra) == 50
    b.s.close()


def test_a_sandbox_refreshed_at_restore_keeps_the_overwrite_warning(binary, tmp_path):  # noqa: F811
    """Step 3: a sandbox brought onto a base whose structure changed is refreshed by the engine's
    own refresh, so a cell others changed since is flagged (commit needs keep_mine), and a write
    to an element deleted since is dropped, not sent to a new element of the same name."""
    b = Box(binary, tmp_path)
    w = b.call("create_sandbox", {})["sandbox"]
    assert "error" not in b.call("add_elements", {"sandbox": w, "dimension": "Account", "elements": ["Temp"], "under": "Revenue"})
    assert b.call("commit_sandbox", {"sandbox": w})["version"] == 1
    temp = {**CELL, "Account": "Temp"}
    s = b.call("create_sandbox", {})["sandbox"]
    b.write(s, "6")  # others change this cell below
    b.write(s, "4", cell=temp)  # Temp is deleted and made again below
    b.write(s, "3", cell={**CELL, "Time": "Feb"})  # Feb is renamed Febr below: the write follows it
    x = b.call("create_sandbox", {})["sandbox"]
    b.write(x, "99")
    assert "error" not in b.call("add_elements", {"sandbox": x, "dimension": "Account", "elements": ["Extra"], "under": "Revenue"})
    assert b.call("commit_sandbox", {"sandbox": x})["version"] == 2
    y = b.call("create_sandbox", {})["sandbox"]
    gone = b.call("delete_element", {"sandbox": y, "dimension": "Account", "element": "Temp"})
    assert "error" not in gone, gone
    renamed = b.call("rename", {"sandbox": y, "kind": "element", "dimension": "Time", "from": "Feb", "to": "Febr"})
    assert "error" not in renamed, renamed
    assert b.call("commit_sandbox", {"sandbox": y}).get("version") == 3
    z = b.call("create_sandbox", {})["sandbox"]
    assert "error" not in b.call("add_elements", {"sandbox": z, "dimension": "Account", "elements": ["Temp"], "under": "Revenue"})
    assert b.call("commit_sandbox", {"sandbox": z}).get("version") == 4
    b.kill()
    b.start()
    assert b.value(s) == 6 and not b.value(s, temp)  # the old Temp write is not on the new Temp
    assert b.value(s, {**CELL, "Time": "Febr"}) == 3
    refused = b.call("commit_sandbox", {"sandbox": s})
    assert "error" in refused and "keep_mine" in json.dumps(refused), refused
    done = b.call("commit_sandbox", {"sandbox": s, "keep_mine": True})
    assert "error" not in done, done
    assert b.value() == 6 and not b.value(None, temp)
    b.s.close()
