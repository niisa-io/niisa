# SPDX-License-Identifier: AGPL-3.0-only
"""The ledger and the additive check (stage plan 8a.2) in niisa compile against niisa_ref.

Pairs of documents: a base model compiled into an engine directory holding a commit, then an
edited document compiled into it. Random edits of every kind, additive (elements anywhere in an
outline, new totals over existing elements, dimensions, attributes, cubes) and not (removals,
moves, reweights, leaves becoming totals, type changes). Rust must give the same compiled model
(engine model.json and api.json, with the ledger's ids) or the same error, word for word, as
Model.from_dict with the ledger after ledger.check_additive."""

import copy
import json
import random
import shutil
import subprocess

import pytest

from niisa_ref import Model
from niisa_ref.data import load_model_dir
from niisa_ref.errors import NiisaError
from niisa_ref.export import export_api, export_model
from niisa_ref.ledger import check_additive, ledger_of
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_persist import message
from test_rust_server import RustServer, hand_built_model_dir
from test_rust_server_writes import body_of

CASES_PER_BASE = 80


def python(old_doc, new_doc):
    try:
        old = Model.from_dict(copy.deepcopy(old_doc))
        check_additive(old, Model.from_dict(copy.deepcopy(new_doc)))
        new = Model.from_dict(copy.deepcopy(new_doc), ledger_of(json.loads(json.dumps(export_model(old)))))
    except NiisaError as exc:
        d = exc.to_dict()
        return {"error": {k: d[k] for k in ("error", "problem", "valid_options", "suggestion")}}
    return {"model": json.loads(json.dumps(export_model(new))), "api": json.loads(json.dumps(export_api(new)))}


def compiled(path):
    """A file the Rust compiler wrote, without its checksum (integrity.rs)."""
    return {k: v for k, v in json.loads(path.read_text()).items() if k != "crc32"}


def rust(binary, base_engine, new_doc, tmp):
    model_dir, engine = tmp / "m", tmp / "e"
    model_dir.mkdir()
    (model_dir / "model.json").write_text(json.dumps(new_doc))
    shutil.copytree(base_engine, engine)
    out = subprocess.run([str(binary), "compile", str(model_dir), "--out", str(engine)], capture_output=True, text=True)
    if out.returncode:
        return {"error": json.loads(out.stderr.strip().splitlines()[-1])}
    assert json.loads(out.stdout)["commits_kept"] == 1
    return {"model": compiled((engine / "model.json")), "api": compiled((engine / "api.json"))}


# ----- edits -----------------------------------------------------------------------------------

def outlines(doc):
    """(dimension, hierarchy name, outline) for every outline hierarchy."""
    return [(d, h, lines) for d in doc["dimensions"] for h, lines in (d.get("hierarchies") or {}).items()]


def depth(line):
    return (len(line) - len(line.lstrip(" "))) // 2


def bare(line):
    text = line.strip()
    while text[:1] in "-~":
        text = text[1:]
    if text.startswith("*"):
        text = text.split(" ", 1)[1]
    return text.strip()


def is_total(lines, i):
    return i + 1 < len(lines) and depth(lines[i + 1]) > depth(lines[i])


def add_leaf(doc, rng, n):
    d, h, lines = rng.choice(outlines(doc))
    totals = [i for i in range(len(lines)) if is_total(lines, i)]
    if not totals:
        return
    i = rng.choice(totals)
    ends = [j for j in range(i + 1, len(lines) + 1) if j == len(lines) or depth(lines[j]) <= depth(lines[i]) or depth(lines[j]) == depth(lines[i]) + 1]
    at = rng.choice([j for j in ends if j > i])
    lines.insert(at, "  " * (depth(lines[i]) + 1) + rng.choice(["", "-", "~"]) + f"New Leaf {n}")


def add_total(doc, rng, n):
    d, _, lines = rng.choice(outlines(doc))
    leaves = sorted({bare(lines[i]) for i in range(len(lines)) if not is_total(lines, i)})
    picked = rng.sample(leaves, min(len(leaves), rng.randint(1, 3)))
    d["hierarchies"][f"New View {n}"] = [f"New Top {n}"] + [f"  {e}" for e in picked] + rng.choice([[], [f"  New Under {n}"]])


def add_dimension_and_cube(doc, rng, n):
    doc["dimensions"].insert(rng.randint(0, len(doc["dimensions"])),
                             {"name": f"New Dim {n}", "hierarchies": {"All": [f"All {n}", f"  A{n}", f"  B{n}"]}})
    other = rng.choice([d["name"] for d in doc["dimensions"] if not d["name"].startswith("New Dim")])
    doc["cubes"].insert(rng.randint(0, len(doc["cubes"])), {"name": f"New Cube {n}", "dimensions": [other, f"New Dim {n}"]})


def add_attribute(doc, rng, n):
    d = rng.choice(doc["dimensions"])
    attrs = d.setdefault("attributes", {})
    kind = rng.choice(["alias", "text", "numeric"])
    attrs[f"New Attr {n}"] = {"kind": kind, **({"type": "fixed(1)"} if kind == "numeric" else {})}
    _, _, lines = next(((x, h, l) for x, h, l in outlines(doc) if x is d), (None, None, []))
    names = [bare(l) for l in lines][:2]
    if isinstance(d.get("elements"), list):
        d["elements"] = {e: {} for e in d["elements"]}
    elements = d.setdefault("elements", {})
    for k, e in enumerate(names):
        value = {"alias": f"Alias {n}-{k}", "text": f"note {k}", "numeric": k + 0.5}[kind]
        elements.setdefault(e, {}).setdefault("attributes", {})[f"New Attr {n}"] = value


def remove_leaf(doc, rng, n):
    d, h, lines = rng.choice(outlines(doc))
    leaves = [i for i in range(len(lines)) if i > 0 and not is_total(lines, i)]
    if leaves:
        del lines[rng.choice(leaves)]


def reweight(doc, rng, n):
    d, h, lines = rng.choice(outlines(doc))
    inner = [i for i in range(1, len(lines))]
    if inner:
        i = rng.choice(inner)
        lines[i] = "  " * depth(lines[i]) + "*2 " + bare(lines[i])


def leaf_to_total(doc, rng, n):
    d, h, lines = rng.choice(outlines(doc))
    leaves = [i for i in range(len(lines)) if not is_total(lines, i)]
    if leaves:
        i = rng.choice(leaves)
        lines.insert(i + 1, "  " * (depth(lines[i]) + 1) + f"Child {n}")


def move_existing(doc, rng, n):
    d, h, lines = rng.choice(outlines(doc))
    totals = [i for i in range(len(lines)) if is_total(lines, i)]
    leaves = [bare(lines[i]) for i in range(len(lines)) if not is_total(lines, i)]
    if totals and leaves:
        i = rng.choice(totals)
        lines.insert(i + 1, "  " * (depth(lines[i]) + 1) + rng.choice(leaves))


def retype(doc, rng, n):
    d = rng.choice(doc["dimensions"])
    if isinstance(d.get("elements"), list):
        d["elements"] = {e: {} for e in d["elements"]}
    _, _, lines = next(((x, h, l) for x, h, l in outlines(doc) if x is d), (None, None, []))
    if lines:
        d.setdefault("elements", {}).setdefault(bare(rng.choice(lines)), {})["type"] = rng.choice(["fixed(3)", "float", "fixed(0)"])


def drop_attribute(doc, rng, n):
    for d in doc["dimensions"]:
        if d.get("attributes"):
            d["attributes"].pop(next(iter(d["attributes"])))
            for meta in (d.get("elements") or {}).values() if isinstance(d.get("elements"), dict) else []:
                (meta or {}).get("attributes", {}).clear()
            return


def rekind_attribute(doc, rng, n):
    for d in doc["dimensions"]:
        for name, spec in (d.get("attributes") or {}).items():
            if spec.get("kind") == "numeric":
                spec["type"] = "fixed(3)" if spec.get("type") != "fixed(3)" else "fixed(4)"
            else:
                spec["kind"] = "text" if spec.get("kind") == "alias" else "alias"
            return


ADDITIVE = [add_leaf, add_total, add_dimension_and_cube, add_attribute]
OTHER = [remove_leaf, reweight, leaf_to_total, move_existing, retype, drop_attribute, rekind_attribute]


def edited(doc, seed):
    rng = random.Random(seed)
    new = copy.deepcopy(doc)
    edits = rng.sample(ADDITIVE, rng.randint(1, 3))
    if rng.random() < 0.4:
        edits.append(rng.choice(OTHER))
    for n, edit in enumerate(edits):
        edit(new, rng, f"{seed}.{n}")
    return new


# ----- bases ------------------------------------------------------------------------------------

def committed_base(binary, tmp, attributes=False, format_1=False):
    """A hand-built model compiled into an engine directory with one commit, and its document."""
    model_dir = hand_built_model_dir(tmp / "base", attributes=attributes)
    if format_1:
        subprocess.run([str(binary), "upgrade", str(model_dir)], check=True, capture_output=True)
    subprocess.run([str(binary), "compile", str(model_dir)], check=True, capture_output=True)
    engine = model_dir / "engine"
    model, data = load_model_dir(model_dir)
    cube = model.cube("Finance")
    cell = dict(cube.names(sorted(data["Finance"])[0]))
    server = RustServer(binary, engine, durable=True, stderr_path=tmp / "base-err.txt")
    assert body_of(server.handle(message(1, "write_cells", {"cube": "Finance", "cells": [{"cell": cell, "value": "17"}]})))["committed_version"] == 1
    server.close()
    return json.loads((model_dir / "model.json").read_text()), engine


BASES = {"format 0": {}, "format 1": {"format_1": True}, "attributes": {"attributes": True}}


@pytest.mark.parametrize("base", list(BASES))
def test_ledger_compiles_match(binary, tmp_path, base):
    doc, engine = committed_base(binary, tmp_path, **BASES[base])
    kinds = {"model": 0, "error": 0}
    for seed in range(CASES_PER_BASE):
        new_doc = edited(doc, seed)
        tmp = tmp_path / f"case{seed}"
        tmp.mkdir()
        want, got = python(doc, new_doc), rust(binary, engine, new_doc, tmp)
        if "error" in got and "hold committed inputs" in got["error"]["problem"]:
            continue  # data-dependent, Rust only (test_rust_keep_commits.py)
        assert got == want, (base, seed, json.dumps(new_doc)[:3000])
        kinds["error" if "error" in want else "model"] += 1
    assert kinds["model"] >= CASES_PER_BASE // 4 and kinds["error"] >= CASES_PER_BASE // 10, kinds  # both paths exercised
