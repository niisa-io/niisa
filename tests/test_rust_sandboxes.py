# SPDX-License-Identifier: AGPL-3.0-only
"""Differential tests for sandboxes: the Rust engine's overlays against copies of the Python reference.

A random script interleaves base writes, sandbox writes, reads and dumps in the base and in up to
three open sandboxes, and opens, commits and discards sandboxes along the way. The oracle for a
sandbox is a copy of the reference engine taken when it opened, as the Python API makes one, so a
sandbox must go on seeing the base it branched from while other writes land in the base.
Committing replays the sandbox's inputs into the base, as commit_sandbox does.
"""

import copy
import json
import os
import random
import subprocess

from decimal import Decimal

import pytest

from niisa_ref.api import _collect
from niisa_ref.data import load_model_dir
from niisa_ref.errors import DataError
from niisa_ref.export import export_dir
from niisa_ref.generator import generate
from niisa_ref.incremental import IncrementalEngine
from test_rust_engine import SLOW, binary, make_ops, same  # noqa: F401 (binary is a fixture)


def sandbox_script(model, data, rng, steps):
    """Base ops from make_ops, each routed to the base or an open sandbox, with sandboxes
    opened, committed and discarded in between."""
    index = {name: i for i, name in enumerate(model.cubes)}
    script = []  # (target, kind, cube, coord, value); target None is the base
    open_ids, next_id = [], 1
    for kind, cube, coord, value in make_ops(model, data, rng, steps, dump_every=20):
        roll = rng.random()
        if roll < 0.06 and len(open_ids) < 3:
            script.append((next_id, "open", None, None, None))
            open_ids.append(next_id)
            next_id += 1
        elif roll < 0.09 and open_ids:
            script.append((open_ids.pop(rng.randrange(len(open_ids))), "commit", None, None, None))
        elif roll < 0.11 and open_ids:
            script.append((open_ids.pop(rng.randrange(len(open_ids))), "discard", None, None, None))
        target = rng.choice(open_ids) if open_ids and rng.random() < 0.6 else None
        script.append((target, kind, cube, coord, value))
        if kind == "w" and target is not None and cube == "Finance" and rng.random() < 0.35:
            # Headcount at a new cell feeds allocation cells the base does not have; a later
            # headcount write in the sandbox changes their denominator, found by scan.
            extra = headcount_cell(model, coord, rng)
            if extra is not None:
                script.append((target, "w", "Finance", extra, Decimal(rng.randint(1, 500)).scaleb(-1)))
        if kind == "w" and target is not None and rng.random() < 0.7:
            # A total above the cell just written, where the sandbox differs from the base.
            dims = model.cube(cube).dims
            total = tuple(rng.choice(sorted(d.ancestor_weights(e))) if rng.random() < 0.7 else e
                          for d, e in zip(dims, coord))
            script.append((target, "r", cube, total, None))
        if kind == "dump" and target is None:
            # Check every open sandbox's whole store at the same moments as the base's.
            script += [(sid, "dump", cube, None, None) for sid in open_ids]
    for sid in open_ids:
        script.append((sid, "dump", "Finance", None, None))
        script.append((sid, "dump", "FX", None, None))
    return script, index


def headcount_cell(model, coord, rng):
    """A Headcount input next to a written cell, in a random department, if the model has one."""
    finance = model.cube("Finance")
    names = [d.name for d in finance.dims]
    if "Account" not in names or "Department" not in names:
        return None
    account, department = finance.dims[names.index("Account")], finance.dims[names.index("Department")]
    try:
        headcount = account.resolve("Headcount").id
    except Exception:
        return None
    cell = list(coord)
    cell[names.index("Account")] = headcount
    cell[names.index("Department")] = rng.choice(department.leaf_ids)
    try:
        finance.check_input(tuple(cell), None)
    except DataError:
        return None
    return tuple(cell)


def encode(script, index):
    """The ops file. A commit is the sandbox's inputs written to the base, then the sandbox dropped."""
    writes = {}
    lines = []
    for target, kind, cube, coord, value in script:
        if kind == "open":
            writes[target] = {}
            lines.append({"sb_new": target})
        elif kind == "discard":
            lines.append({"sb_drop": target})
        elif kind == "commit":
            batch = [[index[c], list(k), format(v, "f")] for (c, k), v in writes[target].items()]
            lines.append({"w": batch})
            lines.append({"sb_drop": target})
        elif kind == "w":
            w = [[index[cube], list(coord), format(value, "f")]]
            if target is None:
                lines.append({"w": w})
            else:
                writes[target][(cube, coord)] = value
                lines.append({"sb_w": [target, w]})
        elif kind == "r":
            lines.append({"r": [index[cube], list(coord)]} if target is None else {"sb_r": [target, index[cube], list(coord)]})
        else:
            lines.append({"dump": index[cube]} if target is None else {"sb_dump": [target, index[cube]]})
    return lines


def run(binary, engine_dir, lines, tmp_path, adapt_every, prefer_views, enum_limit=None):
    path = tmp_path / "ops.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    env = {**os.environ, "NIISA_ADAPT_EVERY": str(adapt_every), "NIISA_CHECK": "1"}
    if prefer_views:
        env["NIISA_PREFER_VIEWS"] = "1"
    if enum_limit is not None:
        env["NIISA_ENUM_LIMIT"] = str(enum_limit)
    out = subprocess.run([str(binary), "verify", str(engine_dir), str(path)], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-2000:]
    return [json.loads(line) for line in out.stdout.splitlines()]


def check(model, data, script, results):
    shared = {}
    _collect(model, shared)
    base = IncrementalEngine(model, data)
    sandboxes, writes = {}, {}
    results = iter(results)
    counts = {"sandbox_headcount_writes": 0, "sandbox_reads": 0, "sandbox_reads_unlike_base": 0, "sandbox_dumped": 0, "base_writes_under_open_sandboxes": 0, "commits": 0}
    for target, kind, cube, coord, value in script:
        if kind == "open":
            sandboxes[target] = copy.deepcopy(base, dict(shared))
            writes[target] = {}
            assert next(results).get("ok")
            continue
        if kind in ("commit", "discard"):
            if kind == "commit":
                assert next(results).get("ok")  # the sandbox's inputs written to the base
                for (c, k), v in writes[target].items():
                    base.write(c, k, v)
                counts["commits"] += 1
            assert next(results).get("ok")  # the sandbox dropped
            del sandboxes[target], writes[target]
            continue
        engine = base if target is None else sandboxes[target]
        result = next(results)
        if kind == "w":
            assert result.get("ok"), result
            engine.write(cube, coord, value)
            if target is None:
                counts["base_writes_under_open_sandboxes"] += bool(sandboxes)
            else:
                writes[target][(cube, coord)] = value
                counts["sandbox_headcount_writes"] += model.cube(cube).names(coord).get("Account") == "Headcount"
        elif kind == "r":
            expected = engine.value(cube, coord)
            label = "base" if target is None else f"sandbox {target}"
            assert same(result["v"], expected), (label, model.cube(cube).names(coord), result["v"], expected)
            counts["sandbox_reads"] += target is not None and expected is not None
            counts["sandbox_reads_unlike_base"] += target is not None and expected != base.value(cube, coord)
        else:
            c = model.cube(cube)
            leaf = engine.leaf_cells(cube)
            expected = {k: v for k, v in (leaf.items() if isinstance(leaf, dict) else leaf)
                        if v is not None and c.cell_type(k).kind == "fixed"}
            got = {tuple(k): v for k, v in result["cells"]}
            label = "base" if target is None else f"sandbox {target}"
            assert set(got) == set(expected), (label, cube, len(got), len(expected), list(set(got) ^ set(expected))[:3])
            for k, v in expected.items():
                assert same(got[k], v), (label, c.names(k), got[k], v)
            counts["sandbox_dumped"] += len(expected) if target is not None else 0
    # Guard against a vacuous pass.
    assert all(n > 0 for n in counts.values()), counts
    return counts


# Scans: forced (limit 0) to reach the scan path on small models, or the engine's own limit.
VIEWS = pytest.mark.parametrize("adapt_every,prefer_views,enum_limit",
                                [(0, False, None), (0, True, 0), (7, True, 0)],
                                ids=["fixed-views", "views-first-scans", "adaptive-views-first-scans"])


@pytest.mark.parametrize("preset,cells,steps,seed", [
    ("tiny", None, 500, 4),
    ("tiny", None, 500, 5),
    pytest.param("standard", 30_000, 200, 6, marks=SLOW),
    pytest.param("deep_wide", 30_000, 200, 7, marks=SLOW)])
@VIEWS
def test_sandboxes_match_reference(binary, tmp_path, preset, cells, steps, seed, adapt_every, prefer_views, enum_limit):
    generate(preset, tmp_path / "m", cells=cells, seed=13)
    engine_dir = export_dir(tmp_path / "m")
    model, data = load_model_dir(tmp_path / "m")
    script, index = sandbox_script(model, data, random.Random(seed), steps)
    results = run(binary, engine_dir, encode(script, index), tmp_path, adapt_every, prefer_views, enum_limit)
    check(model, data, script, results)
