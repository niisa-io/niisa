# SPDX-License-Identifier: AGPL-3.0-only
"""A whole model is imported, created, renamed or compiled completely or not at all, whenever the
process stops (Dec 20, found by benchmarks/power_loss.py): a half-made model was served with empty
cubes, and one whose rename was cut short would not open."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from test_rust_engine import binary  # noqa: F401 (a fixture)

CELL = {"Item": "A", "Month": "Jan"}


def model(folder, name="Shop"):
    d = folder / name
    (d / "data").mkdir(parents=True)
    (d / "model.json").write_text(json.dumps({
        "format": 1, "name": name,
        "dimensions": [{"name": "Item", "hierarchies": {"Main": ["All", "  A", "  B"]}}, {"name": "Month", "hierarchies": {"Year": ["Year", "  Jan", "  Feb"]}}],
        "cubes": [{"name": "Sales", "dimensions": ["Item", "Month"]}, {"name": "Stock", "dimensions": ["Item", "Month"]}]}))
    for cube, v in (("Sales", 5), ("Stock", 7)):
        (d / "data" / f"{cube}.csv").write_text(f"Item,Month,value\nA,Jan,{v}\n")
    return d


def compiled(binary, folder, name="Shop"):  # noqa: F811
    d = model(folder, name)
    subprocess.run([str(binary), "compile", str(d)], check=True, capture_output=True)
    return d


def calls(binary, folder, *asked, crash=None):  # noqa: F811
    env = dict(os.environ, **({"NIISA_CRASH_AT": crash} if crash else {}))
    lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}}) + "\n" for i, (t, a) in enumerate(asked))
    r = subprocess.run([str(binary), "serve", str(folder), "--models"], input=lines, capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == (86 if crash else 0), r.stderr
    return [json.loads(json.loads(x)["result"]["content"][0]["text"]) for x in r.stdout.splitlines()]


def value(name, cube):
    return ("read_cells", {"model": name, "cube": cube, "cells": [CELL]})


def listed(d):
    """The models served (a server with one model describes that one) and those that are not."""
    return sorted(m["name"] for m in d["models"]) if "models" in d else [d.get("name") or d["model"]], d.get("unavailable")


POINTS = ["rename-marked", "rename-file:1", "rename-file:2", "rename-file:3", "rename-stamped", "rename-folder"]


@pytest.mark.parametrize("point", POINTS)
def test_a_rename_cut_short_is_finished(binary, tmp_path, point):  # noqa: F811
    d = compiled(binary, tmp_path)
    compiled(binary, tmp_path, "Other")
    calls(binary, tmp_path, ("write_cells", {"model": "Shop", "cube": "Sales", "cells": [{"cell": CELL, "value": "42"}]}))
    calls(binary, tmp_path, ("rename_model", {"model": "Shop", "name": "Store"}), crash=point)
    if point != "rename-folder":
        assert (d / "engine" / "renaming.json").exists()
        dry = json.loads(subprocess.run([str(binary), "repair", str(d)], capture_output=True, text=True).stdout)
        assert dry["models"][0]["repairable"], dry
    names, sales, stock, wrote = calls(binary, tmp_path, ("describe_model", {}), value("Store", "Sales"), value("Store", "Stock"),
                                       ("write_cells", {"model": "Store", "cube": "Sales", "cells": [{"cell": CELL, "value": "43"}]}))
    assert listed(names) == (["Other", "Store"], None)
    assert (sales["cells"][0]["value"], stock["cells"][0]["value"]) == ("42.00", "7.00")
    assert "error" not in wrote
    assert not (d / "engine" / "renaming.json").exists()
    assert json.loads((d / "model.json").read_text())["name"] == "Store"
    assert calls(binary, tmp_path, value("Store", "Sales"))[0]["cells"][0]["value"] == "43.00"


def test_repair_finishes_a_rename(binary, tmp_path):  # noqa: F811
    d = compiled(binary, tmp_path)
    compiled(binary, tmp_path, "Other")
    calls(binary, tmp_path, ("write_cells", {"model": "Shop", "cube": "Sales", "cells": [{"cell": CELL, "value": "42"}]}))
    calls(binary, tmp_path, ("rename_model", {"model": "Shop", "name": "Store"}), crash="rename-file:1")
    subprocess.run([str(binary), "repair", str(d), "--apply"], capture_output=True, check=True)
    assert not (d / "engine" / "renaming.json").exists()
    check = json.loads(subprocess.run([str(binary), "check", str(d)], capture_output=True, text=True).stdout)
    assert '"opens": true' in json.dumps(check), check


@pytest.mark.parametrize("point", ["compile-cube", "compile-done", "publish"])
def test_an_import_cut_short_leaves_nothing(binary, tmp_path, point):  # noqa: F811
    compiled(binary, tmp_path)
    ask = ("import_model", {"file": "shop.niisa.tar.gz", "name": "Copy"})
    calls(binary, tmp_path, ("export_model", {"model": "Shop", "file": "shop.niisa.tar.gz"}))
    calls(binary, tmp_path, ask, crash=point)
    names, made, sales, stock = calls(binary, tmp_path, ("describe_model", {}), ask, value("Copy", "Sales"), value("Copy", "Stock"))
    assert listed(names) == (["Shop"], None)
    assert "error" not in made, made
    assert (sales["cells"][0]["value"], stock["cells"][0]["value"]) == ("5.00", "7.00")
    assert not [p for p in tmp_path.iterdir() if p.name.startswith((".import-", ".new-"))], "what the killed server left is removed"


def test_a_new_model_cut_short_leaves_nothing(binary, tmp_path):  # noqa: F811
    compiled(binary, tmp_path)
    calls(binary, tmp_path, ("create_model", {"name": "Fresh"}), crash="publish")
    names, made = calls(binary, tmp_path, ("describe_model", {}), ("create_model", {"name": "Fresh"}))
    assert listed(names) == (["Shop"], None) and made["created"]


def test_a_compile_cut_short_does_not_open(binary, tmp_path):  # noqa: F811
    d = model(tmp_path)
    compiled(binary, tmp_path, "Other")
    r = subprocess.run([str(binary), "compile", str(d)], capture_output=True, env=dict(os.environ, NIISA_CRASH_AT="compile-cube"))
    assert r.returncode == 86
    [down] = calls(binary, tmp_path, ("describe_model", {"model": "Other"}), ("describe_model", {}))[1]["unavailable"]
    assert down["name"] == "Shop" and "Compile it again" in down["problem"]
    subprocess.run([str(binary), "compile", str(d)], check=True, capture_output=True)
    assert calls(binary, tmp_path, value("Shop", "Stock"))[0]["cells"][0]["value"] == "7.00"
