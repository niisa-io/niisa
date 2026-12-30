# SPDX-License-Identifier: AGPL-3.0-only
"""Durable commits (engine/src/persist.rs): every acknowledged commit survives a restart or a crash.

- Restart parity: the write-parity script runs against a durable Rust server and the Python
  reference, with the Rust server stopped, killed or crashed at chosen points (mid log record,
  after logging but before replying, mid checkpoint) and restarted, repeatedly. A commit in flight
  at a crash may or may not have survived (the base version says which); the reference then
  applies it or not, drops its open sandboxes as the restarted server has, and every later call
  must match exactly.
- Heavy writes then a crash (the planning-cycle case): many large commits to a large cube, a
  hard kill, a restart. Every edit must be visible in the first answers after the restart, and
  the replay must be fast enough that the largest log a checkpoint allows replays within the
  recovery budget.
- The command line: dump sees commits still in the log, compile keeps commits (or discards them when told),
  load checkpoints first, one writer per directory, a corrupt log or a changed model stops the
  server instead of serving wrong numbers.
"""

import json
import os
import random
import shutil
import signal
import subprocess
import time

import pytest

from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from niisa_ref.generator import generate
from test_rust_engine import SLOW, binary, top  # noqa: F401 (binary is a fixture)
from test_rust_server import RustServer, hand_built_model_dir, py_handle, same
from test_rust_server_writes import Script, body_of

# A restart must be serving again within this many seconds of replay, for the largest log a
# checkpoint allows (persist.rs CHECKPOINT_BYTES).
RECOVERY_BUDGET_S = 60
CHECKPOINT_BYTES = 64 << 20


def message(i, tool, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}


def committing(tool, args):
    return tool == "commit_sandbox" or tool == "write_cells" and not args.get("sandbox")


def recovery_line(path):
    for line in open(path):
        if line.startswith('{"recovery"'):
            return json.loads(line)["recovery"]
    raise AssertionError(open(path).read()[-2000:])


class Durable:
    """A durable Rust server and the reference, kept in step across restarts."""

    def __init__(self, binary, model_dir, seed, tmp):
        model, data = load_model_dir(model_dir)
        self.binary, self.tmp = binary, tmp
        self.engine_dir = export_dir(model_dir)
        self.api = Api(model, data)
        self.py = mcp_server.Server(self.api)
        self.script = Script(model, data, random.Random(seed))
        self.rng = random.Random(seed + 1000)
        self.rust = None
        self.i = 0
        self.restarts = {}

    def start(self, crash=None, checkpoint_bytes=None):
        env = dict(os.environ, NIISA_AUDIT="1")  # the plain check, after each sweep (docs/plain-check.md)
        env.pop("NIISA_CRASH_AT", None)
        if crash:
            env["NIISA_CRASH_AT"] = crash
        if checkpoint_bytes:
            env["NIISA_CHECKPOINT_BYTES"] = str(checkpoint_bytes)
        self.stderr = self.tmp / f"stderr-{self.i}.txt"
        self.rust = RustServer(self.binary, self.engine_dir, durable=True, env=env, stderr_path=self.stderr)

    def call(self, tool, args):
        """Both servers, compared. None when the Rust server ended during the call."""
        self.i += 1
        msg = message(self.i, tool, args)
        try:
            self.rust.proc.stdin.write(json.dumps(msg) + "\n")
            self.rust.proc.stdin.flush()
        except BrokenPipeError:
            # A crash point in the checkpoint after the last call's answer (made after the
            # answer, as the socket server does): this call never reached the server.
            return None
        line = self.rust.proc.stdout.readline()
        if not line:
            return None
        got, expected = json.loads(line), py_handle(self.py, msg)
        try:
            if "result" in expected and "result" in got:
                assert expected["result"]["isError"] == got["result"]["isError"], (expected, got)
                same(body_of(expected), body_of(got))
            else:
                same(expected, got)
        except AssertionError as exc:
            raise AssertionError(f"call {self.i}: {tool} {json.dumps(args)}\n{exc}") from None
        self.script.observe(tool, args, body_of(expected))
        return got

    def rust_only(self, tool, args):
        self.i += 1
        return body_of(self.rust.handle(message(self.i, tool, args)))

    def probe(self):
        """A sandbox from the restarted server. A crash point can fire in the checkpoint a server
        makes as it starts; then start it once more, unarmed."""
        self.i += 1
        self.rust.proc.stdin.write(json.dumps(message(self.i, "create_sandbox", {"name": "probe"})) + "\n")
        self.rust.proc.stdin.flush()
        line = self.rust.proc.stdout.readline()
        if line:
            return body_of(json.loads(line))
        self.rust.proc.wait(timeout=30)
        assert self.rust.proc.returncode == 86, open(self.stderr).read()[-2000:]
        self.restarts["crashed_starting"] = self.restarts.get("crashed_starting", 0) + 1
        self.start()
        return self.rust_only("create_sandbox", {"name": "probe"})

    def after_restart(self, in_flight):
        """Bring the reference to what the restarted server holds."""
        probe = self.probe()
        version = probe["context"]["base_version"]
        if in_flight is not None and version == self.script.version + 1:
            tool, args = in_flight
            assert committing(tool, args), (tool, version, self.script.version)
            self.i += 1
            self.script.observe(tool, args, body_of(py_handle(self.py, message(self.i, tool, args))))
            self.restarts["in_flight_kept"] = self.restarts.get("in_flight_kept", 0) + 1
        elif in_flight is not None and committing(*in_flight):
            self.restarts["in_flight_lost"] = self.restarts.get("in_flight_lost", 0) + 1
        assert version == self.script.version, ("base version after restart", version, self.script.version)
        if in_flight is not None and in_flight[0] == "commit_sandbox" and in_flight[1].get("sandbox") in self.api.sandboxes:
            # A commit cut short after it refreshed its sandbox and refused for a clash (8a.5c): the
            # refresh was answered to no one but the sandbox's file kept it. The reference runs it too.
            sid = in_flight[1]["sandbox"]
            got = self.rust_only("diff_sandbox", {"sandbox": sid})
            if "error" not in got and got["context"]["branched_at_version"] != self.api.sandboxes[sid].base_version:
                tool, args = in_flight
                self.i += 1
                self.script.observe(tool, args, body_of(py_handle(self.py, message(self.i, tool, args))))
                self.restarts["in_flight_refreshed"] = self.restarts.get("in_flight_refreshed", 0) + 1
        # Durable sandboxes (docs/durable-sandboxes.md): a sandbox the restarted server brought
        # back stays open in the reference too, and the calls after compare it; one it did not
        # (its base moved on, which step 1b restores) is discarded in the reference as well.
        for sid in list(self.api.sandboxes):
            # (private sandboxes a failed direct write leaves open in the reference only, never
            # opened by the script, are discarded there)
            back = sid in self.script.open and "error" not in self.rust_only("diff_sandbox", {"sandbox": sid})
            same_base = self.api.sandboxes[sid].base_version == version
            # Durable sandboxes: every open one comes back, on its own base version even when the base
            # moved on since (step 1b: the base's view at that version rebuilt from the history), unless
            # structure changed (its own, or the base's since it opened). The reads and commits that
            # follow are checked against the reference, which kept it all along.
            assert back <= (sid in self.script.open), ("restored but not open", sid)
            if same_base and sid in self.script.open:
                assert back, ("not restored", sid, "base version", self.api.sandboxes[sid].base_version, version)
            if back:
                self.restarts["sandboxes_back"] = self.restarts.get("sandboxes_back", 0) + 1
                if not same_base:
                    self.restarts["moved_back"] = self.restarts.get("moved_back", 0) + 1
                continue
            self.i += 1
            body = body_of(py_handle(self.py, message(self.i, "discard_sandbox", {"sandbox": sid})))
            if sid in self.script.open:
                self.script.observe("discard_sandbox", {"sandbox": sid}, body)
        assert all(sid in self.api.sandboxes for sid in self.script.open), self.script.open
        # Sandbox numbers continue after the block the log reserved; follow them.
        number = int(probe["sandbox"][2:])
        assert number >= self.api._next, (probe["sandbox"], self.api._next)
        self.api._next = number + 1
        self.rust_only("discard_sandbox", {"sandbox": probe["sandbox"]})

    def segment(self, calls, stop):
        """Run calls, then stop the server: 'close', 'kill' (between or during calls) or a crash
        point already armed at start. Returns the call in flight when it ended, if any."""
        for _ in range(calls):
            tool, args = self.script.next()
            if stop == "kill-during" and committing(tool, args) and self.rng.random() < 0.3:
                self.i += 1
                self.rust.proc.stdin.write(json.dumps(message(self.i, tool, args)) + "\n")
                self.rust.proc.stdin.flush()
                time.sleep(self.rng.choice([0, 0.0005, 0.002, 0.01]))
                self.rust.proc.send_signal(signal.SIGKILL)
                self.rust.proc.wait(timeout=30)
                return (tool, args)
            if self.call(tool, args) is None:
                self.rust.proc.wait(timeout=30)
                assert self.rust.proc.returncode == 86, open(self.stderr).read()[-2000:]
                return (tool, args)
        if stop == "close":
            self.rust.close()
        else:
            self.rust.proc.send_signal(signal.SIGKILL)
            self.rust.proc.wait(timeout=30)
        return None

    def sweep(self):
        for tool, args in self.script.sweep():
            self.call(tool, args)


CRASHES = ["after-log", "log-partial", "checkpoint-bin", "segment-written", "checkpoint-state"]


def run_restarts(binary, model_dir, seed, tmp, segments):
    d = Durable(binary, model_dir, seed, tmp)
    rng = random.Random(seed)
    stops = {}
    for n in range(segments):
        stop = rng.choice(["close", "kill", "kill-during"] + CRASHES * 2)
        crash = f"{stop}:{rng.randint(1, 4)}" if stop in CRASHES else None
        # Checkpoints often (every commit, or every few) or never, so crashes land in them.
        d.start(crash=crash, checkpoint_bytes=rng.choice([1, 3000, 10**9]))
        if n:
            d.after_restart(in_flight)
            d.sweep()
            audit(d)
        in_flight = d.segment(rng.randint(40, 120), stop)
        stops[stop] = stops.get(stop, 0) + 1
        if in_flight is not None:
            stops["ended_in_a_call"] = stops.get("ended_in_a_call", 0) + 1
    d.start()
    d.after_restart(in_flight)
    d.sweep()
    audit(d)
    d.rust.close()
    return d, stops


def audit(d):
    """The plain check on the server's live state: every cell worked out again independently."""
    report = d.rust_only("audit", {"sample": 200})
    assert report.get("ok"), json.dumps(report.get("first_mismatches", report))[:3000]


@pytest.mark.parametrize("seed,graph", [(31, False), (32, True), (33, False)])
def test_commits_survive_restarts_and_crashes(binary, tmp_path, seed, graph):
    d, stops = run_restarts(binary, hand_built_model_dir(tmp_path / "m", "fixed(3)", graph), seed, tmp_path, 14)
    # Guard against a vacuous pass: commits happened and crashes cut some of them.
    assert d.script.version >= 20, d.script.version
    assert stops.get("ended_in_a_call", 0) >= 3, stops
    # and open sandboxes came back across stops, then read and committed as without one
    assert d.restarts.get("sandboxes_back", 0) >= 3, d.restarts
    assert d.restarts.get("moved_back", 0) >= 1, d.restarts  # some on a base that moved on since (step 1b)


@pytest.mark.parametrize("seed,graph", [(34, False), (35, True)])
def test_text_survives_restarts_and_crashes(binary, tmp_path, seed, graph):
    """Text cells through the commit log (format 2), replay, checkpoints into <Cube>.text, and crashes."""
    d, stops = run_restarts(binary, hand_built_model_dir(tmp_path / "m", "fixed(3)", graph, text=True), seed, tmp_path, 14)
    assert d.script.version >= 20, d.script.version
    assert stops.get("ended_in_a_call", 0) >= 3, stops
    assert sum(1 for _, cell, _ in d.script.written if cell.get("Account") == "Comment") >= 10


@pytest.mark.parametrize("seed,graph", [(36, False), (37, True)])
def test_attributes_survive_restarts_and_crashes(binary, tmp_path, seed, graph):
    """Attribute values (numbers and text, totals included) through the log, replay and
    checkpoints, and aliases resolving again after every restart."""
    d, stops = run_restarts(binary, hand_built_model_dir(tmp_path / "m", "fixed(3)", graph, attributes=True), seed, tmp_path, 14)
    assert d.script.version >= 20, d.script.version
    assert stops.get("ended_in_a_call", 0) >= 3, stops
    assert sum(1 for cube, _, _ in d.script.written if cube == "#_Entity") >= 10


@pytest.mark.parametrize("seed", [41, 42])
def test_commits_survive_restarts_generated(binary, tmp_path, seed):
    generate("tiny", tmp_path / "m", seed=13)
    d, stops = run_restarts(binary, tmp_path / "m", seed, tmp_path, 10)
    assert d.script.version >= 10, (d.script.version, stops)


@SLOW
def test_commits_survive_restarts_generated_30k(binary, tmp_path):
    """Crash parity on a model large enough for multi-chunk cubes, indexed scans and big spreads."""
    generate("standard", tmp_path / "m", cells=30_000, seed=13)
    d, stops = run_restarts(binary, tmp_path / "m", 43, tmp_path, 10)
    assert d.script.version >= 10, (d.script.version, stops)
    assert stops.get("ended_in_a_call", 0) >= 2, stops


# ----- heavy writes, then a crash ---------------------------------------------------------------

def heavy_writes_then_crash(binary, tmp_path, cells, calls, per_call):
    generate("standard", tmp_path / "m", cells=cells, seed=5)
    model, data = load_model_dir(tmp_path / "m")
    engine_dir = export_dir(tmp_path / "m")
    cube = max(model.cubes.values(), key=lambda c: len(data.get(c.name, {})))
    inputs = sorted(data[cube.name])
    rng = random.Random(7)
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "first.txt")
    i, latencies, written = 0, [], {}
    for _ in range(calls):
        batch = rng.sample(inputs, per_call)
        items = [{"cell": dict(cube.names(c)), "value": str(rng.randint(-10**6, 10**6))} for c in batch]
        i += 1
        t = time.perf_counter()
        body = body_of(server.handle(message(i, "write_cells", {"cube": cube.name, "cells": items})))
        latencies.append(time.perf_counter() - t)
        assert "committed_version" in body, body
        for c, item in zip(batch, items):
            written[c] = item["value"]
    # A few totals over the edited cells, as users would look at them.
    tops = []
    for k, c in enumerate(rng.sample(sorted(written), min(20, len(written)))):
        p = k % len(cube.dims)
        tops.append(dict(cube.names(tuple(top(d, e) if q == p else e for q, (d, e) in enumerate(zip(cube.dims, c))))))
    i += 1
    before = body_of(server.handle(message(i, "read_cells", {"cube": cube.name, "cells": tops})))["cells"]
    # The crash: no shutdown, no flush, mid planning cycle.
    server.proc.send_signal(signal.SIGKILL)
    server.proc.wait(timeout=30)
    log_bytes = (engine_dir / "commits.log").stat().st_size

    start = time.perf_counter()
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "second.txt")
    # The first answer comes only after the replay: no window where users see old numbers.
    i += 1
    after = body_of(server.handle(message(i, "read_cells", {"cube": cube.name, "cells": tops})))["cells"]
    serving_s = time.perf_counter() - start
    assert after == before
    keys = sorted(written)
    for n in range(0, len(keys), 500):
        chunk = keys[n:n + 500]
        i += 1
        got = body_of(server.handle(message(i, "read_cells", {"cube": cube.name, "cells": [dict(cube.names(c)) for c in chunk]})))["cells"]
        for c, cell in zip(chunk, got):
            assert cell["value"] is not None and float(cell["value"]) == float(written[c]), (c, cell, written[c])
    server.close()
    rec = recovery_line(tmp_path / "second.txt")
    assert rec["commits_replayed"] == calls and rec["cells_replayed"] == calls * per_call, rec

    # Cost of the same start with nothing to replay: checkpoint, then start again.
    subprocess.run([str(binary), "checkpoint", str(engine_dir)], check=True, capture_output=True)
    plain = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "third.txt")
    i += 1
    assert body_of(plain.handle(message(i, "read_cells", {"cube": cube.name, "cells": tops})))["cells"] == before
    plain.close()
    base = recovery_line(tmp_path / "third.txt")
    assert base["commits_replayed"] == 0

    replay_s = max(rec["start_to_serving_seconds"] - base["start_to_serving_seconds"], rec["read_log_seconds"], 1e-3)
    bytes_per_cell = log_bytes / rec["cells_replayed"]
    worst_cells = CHECKPOINT_BYTES / bytes_per_cell
    worst_replay_s = worst_cells / (rec["cells_replayed"] / replay_s)
    report = {"cube_cells": len(inputs), "cells_written": calls * per_call, "log_mb": log_bytes / 1e6,
              "bytes_per_cell": round(bytes_per_cell), "replay_s": round(replay_s, 3),
              "start_with_replay_s": round(rec["start_to_serving_seconds"], 3), "start_without_s": round(base["start_to_serving_seconds"], 3),
              "first_answer_after_restart_s": round(serving_s, 3),
              "write_ms_median": round(sorted(latencies)[len(latencies) // 2] * 1e3, 2), "write_ms_max": round(max(latencies) * 1e3, 2),
              "worst_case_log_cells": round(worst_cells), "worst_case_replay_s": round(worst_replay_s, 1)}
    print(json.dumps(report))
    assert worst_replay_s <= RECOVERY_BUDGET_S, report
    return report


def test_heavy_writes_then_crash_small(binary, tmp_path):
    heavy_writes_then_crash(binary, tmp_path, cells=30_000, calls=20, per_call=500)


@SLOW
def test_heavy_writes_then_crash_large(binary, tmp_path):
    heavy_writes_then_crash(binary, tmp_path, cells=1_000_000, calls=300, per_call=1000)


# ----- the command line -------------------------------------------------------------------------

@pytest.fixture
def committed(binary, tmp_path):
    """An engine directory with two commits still in the log, and the cell they wrote."""
    model_dir = hand_built_model_dir(tmp_path / "m")
    engine_dir = export_dir(model_dir)
    model, data = load_model_dir(model_dir)
    cube = model.cube("Finance")
    coord = sorted(data["Finance"])[0]
    cell = dict(cube.names(coord))
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "err.txt")
    for i, v in enumerate(["1234", "4321"]):
        body = body_of(server.handle(message(i, "write_cells", {"cube": "Finance", "cells": [{"cell": cell, "value": v}]})))
        assert body["committed_version"] == i + 1, body
    server.proc.send_signal(signal.SIGKILL)
    server.proc.wait(timeout=30)
    return model_dir, engine_dir, cell


def run(binary, *args, ok=True):
    r = subprocess.run([str(binary), *map(str, args)], capture_output=True, text=True)
    assert (r.returncode == 0) == ok, r.stderr
    return r


def dumped(binary, engine_dir, tmp_path, cell):
    out = tmp_path / "dump.csv"
    run(binary, "dump", engine_dir, "Finance", out)
    rows = [line.split(",") for line in out.read_text().splitlines()]
    header = rows[0]
    for row in rows[1:]:
        if all(row[header.index(k)] == v for k, v in cell.items()):
            return row[header.index("value")]
    return None


def test_dump_sees_commits_in_the_log(binary, tmp_path, committed):
    _, engine_dir, cell = committed
    assert float(dumped(binary, engine_dir, tmp_path, cell)) == 4321


def test_compile_keeps_commits_unless_told_to_discard_them(binary, tmp_path, committed):
    # Keeping them across additive changes, and refusing the rest: test_rust_keep_commits.py.
    model_dir, engine_dir, cell = committed
    run(binary, "compile", model_dir, "--out", engine_dir)
    assert float(dumped(binary, engine_dir, tmp_path, cell)) == 4321
    run(binary, "compile", model_dir, "--out", engine_dir, "--discard-commits")
    assert not (engine_dir / "state.json").exists() and not (engine_dir / "commits.log").exists()
    assert float(dumped(binary, engine_dir, tmp_path, cell)) != 4321


def test_load_lands_on_top_of_commits(binary, tmp_path, committed):
    _, engine_dir, cell = committed
    csv = tmp_path / "rows.csv"
    csv.write_text(",".join(list(cell) + ["value"]) + "\n" + ",".join(list(cell.values()) + ["99"]) + "\n")
    run(binary, "load", engine_dir, "Finance", csv)
    assert (engine_dir / "commits.log").stat().st_size == 0
    assert float(dumped(binary, engine_dir, tmp_path, cell)) == 99
    # And a restart keeps the loaded row, not the older commit.
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "e.txt")
    body = body_of(server.handle(message(1, "read_cells", {"cube": "Finance", "cells": [cell]})))
    server.close()
    assert float(body["cells"][0]["value"]) == 99


def test_one_writer_per_directory(binary, tmp_path, committed):
    _, engine_dir, _ = committed
    first = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "a.txt")
    first.handle(message(1, "describe_model", {}))
    second = subprocess.run([str(binary), "serve", str(engine_dir)], input="", capture_output=True, text=True, timeout=60)
    assert second.returncode != 0 and "in use" in second.stderr
    load = run(binary, "load", engine_dir, "Finance", tmp_path / "missing.csv", ok=False)
    assert "in use" in load.stderr
    first.close()


def test_corrupt_log_stops_the_server(binary, tmp_path, committed):
    _, engine_dir, _ = committed
    log = engine_dir / "commits.log"
    lines = log.read_bytes().split(b"\n")
    first = next(n for n, line in enumerate(lines) if b'"kind":"commit"' in line)
    last = lines[first][-1:]
    lines[first] = lines[first][:-1] + (b"0" if last != b"0" else b"1")  # the first commit no longer matches its checksum
    assert lines[first + 1:] and any(lines[first + 1:])  # and good records follow it
    log.write_bytes(b"\n".join(lines))
    r = subprocess.run([str(binary), "serve", str(engine_dir)], input="", capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "corrupt" in r.stderr


def test_changed_model_stops_the_server(binary, tmp_path, committed):
    _, engine_dir, _ = committed
    api = json.loads((engine_dir / "api.json").read_text())
    api["name"] = "something else"
    (engine_dir / "api.json").write_text(json.dumps(api))
    r = subprocess.run([str(binary), "serve", str(engine_dir)], input="", capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "different model" in r.stderr


def test_torn_last_record_is_dropped(binary, tmp_path, committed):
    _, engine_dir, cell = committed
    log = engine_dir / "commits.log"
    data = log.read_bytes()
    log.write_bytes(data[: len(data) - 20])  # the second commit cut short, as by a crash mid-write
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "e.txt")
    body = body_of(server.handle(message(1, "read_cells", {"cube": "Finance", "cells": [cell]})))
    server.close()
    assert body["context"]["base_version"] == 1
    assert float(body["cells"][0]["value"]) == 1234


def test_cleared_cell_stays_cleared(binary, tmp_path, committed):
    """A commit that clears a cell the data file holds: replay must remove it, not keep the old value."""
    _, engine_dir, cell = committed
    run(binary, "checkpoint", engine_dir)  # the cell's value is now in the .bin, the log empty
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "a.txt")
    body = body_of(server.handle(message(1, "write_cells", {"cube": "Finance", "cells": [{"cell": cell, "value": "0"}]})))
    assert body["committed_version"] == 3, body
    before = body_of(server.handle(message(2, "read_cells", {"cube": "Finance", "cells": [cell]})))["cells"][0]["value"]
    server.proc.send_signal(signal.SIGKILL)
    server.proc.wait(timeout=30)
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "b.txt")
    after = body_of(server.handle(message(1, "read_cells", {"cube": "Finance", "cells": [cell]})))["cells"][0]["value"]
    server.close()
    assert before in (None, "0", "0.00", "0.000") and after == before, (before, after)
    assert float(dumped(binary, engine_dir, tmp_path, cell) or 0) == 0


# ----- text cells on the command line ------------------------------------------------------------

AWKWARD = ["a, b", 'say "hi"', "two\nlines", "  padded  ", "Ünïcödé ✓", "x"]


def csv_rows(path):
    import csv
    with open(path, newline="") as f:
        return list(csv.reader(f))


def test_text_dump_load_round_trip(binary, tmp_path):
    """Text written through the API, dumped, loaded into a fresh directory: the same text."""
    model_dir = hand_built_model_dir(tmp_path / "m", text=True)
    engine_dir = export_dir(model_dir)
    cells = [{"Entity": "AU01", "Account": "Comment", "Department": d, "Time": "Feb", "Scenario": "Actual", "Currency": "AUD",
              "Measure": "Local Amt"} for d in ["Sales Dept", "Ops", "Corporate"]]
    server = RustServer(binary, engine_dir, durable=True, stderr_path=tmp_path / "e.txt")
    for i, s in enumerate(AWKWARD):
        body = body_of(server.handle(message(i, "write_cells", {"cube": "Finance", "cells": [{"cell": cells[i % 3], "value": s}]})))
        assert "committed_version" in body, body
    server.proc.send_signal(signal.SIGKILL)
    server.proc.wait(timeout=30)
    expect = {cells[i % 3]["Department"]: s for i, s in enumerate(AWKWARD)}  # the last write to each cell wins
    out = tmp_path / "dump.csv"
    run(binary, "dump", engine_dir, "Finance", out)  # commits still in the log
    rows = csv_rows(out)
    h = rows[0]
    got = {r[h.index("Department")]: r[h.index("value")] for r in rows[1:]
           if r[h.index("Account")] == "Comment" and r[h.index("Entity")] == "AU01" and r[h.index("Time")] == "Feb"}
    assert got == expect
    # Fold the log, then the data file holds the text.
    run(binary, "checkpoint", engine_dir)
    assert (engine_dir / "commits.log").stat().st_size == 0
    stored = json.loads((engine_dir / "Finance.text").read_text())
    assert set(expect.values()) <= {s for _, s in stored["cells"]}
    # Load the dump into a fresh compile of the model: every cell, text included, comes back.
    fresh = tmp_path / "fresh"
    run(binary, "compile", model_dir, "--out", fresh)
    report = json.loads(run(binary, "load", fresh, "Finance", out, "--replace").stdout)
    assert report["refused"] == 0, report
    again = tmp_path / "again.csv"
    run(binary, "dump", fresh, "Finance", again)
    assert csv_rows(again) == rows


def test_text_load_refuses_long_text_and_clears(binary, tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m", text=True)
    engine_dir = tmp_path / "e"
    run(binary, "compile", model_dir, "--out", engine_dir)
    cell = "AU01,Comment,Sales Dept,Jan,Actual,AUD,Local Amt"
    csv = tmp_path / "rows.csv"
    csv.write_text("Entity,Account,Department,Time,Scenario,Currency,Measure,value\n"
                   f"{cell},\n"  # clears the text the model's data put there
                   f"AU01,Comment,Ops,Jan,Actual,AUD,Local Amt,{'x' * 65_537}\n")
    report = json.loads(run(binary, "load", engine_dir, "Finance", csv).stdout)
    assert report["refused"] == 1 and "text over 65536 bytes" in report["refused_by_reason"], report
    stored = json.loads((engine_dir / "Finance.text").read_text())
    assert "Price review due" not in {s for _, s in stored["cells"]}


def test_compile_and_export_write_the_same_text(binary, tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m", text=True)
    py = export_dir(model_dir, tmp_path / "py")
    run(binary, "compile", model_dir, "--out", tmp_path / "rs")
    a = json.loads((py / "Finance.text").read_text())
    b = json.loads((tmp_path / "rs" / "Finance.text").read_text())
    assert b.pop("crc32") and a == b and len(a["cells"]) == 5
    assert not (py / "FX.text").exists() and not (tmp_path / "rs" / "FX.text").exists()


def test_compile_and_export_write_the_same_attributes(binary, tmp_path):
    model_dir = hand_built_model_dir(tmp_path / "m", attributes=True)
    py = export_dir(model_dir, tmp_path / "py")
    run(binary, "compile", model_dir, "--out", tmp_path / "rs")
    rs = tmp_path / "rs"
    assert (py / "#_Entity.bin").read_bytes() == (rs / "#_Entity.bin").read_bytes()[:-12]  # without its checksum
    a, b = json.loads((py / "#_Entity.text").read_text()), json.loads((rs / "#_Entity.text").read_text())
    assert b.pop("crc32") and a == b and ["Oceania, south"] == [s for k, s in a["cells"] if k == [1, 1]]  # the attribute file's value won
    assert ["GRP2"] == [s for k, s in a["cells"] if k == [0, 0]]
