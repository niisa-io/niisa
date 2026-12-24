# SPDX-License-Identifier: AGPL-3.0-only
"""Pinned versions of the base (engine/src/versions.rs) against copies of the Python reference taken
when each was pinned: every cell and total must stay what it was while the base and sandboxes change."""

import copy
import random

import pytest

from niisa_ref.api import _collect
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from niisa_ref.generator import generate
from niisa_ref.incremental import IncrementalEngine
from test_rust_engine import SLOW, binary, make_ops, same  # noqa: F401 (binary is a fixture)
from test_rust_sandboxes import VIEWS, run


def pin_script(model, data, rng, steps):
    """Base ops, with versions pinned (some twice in a row), read, dumped and let go in any order, and
    an open sandbox now and then, which must neither move a version nor be moved by one."""
    script, pins, next_id, sandbox = [], [], 1, False
    for kind, cube, coord, value in make_ops(model, data, rng, steps, dump_every=20):
        roll = rng.random()
        if roll < 0.08 and len(pins) < 5:
            for _ in range(rng.choice([1, 1, 2])):
                script.append(("pin", next_id, None, None, None))
                pins.append(next_id)
                next_id += 1
        elif roll < 0.13 and pins:
            script.append(("unpin", pins.pop(rng.randrange(len(pins))), None, None, None))
        elif roll < 0.15:
            script.append(("sandbox", sandbox, None, None, None))
            sandbox = not sandbox
        script.append((kind, None, cube, coord, value))
        if kind == "w":
            if sandbox and rng.random() < 0.3:
                script.append(("sb_w", None, cube, coord, value + 1))
            dims = model.cube(cube).dims
            for _ in range(2):  # the cell, or a total above it, at a version and now
                total = tuple(rng.choice(sorted(d.ancestor_weights(e))) if rng.random() < 0.6 else e for d, e in zip(dims, coord))
                script.append(("r", None, cube, total, None))
                script += [("r", p, cube, total, None) for p in pins]
        if kind == "dump":
            script += [("dump", p, cube, None, None) for p in pins]
    for p in pins:
        script += [("dump", p, c, None, None) for c in model.cubes]
    script += [("unpin", p, None, None, None) for p in pins]
    return script


def encode(script, index):
    lines = []
    for kind, pin, cube, coord, value in script:
        if kind == "pin":
            lines.append({"pin_new": pin})
        elif kind == "unpin":
            lines.append({"pin_drop": pin})
        elif kind == "sandbox":
            lines.append({"sb_drop": 1} if pin else {"sb_new": 1})
        elif kind in ("w", "sb_w"):
            w = [[index[cube], list(coord), format(value, "f")]]
            lines.append({"w": w} if kind == "w" else {"sb_w": [1, w]})
        elif kind == "r":
            lines.append({"r": [index[cube], list(coord)]} if pin is None else {"pin_r": [pin, index[cube], list(coord)]})
        else:
            lines.append({"dump": index[cube]} if pin is None else {"pin_dump": [pin, index[cube]]})
    return lines


@pytest.mark.parametrize("preset,cells,steps,seed", [
    ("tiny", None, 400, 11),
    ("tiny", None, 400, 12),
    pytest.param("standard", 30_000, 150, 13, marks=SLOW),
    pytest.param("deep_wide", 30_000, 150, 14, marks=SLOW)])
@VIEWS
def test_versions_match_the_reference_as_it_was(binary, tmp_path, preset, cells, steps, seed, adapt_every, prefer_views, enum_limit):  # noqa: F811
    generate(preset, tmp_path / "m", cells=cells, seed=13)
    engine_dir = export_dir(tmp_path / "m")
    model, data = load_model_dir(tmp_path / "m")
    script = pin_script(model, data, random.Random(seed), steps)
    index = {name: i for i, name in enumerate(model.cubes)}
    results = run(binary, engine_dir, encode(script, index), tmp_path, adapt_every, prefer_views, enum_limit)
    assert len(results) == len(script)
    shared = {}
    _collect(model, shared)
    base, past = IncrementalEngine(model, data), {}
    counts = {"reads": 0, "reads_unlike_now": 0, "dumped": 0, "shared": 0, "unpinned": 0}
    versions, stored = {}, {}  # stored: a fingerprint of every stored cell, empty ones too, when pinned
    sandbox_version = None  # a sandbox pins the version it reads too (the shared history, step 3)
    for (kind, pin, cube, coord, value), got in zip(script, results):
        if kind == "pin":
            counts["shared"] += got["version"] in versions.values()
            versions[pin] = got["version"]
            stored[pin] = dict(zip(model.cubes, got["stored"]))
            past[pin] = copy.deepcopy(base, dict(shared))
        elif kind == "unpin":
            assert got["ok"]
            del past[pin], versions[pin]
            counts["unpinned"] += 1
            held = set(versions.values()) | ({sandbox_version} if sandbox_version is not None else set())
            assert got["size"][0] == len(held)
            if not held:
                assert got["size"] == [0, 0]
        elif kind in ("sandbox", "sb_w"):
            assert got.get("ok"), got
            if kind == "sandbox":
                sandbox_version = None if pin else got["version"]
        elif kind == "w":
            assert got.get("ok"), got
            base.write(cube, coord, value)
        elif kind == "r":
            expected = (base if pin is None else past[pin]).value(cube, coord)
            assert same(got["v"], expected), (pin, model.cube(cube).names(coord), got["v"], expected)
            if pin is not None:
                counts["reads"] += 1
                counts["reads_unlike_now"] += expected != base.value(cube, coord)
        else:
            c = model.cube(cube)
            leaf = (base if pin is None else past[pin]).leaf_cells(cube)
            expected = {k: v for k, v in (leaf.items() if isinstance(leaf, dict) else leaf) if v is not None and c.cell_type(k).kind == "fixed"}
            cells = {tuple(k): v for k, v in got["cells"]}
            assert set(cells) == set(expected), (pin, cube, list(set(cells) ^ set(expected))[:3])
            for k, v in expected.items():
                assert same(cells[k], v), (pin, c.names(k), cells[k], v)
            if pin is not None:
                assert got["stored"] == stored[pin][cube], (pin, cube)
            counts["dumped"] += len(expected) if pin is not None else 0
    # The last pin gone, nothing is kept (but for a sandbox still open, which holds its version).
    assert results[-1]["size"] == [0, 0] if sandbox_version is None else results[-1]["size"][0] == 1
    assert all(counts.values()), counts  # no vacuous pass
