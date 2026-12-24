# SPDX-License-Identifier: AGPL-3.0-only
"""niisa repair: a model that does not open (a commit that fails on replay), or whose commit log
ends in a record cut short, opens again at the latest version that does; the folder is copied
aside first and the commits taken out are kept. Without --apply nothing changes."""

from __future__ import annotations

import hashlib
import json
import subprocess
import zlib

import pytest

from test_links_4b5 import hr_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from niisa_ref.export import export_dir


def cell(month, value):
    return {"cell": {"Version": "Budget", "Month": month, "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}, "value": value}


@pytest.fixture
def models(binary, tmp_path):  # noqa: F811
    """A models folder with HR at version 3 (three direct writes)."""
    root = tmp_path / "models"
    (root / "hr").mkdir(parents=True)
    (root / "hr" / "model.json").write_text(json.dumps(hr_doc()))
    export_dir(root / "hr", root / "hr" / "engine")
    calls = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "write_cells", "arguments": {"cube": "Payroll", "cells": [cell("Jul-26", str(i))]}}}
             for i in (1, 2, 3)]
    out = subprocess.run([str(binary), "serve", str(root / "hr" / "engine")], input="\n".join(map(json.dumps, calls)) + "\n",
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.count('"isError":false') == 3
    return root


def bad_commit(root, version=4):
    """A commit that panics when replayed: an element added to a dimension that does not exist."""
    body = json.dumps({"kind": "commit", "v": version, "next": 9, "entries": [], "patterns": [],
                       "structure": [[{"version": version, "sandbox": "sb9", "op": "add_elements", "dimension": "Nope", "elements": ["X"]}, None]]},
                      separators=(",", ":"))
    with (root / "hr" / "engine" / "commits.log").open("a") as f:
        f.write(f"{body}\t{zlib.crc32(body.encode()):08x}\n")


def run(binary, *args):  # noqa: F811
    out = subprocess.run([str(binary), *map(str, args)], capture_output=True, text=True, timeout=120)
    return out.returncode, json.loads(out.stdout) if out.stdout.strip() else None, out.stderr


def digest(path):
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(path.rglob("*")) if p.is_file() and "logs" not in p.parts}


def test_a_commit_that_fails_on_replay_is_set_aside(binary, models):  # noqa: F811
    bad_commit(models)
    with (models / "hr" / "engine" / "commits.log").open("a") as f:
        f.write('{"kind":"commit","v":5,"ent')  # and a record cut short
    assert run(binary, "check", models)[1]["ok"] is False
    before = digest(models)
    code, plan, _ = run(binary, "repair", models)
    m = plan["models"][0]
    assert code == 0 and plan["applied"] is False and m["opens_at"] == 3 and m["version"] == 4 and len(m["actions"]) == 2
    assert digest(models) == before and not (models / ".repairs").exists()  # a plan changes nothing
    code, done, _ = run(binary, "repair", models, "--apply")
    m = done["models"][0]
    assert code == 0 and m["opens_now"] is True
    copy = models / ".repairs" / m["copy"].split("/")[-1]
    aside = (copy / "set_aside_commits.log").read_text()
    assert aside.count("\n") == 1 and '"v":4' in aside  # the bad commit, kept; the part record is dropped
    code, report, _ = run(binary, "check", models)
    assert code == 0 and report["ok"] and report["models"][0]["version"] == 3
    assert "Nothing to repair" in run(binary, "repair", models)[1]["models"][0]["note"]


def test_the_copy_is_the_folder_as_it_was(binary, models):  # noqa: F811
    bad_commit(models)
    before = digest(models / "hr")
    _, done, _ = run(binary, "repair", models / "hr", "--apply")
    copy = models / ".repairs" / done["models"][0]["copy"].split("/")[-1]
    assert {k: v for k, v in digest(copy).items() if k != "set_aside_commits.log"} == {k: v for k, v in before.items() if not k.endswith("niisa.lock")}


def test_to_version(binary, models):  # noqa: F811
    code, plan, _ = run(binary, "repair", models / "hr", "--to-version", "1")
    assert code == 0 and plan["models"][0]["opens_at"] == 1 and "setting aside the 2 commits" in plan["models"][0]["actions"][0]
    code, plan, _ = run(binary, "repair", models / "hr", "--to-version", "9")
    assert code == 1 and "there is no version 9" in plan["models"][0]["problem"]


def test_versions_a_checkpoint_folded_in_stay(binary, models):  # noqa: F811
    subprocess.run([str(binary), "checkpoint", str(models / "hr" / "engine")], check=True, capture_output=True)
    code, plan, _ = run(binary, "repair", models / "hr", "--to-version", "1")
    assert code == 1 and "before the checkpoint at version 3" in plan["models"][0]["problem"]


def test_refused_while_a_server_holds_the_model(binary, models):  # noqa: F811
    proc = subprocess.Popen([str(binary), "serve", str(models / "hr" / "engine")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
        proc.stdin.flush()
        proc.stdout.readline()  # it is up, holding the lock
        code, plan, _ = run(binary, "repair", models / "hr")
        assert code == 1 and "holds this model" in plan["models"][0]["problem"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)


def test_a_damaged_model_file_is_not_guessed_at(binary, models):  # noqa: F811
    (models / "hr" / "engine" / "api.json").write_text("{")
    code, plan, _ = run(binary, "repair", models / "hr", "--apply")
    assert code == 1 and "api.json is missing or damaged" in plan["models"][0]["problem"] and not (models / ".repairs").exists()
