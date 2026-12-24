# SPDX-License-Identifier: AGPL-3.0-only
"""The list of an engine directory's data files (engine/src/manifest.rs): a model with a file
missing is not opened, and the file is named. Found Dec 20: a cube's file that was not there was
taken for a cube without cells, with no warning."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from test_file_checksums import check, dump, model, number_cell, run, serve, write  # noqa: F401 (model is a fixture)
from test_rust_engine import binary  # noqa: F401 (a fixture)

NOT_DATA = {"niisa.lock", "niisa.log"}


def files(engine):
    return sorted(p for p in engine.rglob("*") if p.is_file() and p.name not in NOT_DATA)


def listed(engine):
    return json.loads((engine / "files.json").read_text())


def copy(model, tmp_path):  # noqa: F811
    work = tmp_path / "engine"
    shutil.copytree(model, work)
    return work


def test_every_missing_file_stops_the_model(binary, model, tmp_path):  # noqa: F811
    """Each file taken away alone: no command opens the model or gives its numbers, and it is named."""
    work = copy(model, tmp_path)
    names = {str(p.relative_to(work)) for p in files(work)}
    assert {"Finance.bin", "Finance.text", "commits.log", "state.json", "files.json", "source.json"} <= names
    assert any(n.startswith("segments/") for n in names) and any(n.startswith("loads/") for n in names)
    base, _ = dump(binary, work, tmp_path / "base.csv")
    for path in files(work):
        kept = path.read_bytes()
        path.unlink()
        code, m = check(binary, work, "--files")
        assert code == 1 and any(path.name in f["what"] for f in m["findings"]), (path.name, m)
        if path.name not in ("api.json", "model.json"):
            assert m["files"]["missing"] == 1, (path.name, m)
        got, err = dump(binary, work, tmp_path / "got.csv")
        history = path.parent.name == "loads"  # which a dump of the inputs does not read
        assert got == base if history and got else got is None and path.name in err, (path.name, err)
        code, answers, err = serve(binary, work, ("describe_model", {}))
        assert code != 0 and not answers and path.name in err, (path.name, err[-600:])
        assert not path.exists(), f"{path.name} was made again"
        path.write_bytes(kept)
    assert check(binary, work)[0] == 0


def test_folders_and_several_files(binary, model, tmp_path):  # noqa: F811
    work = copy(model, tmp_path)
    for names in (["segments"], ["loads"], ["state.json", "commits.log"], ["Finance.bin", "Finance.text"], ["state.json", "files.json"]):
        away = tmp_path / "away"
        away.mkdir()
        for n in names:
            shutil.move(work / n, away / n)
        code, answers, err = serve(binary, work, ("describe_model", {}))
        assert code != 0 and not answers, (names, err[-400:])
        assert check(binary, work, "--files")[0] == 1, names
        for n in names:
            shutil.move(away / n, work / n)
        away.rmdir()
    assert check(binary, work)[0] == 0


def test_compiled_and_never_served(binary, model, tmp_path):  # noqa: F811
    engine = tmp_path / "engine"
    assert run(binary, "compile", model.parent / "m", "--out", engine).returncode == 0
    assert listed(engine)["state"] is False and "Finance.bin" in listed(engine)["files"]
    (engine / "Finance.bin").unlink()
    code, _, err = serve(binary, engine, ("describe_model", {}))
    assert code != 0 and "Finance.bin" in err and "missing" in err
    assert run(binary, "compile", model.parent / "m", "--out", engine).returncode == 0  # made again
    assert serve(binary, engine, ("describe_model", {}))[0] == 0
    assert listed(engine)["state"] is True


def test_compile_does_not_start_over_a_directory_missing_its_commits(binary, model, tmp_path):  # noqa: F811
    work = copy(model, tmp_path)
    (work / "state.json").unlink()
    (work / "commits.log").unlink()
    before = {p: p.read_bytes() for p in files(work)}
    out = run(binary, "compile", model.parent / "m", "--out", work)
    assert out.returncode != 0 and "state.json" in out.stdout + out.stderr
    assert {p: p.read_bytes() for p in files(work)} == before
    assert run(binary, "compile", model.parent / "m", "--out", work, "--discard-commits").returncode == 0
    assert serve(binary, work, ("describe_model", {}))[0] == 0


def test_compile_deletes_nothing_when_the_state_is_missing(binary, model, tmp_path):  # noqa: F811
    """Found with the test above: every segment looked left over by a stopped checkpoint, and went.
    Also in a directory without a list."""
    work = copy(model, tmp_path)
    (work / "state.json").unlink()
    (work / "files.json").unlink()
    before = {p: p.read_bytes() for p in files(work)}
    out = run(binary, "compile", model.parent / "m", "--out", work)
    assert out.returncode != 0 and "state.json" in out.stdout + out.stderr
    assert {p: p.read_bytes() for p in files(work)} == before


def as_earlier(work):
    """The directory as a version of niisa before the list left it."""
    state = json.loads((work / "state.json").read_text())
    state.pop("files", None)
    state.pop("crc32", None)
    (work / "state.json").write_text(json.dumps(state, separators=(",", ":")))


@pytest.mark.parametrize("stale", [False, True])
def test_a_directory_without_a_list_opens_and_gets_one(binary, model, tmp_path, stale):  # noqa: F811
    """An earlier version's: without files.json, or with one it did not keep (its files since)."""
    work = copy(model, tmp_path)
    base, _ = dump(binary, work, tmp_path / "base.csv")
    as_earlier(work)
    if stale:
        (work / "files.json").write_text(json.dumps({"files": ["Gone.bin"], "state": True}))
    else:
        (work / "files.json").unlink()
    assert dump(binary, work, tmp_path / "got.csv")[0] == base
    assert check(binary, work)[0] == 0
    assert serve(binary, work, ("describe_model", {}))[0] == 0
    assert "Finance.bin" in listed(work)["files"] and "Gone.bin" not in listed(work)["files"]
    (work / "Finance.bin").unlink()
    assert serve(binary, work, ("describe_model", {}))[0] != 0


def test_repair_makes_the_list_again(binary, model, tmp_path):  # noqa: F811
    root = tmp_path / "fin"
    work = root / "engine"
    shutil.copytree(model, work)
    before = listed(work)
    (work / "files.json").unlink()
    plan = json.loads(run(binary, "repair", root).stdout)["models"][0]
    assert plan["repairable"] and "files.json" in plan["actions"][0] and not (work / "files.json").exists(), plan
    done = json.loads(run(binary, "repair", root, "--apply").stdout)["models"][0]
    assert done["opens_now"] is True and listed(work)["files"] == before["files"]
    (work / "Finance.bin").unlink()
    m = json.loads(run(binary, "repair", root, "--apply").stdout)["models"][0]
    assert m["repairable"] is False and "Finance.bin" in m["problem"] and "backup" in m["fix"]


@pytest.mark.parametrize("point", ["open-listed", "open-state", "segment-written", "checkpoint-bin", "checkpoint-history", "checkpoint-files", "checkpoint-state"])
@pytest.mark.parametrize("earlier", [False, True])
def test_a_crash_never_looks_like_a_missing_file(binary, model, tmp_path, point, earlier):  # noqa: F811
    """Stopped at each step of a first start and of a checkpoint, twice over: the model opens, and
    holds every commit it acknowledged."""
    work = copy(model, tmp_path)
    cell = number_cell(binary, work)
    last = None
    for round_ in range(2):
        if earlier:
            as_earlier(work)
            (work / "files.json").unlink(missing_ok=True)
        for value in (f"{7 + round_}1", f"{7 + round_}2"):
            code, answers, err = serve(binary, work, write(cell, value), NIISA_CHECKPOINT_BYTES="1", NIISA_CHECKPOINT_INLINE="1", NIISA_CRASH_AT=point)
            assert code in (0, 86), (code, err[-400:])
            if code == 0 or not point.startswith("open"):
                last = value  # logged before the checkpoint that stopped
        code, m = check(binary, work)
        assert code == 0 and m["files"]["missing"] == 0, (point, m)
    code, answers, err = serve(binary, work, write(cell, "99"), NIISA_CHECKPOINT_BYTES="1")
    assert code == 0 and "committed_version" in answers[0], err[-400:]
    if last:
        text, _ = dump(binary, work, tmp_path / "end.csv")
        assert any(r.startswith(cell + ",") and float(r.rsplit(",", 1)[1]) == 99 for r in text.splitlines())


def test_a_file_lost_while_the_server_runs(binary, model, tmp_path):  # noqa: F811
    """The checkpoint that would leave it out of the list, or fold over it, fails; the log keeps
    the commits and the next start names the file."""
    import os
    work = copy(model, tmp_path)
    server = subprocess.Popen([str(binary), "serve", str(work)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_INLINE": "1"})

    def call(i, tool, args):
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        server.stdin.flush()
        return json.loads(json.loads(server.stdout.readline())["result"]["content"][0]["text"])

    cell = number_cell(binary, work)
    call(0, "describe_model", {})
    (work / "Finance.bin").unlink()
    for i in range(1, 11):
        assert "committed_version" in call(i, *write(cell, str(i)))
    _, err = server.communicate(timeout=60)
    assert "checkpoint failed" in err and "Finance.bin" in err and not (work / "Finance.bin").exists(), err[-600:]
    assert (work / "commits.log").stat().st_size
    code, _, err = serve(binary, work, ("describe_model", {}))
    assert code != 0 and "Finance.bin" in err and "missing" in err
