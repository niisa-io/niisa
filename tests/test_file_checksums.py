# SPDX-License-Identifier: AGPL-3.0-only
"""Checksums in the engine's data files (engine/src/integrity.rs): a changed byte in any of them
stops the model from opening, and the file is named. Found Dec 19: a bit turned over in a cube's
file was served as a different number, with no warning."""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import hand_built_model_dir

NOTE = "AU01,Comment,Sales Dept,Jan,Actual,AUD,Local Amt"
TRAILER = 12
DATA = {".bin", ".text", ".json", ".load", ".hist"}


def run(binary, *args, **env):  # noqa: F811
    import os
    return subprocess.run([str(binary), *map(str, args)], capture_output=True, text=True, timeout=120, env={**os.environ, **env})


def serve(binary, engine, *calls, **env):  # noqa: F811
    """Exit status, each call's answer, stderr."""
    import os
    lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}}) for i, (t, a) in enumerate(calls)]
    out = subprocess.run([str(binary), "serve", str(engine)], input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=120,
                         env={**os.environ, **env})
    answers = [json.loads(line).get("result") for line in out.stdout.splitlines()]
    return out.returncode, [json.loads(a["content"][0]["text"]) for a in answers if a], out.stderr


DIMS = ["Entity", "Account", "Department", "Time", "Scenario", "Currency", "Measure"]


def write(cell, value):
    cell = dict(zip(DIMS, cell.split(",")))
    return "write_cells", {"cube": "Finance", "cells": [{"cell": cell, "value": value}]}



@pytest.fixture(scope="module")
def model(binary, tmp_path_factory):  # noqa: F811
    """A compiled model with commits in its data files, segments, history files and log."""
    top = tmp_path_factory.mktemp("checksums")
    source = hand_built_model_dir(top / "m", text=True, attributes=True)
    engine = top / "engine"
    assert run(binary, "compile", source, "--out", engine).returncode == 0
    for value in ("111", "222"):  # each folded into the files by a checkpoint
        code, out, err = serve(binary, engine, write(number_cell(binary, engine), value), write(NOTE, f"note {value}"), NIISA_CHECKPOINT_BYTES="1")
        assert code == 0 and all("committed_version" in a for a in out), (out, err)
    code, out, err = serve(binary, engine, write(number_cell(binary, engine), "333"))  # and one left in the log
    assert code == 0 and "committed_version" in out[0], (out, err)
    assert (engine / "commits.log").stat().st_size
    return engine


def number_cell(binary, engine):  # noqa: F811
    """The cube's first cell holding a number."""
    text, err = dump(binary, engine, engine.parent / "cells.csv")
    assert text, err
    return next(r.rsplit(",", 1)[0] for r in text.splitlines()[1:] if ",Comment," not in r)


def data_files(engine):
    return sorted(p for p in engine.rglob("*") if p.is_file() and p.suffix in DATA)


def check(binary, engine, *flags):  # noqa: F811
    out = run(binary, "check", engine, *flags)
    return out.returncode, json.loads(out.stdout)["models"][0]


def dump(binary, engine, out):  # noqa: F811
    r = run(binary, "dump", engine, "Finance", out)
    return (out.read_text() if r.returncode == 0 else None), r.stderr


def flip(path, at, bit):
    b = bytearray(path.read_bytes())
    b[at] ^= 1 << bit
    path.write_bytes(b)


def test_every_file_has_a_checksum(binary, model):  # noqa: F811
    code, m = check(binary, model)
    assert code == 0 and m["opens"] is True, m
    files = data_files(model)
    assert m["files"] == {"checked": len(files), "without_checksum": 0, "damaged": 0, "missing": 0}
    assert {p.suffix for p in files} >= {".bin", ".text", ".json", ".hist"} and any("segments" in p.parts for p in files)
    for p in files:
        b = p.read_bytes()
        if p.suffix in (".text", ".json"):
            assert json.loads(b)["crc32"] == f"{zlib.crc32(b[:-20]):08x}", p
        else:
            assert b[-12:-4] == b"NIISACRC" and int.from_bytes(b[-4:], "little") == zlib.crc32(b[:-12]), p


def test_a_changed_bit_anywhere_stops_the_model(binary, model, tmp_path):  # noqa: F811
    """In every file, at its first and last bytes and at random ones: `niisa check --files` names it,
    and nothing opens the model."""
    rng = random.Random(20261219)
    work = tmp_path / "engine"
    shutil.copytree(model, work)
    base, _ = dump(binary, work, tmp_path / "base.csv")
    assert base
    for path in data_files(work):
        good = path.read_bytes()
        places = {0, len(good) // 2, len(good) - 1, len(good) - TRAILER, *(rng.randrange(len(good)) for _ in range(4))}
        for n, at in enumerate(sorted(places)):
            bit = rng.randrange(8)
            flip(path, at, bit)
            where = f"{path.relative_to(work)} byte {at} bit {bit}"
            code, m = check(binary, work, "--files")
            assert code == 1 and m["files"]["damaged"] == 1 and path.name in m["findings"][0]["what"], (where, m)
            if n % 3 == 0:
                got, err = dump(binary, work, tmp_path / "got.csv")
                assert got is None or got == base, where  # a dump reads only the files it needs
                code, answers, err = serve(binary, work, ("describe_model", {}))
                assert code != 0 and not answers and path.name in err, (where, err[-600:])
            path.write_bytes(good)
    assert check(binary, work)[0] == 0


def test_a_changed_bit_in_the_log_never_drops_a_commit(binary, model, tmp_path):  # noqa: F811
    rng = random.Random(20261220)
    work = tmp_path / "engine"
    shutil.copytree(model, work)
    log = work / "commits.log"
    good = log.read_bytes()
    base, _ = dump(binary, work, tmp_path / "base.csv")
    for at in [0, len(good) - 1, len(good) - 2, *(rng.randrange(len(good)) for _ in range(20))]:
        flip(log, at, rng.randrange(8))
        got, err = dump(binary, work, tmp_path / "got.csv")
        assert got == base or (got is None and "commits.log" in err and "damaged" in err), (at, err)
        log.write_bytes(good)


def test_repair_sets_a_damaged_last_record_aside(binary, model, tmp_path):  # noqa: F811
    root = tmp_path / "models"
    work = root / "fin" / "engine"
    shutil.copytree(model, work)
    log = work / "commits.log"
    good = log.read_bytes()
    flip(log, len(good) - 30, 1)
    code, _, err = serve(binary, work, ("describe_model", {}))
    assert code != 0 and "the last record" in err and "niisa repair" in err
    assert check(binary, work)[0] == 1
    plan = json.loads(run(binary, "repair", root / "fin").stdout)["models"][0]
    assert plan["repairable"] and "may hold a commit that was acknowledged" in plan["actions"][0], plan
    assert len(log.read_bytes()) == len(good)
    done = json.loads(run(binary, "repair", root / "fin", "--apply").stdout)["models"][0]
    assert done["opens_now"] is True and len(log.read_bytes()) < len(good)
    assert len((Path(done["copy"]) / "engine" / "commits.log").read_bytes()) == len(good)  # kept in the copy
    code, m = check(binary, work)
    assert code == 0 and m["version"] == plan["opens_at"]


def test_repair_does_not_guess_at_a_damaged_file(binary, model, tmp_path):  # noqa: F811
    shutil.copytree(model, tmp_path / "fin" / "engine")
    flip(tmp_path / "fin" / "engine" / "Finance.bin", 40, 3)
    m = json.loads(run(binary, "repair", tmp_path / "fin", "--apply").stdout)["models"][0]
    assert m["repairable"] is False and "Finance.bin" in m["problem"] and "backup" in m["fix"]


def test_compile_does_not_start_over_a_damaged_directory(binary, model, tmp_path):  # noqa: F811
    work = tmp_path / "engine"
    shutil.copytree(model, work)
    source = model.parent / "m"
    (work / "commits.log").write_bytes(b"")
    flip(work / "state.json", 30, 2)
    before = {p: p.read_bytes() for p in data_files(work)}
    out = run(binary, "compile", source, "--out", work)
    assert out.returncode != 0 and "state.json" in out.stdout + out.stderr
    assert {p: p.read_bytes() for p in data_files(work)} == before


def test_files_without_checksums_still_open(binary, model, tmp_path):  # noqa: F811
    """As earlier versions (and the Python exporter) wrote them; a rewrite gives them one."""
    work = tmp_path / "engine"
    shutil.copytree(model, work)
    base, _ = dump(binary, work, tmp_path / "base.csv")
    for p in data_files(work):
        b = p.read_bytes()
        p.write_bytes(b[:-20] + b"}" if p.suffix in (".text", ".json") else b[:-TRAILER])
    # state.json's stamp of the model files is of their bytes
    state = json.loads((work / "state.json").read_text())
    h = 0xCBF29CE484222325
    for name in ("model.json", "api.json"):
        for b in (work / name).read_bytes() + b"\xff":
            h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    state["model"] = f"{h:016x}"
    (work / "state.json").write_text(json.dumps(state, separators=(",", ":")))
    code, m = check(binary, work)
    assert code == 0 and m["files"]["without_checksum"] == m["files"]["checked"] == len(data_files(work)), m
    assert dump(binary, work, tmp_path / "got.csv")[0] == base
    assert run(binary, "checkpoint", work).returncode == 0
    m = check(binary, work)[1]
    assert m["files"]["without_checksum"] < m["files"]["checked"] and dump(binary, work, tmp_path / "got.csv")[0] == base


@pytest.mark.parametrize("in_memory", ["0", "1"])
def test_a_fold_does_not_give_damage_a_good_checksum(binary, model, tmp_path, in_memory):  # noqa: F811
    """A file damaged while the server runs: the checkpoint that would rewrite it fails, the log
    keeps the commit, and the next start names the file."""
    import os
    work = tmp_path / "engine"
    shutil.copytree(model, work)
    server = subprocess.Popen([str(binary), "serve", str(work)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_INLINE": "1", "NIISA_FOLD_IN_MEMORY": in_memory})

    def call(i, tool, args):
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        server.stdin.flush()
        return json.loads(json.loads(server.stdout.readline())["result"]["content"][0]["text"])

    cell = number_cell(binary, work)
    call(0, "describe_model", {})
    path = work / "Finance.bin"
    flip(path, len(path.read_bytes()) - 20, 4)
    bad = path.read_bytes()
    for i in range(1, 11):  # past MAX_SEGMENTS, so a fold is due
        assert "committed_version" in call(i, *write(cell, str(i)))
    _, err = server.communicate(timeout=60)
    assert "checkpoint failed" in err and "Finance.bin" in err, err[-600:]
    assert path.read_bytes() == bad and (work / "commits.log").stat().st_size
    code, _, err = serve(binary, work, ("describe_model", {}))
    assert code != 0 and "Finance.bin" in err and "damaged" in err
