# SPDX-License-Identifier: AGPL-3.0-only
"""Incremental cube files (engine/src/segments.rs, performance fix 2): a checkpoint writes the
cells it changed as a segment, not a rewrite of the cube; segments fold into the base now and
then; a segment from a checkpoint that stopped before state.json never counts.

Crash parity across restarts with segments (checkpoints at every commit, crashes after a segment
is written) is in test_rust_persist.py (CRASHES includes segment-written).
"""

import json
import os
import signal
import subprocess

from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import dumped, message, run
from test_rust_server import RustServer, hand_built_model_dir
from test_rust_server_writes import body_of


def setup(tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m")
    engine_dir = export_dir(model_dir)
    model, data = load_model_dir(model_dir)
    cube = model.cube("Finance")
    coords = sorted(data["Finance"])
    cells = [dict(cube.names(c)) for c in coords]
    return model_dir, engine_dir, cells


def server(binary, engine_dir, tmp_path, name, **env):
    e = dict(os.environ)
    e.pop("NIISA_CRASH_AT", None)
    e["NIISA_CHECKPOINT_BYTES"] = "1"  # a checkpoint after every commit
    e.update(env)
    return RustServer(binary, engine_dir, durable=True, env=e, stderr_path=tmp_path / f"{name}.txt")


def write(s, i, cell, value):
    return body_of(s.handle(message(i, "write_cells", {"cube": "Finance", "cells": [{"cell": cell, "value": value}]})))


def read(s, i, cell):
    return body_of(s.handle(message(i, "read_cells", {"cube": "Finance", "cells": [cell]})))["cells"][0]["value"]


def segments(engine_dir, ext="bin"):
    folder = engine_dir / "segments" / "Finance"
    return sorted(p.name for p in folder.glob(f"*.{ext}")) if folder.exists() else []


def magic(engine_dir):
    return (engine_dir / "Finance.bin").read_bytes()[:8]


def test_a_checkpoint_writes_a_segment_not_the_cube(binary, tmp_path):
    _, engine_dir, cells = setup(tmp_path)
    base = (engine_dir / "Finance.bin").read_bytes()
    s = server(binary, engine_dir, tmp_path, "a")
    assert write(s, 1, cells[0], "1234")["committed_version"] == 1
    s.close()
    assert segments(engine_dir) == [f"{1:020}.bin"]
    assert (engine_dir / "Finance.bin").read_bytes() == base, "the base is not rewritten"
    assert (engine_dir / "commits.log").stat().st_size == 0
    s = server(binary, engine_dir, tmp_path, "b")
    assert float(read(s, 1, cells[0])) == 1234
    s.close()
    assert float(dumped(binary, engine_dir, tmp_path, cells[0])) == 1234


def test_segments_fold_into_the_base(binary, tmp_path):
    """Past 8 segments (or a quarter of the base's cells) the cube's segments fold into a new base
    that names the last one it holds (MOLAPCU3), and they are deleted; every value survives."""
    _, engine_dir, cells = setup(tmp_path)
    s = server(binary, engine_dir, tmp_path, "a")
    want = {}
    most = 0
    for i in range(30):
        cell = cells[i % len(cells)]
        assert write(s, i, cell, str(100 + i))["committed_version"] == i + 1
        want[json.dumps(cell, sort_keys=True)] = 100 + i
        most = max(most, len(segments(engine_dir)))
    s.close()
    assert magic(engine_dir) == b"MOLAPCU3"
    assert 1 <= most <= 9, most
    s = server(binary, engine_dir, tmp_path, "b")
    for n, (k, v) in enumerate(want.items()):
        assert float(read(s, n, json.loads(k))) == v, k
    s.close()
    for k, v in list(want.items())[:3]:
        assert float(dumped(binary, engine_dir, tmp_path, json.loads(k))) == v


def test_a_cleared_cell_in_a_segment_stays_cleared(binary, tmp_path):
    _, engine_dir, cells = setup(tmp_path)
    s = server(binary, engine_dir, tmp_path, "a")
    before = read(s, 1, cells[0])
    assert before not in (None, "0")
    write(s, 2, cells[0], "0")
    s.close()
    assert segments(engine_dir)
    s = server(binary, engine_dir, tmp_path, "b")
    assert read(s, 1, cells[0]) in (None, "0", "0.00", "0.000")
    s.close()
    assert float(dumped(binary, engine_dir, tmp_path, cells[0]) or 0) == 0


def test_a_segment_past_state_json_never_counts(binary, tmp_path):
    """A checkpoint that stops after writing its segment but before state.json: the log still
    holds the commit and replays it. If the log is then cut back (niisa repair --to-version), the
    segment's cells must not come back, and the next checkpoint deletes it."""
    _, engine_dir, cells = setup(tmp_path)
    s = server(binary, engine_dir, tmp_path, "a")
    original = read(s, 1, cells[0])
    s.close()
    s = server(binary, engine_dir, tmp_path, "b", NIISA_CRASH_AT="segment-written")
    s.proc.stdin.write(json.dumps(message(1, "write_cells", {"cube": "Finance", "cells": [{"cell": cells[0], "value": "777"}]})) + "\n")
    s.proc.stdin.flush()
    s.proc.stdout.readline()
    s.proc.wait(timeout=30)
    assert s.proc.returncode == 86, (tmp_path / "b.txt").read_text()[-2000:]
    assert segments(engine_dir), "the crash left the segment"
    # The commit is in the log: a restart replays it.
    s = server(binary, engine_dir, tmp_path, "c", NIISA_CHECKPOINT_BYTES=str(10**9))
    assert float(read(s, 1, cells[0])) == 777
    s.proc.send_signal(signal.SIGKILL)
    s.proc.wait(timeout=30)
    # Cut the log back before that commit: the segment must not bring 777 back.
    run(binary, "repair", engine_dir, "--to-version", "0", "--apply")
    s = server(binary, engine_dir, tmp_path, "d", NIISA_CHECKPOINT_BYTES=str(10**9))
    assert read(s, 1, cells[0]) == original
    s.close()
    # A later checkpoint, at a later version, tidies it away and still never applies it.
    s = server(binary, engine_dir, tmp_path, "e")
    write(s, 1, cells[1], "5")
    write(s, 2, cells[2], "6")
    s.close()
    s = server(binary, engine_dir, tmp_path, "f")
    assert read(s, 1, cells[0]) == original
    s.close()


def test_load_and_compile_keep_segments(binary, tmp_path):
    """`niisa load` (adding rows) and `niisa compile` (keeping commits) read the base and its
    segments; a replacing load writes a base past every segment."""
    model_dir, engine_dir, cells = setup(tmp_path)
    s = server(binary, engine_dir, tmp_path, "a")
    write(s, 1, cells[0], "1234")
    s.close()
    assert segments(engine_dir)
    csv = tmp_path / "rows.csv"
    csv.write_text(",".join(list(cells[1]) + ["value"]) + "\n" + ",".join(list(cells[1].values()) + ["99"]) + "\n")
    run(binary, "load", engine_dir, "Finance", csv)
    assert float(dumped(binary, engine_dir, tmp_path, cells[0])) == 1234
    assert float(dumped(binary, engine_dir, tmp_path, cells[1])) == 99
    assert segments(engine_dir) == [] and magic(engine_dir) == b"MOLAPCU3"
    s = server(binary, engine_dir, tmp_path, "b")
    write(s, 1, cells[2], "4321")
    s.close()
    run(binary, "compile", model_dir, "--out", engine_dir)
    assert float(dumped(binary, engine_dir, tmp_path, cells[2])) == 4321
    run(binary, "load", engine_dir, "Finance", csv, "--replace")
    assert dumped(binary, engine_dir, tmp_path, cells[2]) is None
    assert float(dumped(binary, engine_dir, tmp_path, cells[1])) == 99
    s = server(binary, engine_dir, tmp_path, "c")
    assert read(s, 1, cells[2]) in (None, "0", "0.00", "0.000")
    s.close()


def test_text_goes_to_segments_too(binary, tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m", "fixed(3)", text=True)
    engine_dir = export_dir(model_dir)
    model, data = load_model_dir(model_dir)
    cube = model.cube("Finance")
    leaves = list({json.dumps({**dict(cube.names(c)), "Account": "Comment"}, sort_keys=True) for c in data["Finance"]})
    comments = [json.loads(x) for x in sorted(leaves)][:9]
    assert len(comments) == 9
    cell = comments[-1]
    s = server(binary, engine_dir, tmp_path, "a")
    for i, c in enumerate(comments[:8]):  # a base of 8 texts (each of these folds: the base is smaller)
        write(s, i, c, f"note {i}")
    write(s, 10, cell, "first note")
    write(s, 11, cell, "second, note")
    s.close()
    assert segments(engine_dir, "text"), "two one-cell segments stay beside a base of 8"
    s = server(binary, engine_dir, tmp_path, "b")
    assert read(s, 1, cell) == "second, note"
    write(s, 2, cell, "")
    s.close()
    s = server(binary, engine_dir, tmp_path, "c")
    assert read(s, 1, cell) in (None, "")
    assert read(s, 2, comments[3]) == "note 3"
    s.close()


def test_repeated_checkpoints_do_not_grow_the_base(binary, tmp_path):
    """The point of segments: one-cell commits on a cube leave its base alone between folds."""
    _, engine_dir, cells = setup(tmp_path)
    s = server(binary, engine_dir, tmp_path, "a")
    rewrites = 0
    last = os.stat(engine_dir / "Finance.bin").st_mtime_ns
    for i in range(20):
        write(s, i, cells[0], str(i + 1))
        now = os.stat(engine_dir / "Finance.bin").st_mtime_ns
        rewrites += now != last
        last = now
    s.close()
    assert rewrites <= 20 // 4, rewrites  # folds only (a quarter of a tiny base: often, but not every commit)
    assert subprocess.run([str(binary), "dump", str(engine_dir), "Finance", str(tmp_path / "d.csv")]).returncode == 0


def test_a_start_streams_the_base_and_segments_as_inserting_did(binary, tmp_path):
    """Item 5 (Dec 13): a start fills a cube's store from its base and segments streamed in key
    order (cleared cells, overwritten cells, cells new in a segment, after folds and between
    them); NIISA_START_INSERT=1 reads and inserts them as before. Every cell reads the same."""
    _, engine_dir, cells = setup(tmp_path)
    s = server(binary, engine_dir, tmp_path, "a")
    n = 0
    for i in range(13):  # folds past 8 segments, then segments after the new base
        n += 1
        cell = cells[(i * 5) % len(cells)]
        assert "committed_version" in write(s, n, cell, "0" if i % 4 == 3 else str(100 + i))
    s.close()
    assert segments(engine_dir), "segments after the last fold"
    got = {}
    for mode in ("0", "1"):
        s = server(binary, engine_dir, tmp_path, f"start{mode}", NIISA_START_INSERT=mode)
        got[mode] = [read(s, j + 1, c) for j, c in enumerate(cells)]
        s.close()
    assert got["0"] == got["1"]
