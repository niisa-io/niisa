# SPDX-License-Identifier: AGPL-3.0-only
"""How a models folder is served when something is wrong: a model that cannot be opened is set
aside and the others served; safe mode (--safe) serves every model read only and writes nothing
to the model folders; --only and --skip choose the models opened."""

from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from test_links_4b5 import gearshop_doc, hr_doc
from test_rust_engine import binary  # noqa: F401 (a fixture)
from niisa_ref.export import export_dir


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "models"
    for name, doc in [("gearshop", gearshop_doc()), ("hr", hr_doc())]:
        (root / name).mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(doc))
        export_dir(root / name, root / name / "engine")
    return root


def run(binary, root, calls, *flags):  # noqa: F811
    lines = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}]
    lines += [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}} for i, (t, a) in enumerate(calls, 1)]
    out = subprocess.run([str(binary), "serve", str(root), "--models", *flags], input="\n".join(json.dumps(x) for x in lines) + "\n",
                         capture_output=True, text=True, timeout=120)
    answers = [json.loads(x) for x in out.stdout.splitlines()]
    ready = next(json.loads(x)["ready"] for x in out.stderr.splitlines() if x.startswith('{"ready"'))
    body = lambda r: (json.loads(r["result"]["content"][0]["text"]), r["result"]["isError"])  # noqa: E731
    return answers[0]["result"], [body(r) for r in answers[1:]], ready


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*"))
            if p.is_file() and "logs" not in p.parts}


def test_a_model_that_cannot_be_opened_is_set_aside(binary, folder):  # noqa: F811
    (folder / "gearshop" / "engine" / "model.json").write_text('{"broken')
    _, out, ready = run(binary, folder, [("describe_model", {}), ("describe_model", {"model": "Gearshop"}), ("describe_model", {"model": "HR"}),
                                         ("create_model", {"name": "Gearshop"})], "--memory-only")
    (listing, err), (gearshop, berr), (hr, herr), (made, merr) = out
    assert not err and [m["name"] for m in listing["models"]] == ["HR"]
    assert listing["unavailable"][0]["name"] == "Gearshop" and "model.json" in listing["unavailable"][0]["problem"]
    assert berr and gearshop["error"] == "ModelUnavailable" and "could not be opened" in gearshop["problem"]
    assert not herr and hr["model"] == "HR"
    assert merr and "already a model 'Gearshop'" in made["problem"]  # its name stays taken
    assert ready["models"] == ["HR"] and ready["unavailable"][0]["left_out"] is False and ready["startup_seconds"] >= 0


def test_safe_mode_reads_and_refuses_everything_else(binary, folder):  # noqa: F811
    before = snapshot(folder)
    cell = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}
    init, out, ready = run(binary, folder, [
        ("describe_model", {}), ("read_cells", {"model": "HR", "cube": "Payroll", "cells": [cell]}),
        ("export", {"model": "HR", "what": "dimension", "name": "Month"}),
        ("batch", {"model": "HR", "calls": [{"tool": "describe_model", "arguments": {}}]}),
        ("create_sandbox", {"model": "HR"}), ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [{"cell": cell, "value": "1"}]}),
        ("export", {"model": "HR", "what": "dimension", "name": "Month", "file": "m.csv"}),
        ("batch", {"model": "HR", "calls": [{"tool": "describe_model", "arguments": {}}, {"tool": "write_cells", "arguments": {}}]}),
        ("save_rule", {"model": "HR", "cube": "Payroll", "rule": "x"}), ("create_model", {"name": "New"}), ("delete_model", {"model": "HR"}),
    ], "--safe")
    assert "safe mode" in init["instructions"]
    assert ready["safe"] is True
    reads, refused = out[:4], out[4:]
    assert all(not e for _, e in reads), reads
    assert out[0][0]["server_mode"].startswith("safe")
    assert all(e and b["error"] == "SafeMode" for b, e in refused), refused
    assert "write_cells is refused" in refused[3][0]["problem"]
    assert snapshot(folder) == before  # nothing written: no lock, no state file, no checkpoint, no export


def test_links_are_not_filled_in_safe_mode(binary, folder):  # noqa: F811
    link = ("read_cells", {"model": "Gearshop", "cube": "Payroll Link", "cells": [{"Versions": "Budget", "Years": "2026", "Months": "Jul"}]})
    fte = {"cell": {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}, "value": "1"}
    _, normal, _ = run(binary, folder, [("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte]}), link])
    assert normal[1][0]["cells"][0]["value"] == "8000.00"
    # Not filled in safe mode: the link shows what its last fill left on disk (Nov 28).
    _, safe, _ = run(binary, folder, [link], "--safe")
    assert safe[0][0]["cells"][0]["value"] == "8000.00"


@pytest.mark.parametrize("flags,served,left_out", [
    (["--only", "HR"], ["HR"], ["Gearshop"]), (["--skip", "hr"], ["Gearshop"], ["HR"]), (["--only", "Gearshop,HR"], ["Gearshop", "HR"], []),
])
def test_only_and_skip_choose_the_models(binary, folder, flags, served, left_out):  # noqa: F811
    _, out, ready = run(binary, folder, [("describe_model", {}), ("describe_model", {"model": left_out[0] if left_out else "HR"})], "--memory-only", *flags)
    assert ready["models"] == served and [u["name"] for u in ready["unavailable"]] == left_out
    assert all(u["left_out"] for u in ready["unavailable"])
    if left_out:
        assert out[1][1] and "not served" in out[1][0]["problem"] and "--" in out[1][0]["problem"]


def test_safe_needs_a_models_folder(binary, folder):  # noqa: F811
    out = subprocess.run([str(binary), "serve", str(folder / "hr" / "engine"), "--safe"], input="", capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and "--models" in out.stderr


def test_server_log_for_agents(binary, folder, tmp_path):  # noqa: F811
    """server_log: this run's start step by step, filters by level, kind and model, no call
    arguments, and it answers in safe mode too."""
    (folder / "gearshop" / "engine" / "model.json").write_text("{")
    logs = str(tmp_path / "logs")
    cell = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}
    _, out, _ = run(binary, folder, [
        ("read_cells", {"model": "HR", "cube": "Payroll", "cells": [cell]}),
        ("read_cells", {"model": "HR", "cube": "Nope", "cells": [cell]}),
        ("server_log", {"startup": True}), ("server_log", {"level": "warn"}), ("server_log", {"model": "HR", "kind": "call,refused", "limit": 10}),
        ("server_log", {"level": "loud"}),
    ], "--safe", "--log-dir", logs)
    (start, e1), (warn, e2), (hr, e3), (bad, e4) = out[2:]
    assert not (e1 or e2 or e3) and e4
    kinds = [e["kind"] for e in start["events"]]
    assert kinds[0] == "startup" and kinds[-1] == "ready" and "model_unavailable" in kinds and "links_not_filled" in kinds
    assert [e["model"] for e in start["events"] if e["kind"] == "serving"] == ["HR"]
    assert start["unavailable"][0]["name"] == "Gearshop"
    assert {e["level"] for e in warn["events"]} <= {"warn", "error"} and any(e["kind"] == "model_unavailable" for e in warn["events"])
    assert hr["events"] and all(e["model"] == "HR" and e["kind"] in ("call", "refused") for e in hr["events"])
    assert any(e["kind"] == "refused" and "Nope" in e["problem"] for e in hr["events"])
    assert not any("arguments" in e for r in (start, warn, hr) for e in r["events"])  # never the calls' arguments


def test_server_log_is_searchable(binary, folder, tmp_path):  # noqa: F811
    """server_log text: every word must appear in the event, in any case; until leaves out newer events."""
    logs = str(tmp_path / "logs")
    cell = {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "FTE"}
    _, out, _ = run(binary, folder, [
        ("read_cells", {"model": "HR", "cube": "Nope", "cells": [cell]}),
        ("server_log", {"text": "NOPE refused"}), ("server_log", {"text": "nope nothing-like-this"}),
        ("server_log", {"until": "2000-01-01T00:00:00Z"}),
    ], "--log-dir", logs)
    (found, e1), (none, e2), (old, e3) = out[1:]
    assert not (e1 or e2 or e3)
    assert found["events"] and all("nope" in json.dumps(e).lower() and "refused" in json.dumps(e).lower() for e in found["events"])
    assert none["events"] == [] and old["events"] == []
