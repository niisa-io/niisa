# SPDX-License-Identifier: AGPL-3.0-only
"""Export a model directory for the Rust engine.

The Python side already parses and checks models and rules, so the Rust engine reads a compiled
form instead of reimplementing the front end:

- engine/model.json: dimensions (elements, children with weights, numeric types), cubes, rules
  as resolved syntax trees with driver choices and global ranks, and the stored aggregate views.
- engine/<Cube>.bin: input cells as raw little-endian arrays (one u32 element-id column per
  dimension, then one i64 column of values, each scaled to its own cell type's fixed-point
  scale; the header's scale field is the cube's largest scale, used for float cells).

Element IDs are the Python model's IDs, so coordinates can be compared between implementations.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .errors import DataError
from .incremental import IncrementalEngine
from .model import Cube, Dimension, Model, normalise
from .rules import BinOp, Call, DateOf, Elem, Leaves, Lookup, Neg, Num, Parent, Ref, Rule, Stet, TextIs
from .subsets import subset_json

MAGIC = b"MOLAPCU2"  # values at each cell's own scale (MOLAPCUB, still readable, used the cube's)


def cube_scale(cube: Cube) -> int:
    scales = [2, cube.default_type.scale]
    for pos in cube.type_dimensions:
        for element in cube.dims[pos].elements:
            if element.numeric_type is not None and element.numeric_type.kind == "fixed":
                scales.append(element.numeric_type.scale)
    return max(scales)


def _type(numeric_type) -> Optional[dict]:
    if numeric_type is None:
        return None
    return {"kind": numeric_type.kind, "scale": numeric_type.scale}


def _expr(node, refs: List[Ref]) -> dict:
    if isinstance(node, Num):
        return {"t": "num", "v": str(node.value)}
    if isinstance(node, Ref):
        return {"t": "ref", "i": next(i for i, r in enumerate(refs) if r is node)}
    if isinstance(node, BinOp):
        return {"t": "bin", "op": node.op, "l": _expr(node.left, refs), "r": _expr(node.right, refs)}
    if isinstance(node, Neg):
        return {"t": "neg", "x": _expr(node.operand, refs)}
    if isinstance(node, Elem):
        return {"t": "elem", "p": node.pos, "e": node.eid}
    if isinstance(node, Stet):
        return {"t": "stet"}
    if isinstance(node, Parent):  # 4b.3a: the parent of the cell's element in position p
        return {"t": "parent", "p": node.pos, "of": [[e, q] for e, q in sorted(node.of.items())],
                **({"f": node.fn, "n": node.offset} if node.fn != "parent" else {})}  # prev and next (4b.4)
    if isinstance(node, Lookup):  # a text read as an element of position p
        return {"t": "lookup", "x": _expr(node.node, refs), "p": node.pos}
    if isinstance(node, DateOf):  # 4b.3: a text read as a date's day number
        return {"t": "date", "i": next(i for i, r in enumerate(refs) if r is node.ref), "explicit": node.explicit}
    if isinstance(node, TextIs):
        return {"t": "text_is", "i": next(i for i, r in enumerate(refs) if r is node.ref), "v": node.text, "neg": node.negate}
    if isinstance(node, Leaves):  # avgleaves, countleaves, lastleaf: the leaves under the cell
        return {"t": "leaves", "f": node.fn, "i": next(i for i, r in enumerate(refs) if r is node.ref), "p": node.pos}
    if isinstance(node, Call):
        return {"t": "call", "f": node.name, "a": [_expr(a, refs) for a in node.args]}
    raise TypeError(node)


def _materialise(cube: Cube, rule: Rule) -> bool:
    """Rule-driven leaf cells are stored unless they are float-typed (ratios), which never consolidate.
    A totals_only rule calculates no leaf cells."""
    if rule.level == "totals_only":
        return False
    coord = []
    for pos, dim in enumerate(cube.dims):
        allowed = rule.target_sets.get(pos)
        leaves = [e for e in (sorted(allowed) if allowed is not None else dim.leaf_ids) if dim.is_leaf(e)]
        coord.append(leaves[0])
    return cube.cell_type(tuple(coord)).kind == "fixed"


def default_views(cube: Cube) -> List[dict]:
    """Stored aggregate views for reads. Type dimensions, flat dimensions and Time stay at leaf level
    (months roll up to quarters and years at read time); every other dimension is at its top in a
    summary view, and each hierarchy of each other dimension gets a view at its middle depth.
    Attribute cubes have none: every element is its own cell there, nothing is summed."""
    if cube.kind == "attribute":
        return []
    keep_leaf = set(cube.type_dimensions)
    trees = {pos: [h for h, r in dim.view_hierarchies().items() if is_tree(dim, r)] for pos, dim in enumerate(cube.dims)}
    for pos, dim in enumerate(cube.dims):
        if not trees[pos] or dim.name.lower() == "time":
            keep_leaf.add(pos)
    others = [p for p in range(len(cube.dims)) if p not in keep_leaf]

    def levels(special: Dict[int, dict]) -> List[dict]:
        out = []
        for pos, dim in enumerate(cube.dims):
            if pos in special:
                out.append(special[pos])
            elif pos in keep_leaf:
                out.append({"kind": "leaf"})
            else:
                out.append({"kind": "depth", "hierarchy": trees[pos][0], "depth": 0})
        return out

    views = [{"name": "summary", "levels": levels({})}]
    for pos in others:
        dim = cube.dims[pos]
        for hierarchy in trees[pos]:
            depth = _hierarchy_depth(dim, dim.view_hierarchies()[hierarchy])
            mid = max(1, (depth - 1 + 1) // 2) if depth > 1 else 0
            views.append({"name": f"{dim.name}/{hierarchy}@{mid}",
                          "levels": levels({pos: {"kind": "depth", "hierarchy": hierarchy, "depth": mid}})})
    return views


def is_tree(dim: Dimension, root: int) -> bool:
    """A hierarchy views can aggregate by: each element once below its root, integer weights.
    (The engine applies the same test.)"""
    seen, stack = set(), [root]
    while stack:
        eid = stack.pop()
        if eid in seen:
            return False
        seen.add(eid)
        for child, w in dim.elements[eid].children:
            if not isinstance(w, int) or abs(w) >= 2 ** 31:
                return False
            stack.append(child)
    return True


def _w(w) -> "int | str":
    """A weight for the engine's JSON: an int, or an exact fraction 'n/d'."""
    return w if isinstance(w, int) else f"{w.numerator}/{w.denominator}"


def _hierarchy_depth(dim: Dimension, root: int) -> int:
    def walk(eid: int) -> int:
        children = dim.elements[eid].children
        return 1 + (max(walk(c) for c, _ in children) if children else 0)

    return walk(root)


def export_model(model: Model) -> dict:
    planner = IncrementalEngine(model)  # driver choices and global rule ranks
    dims = list(model.dimensions.values())
    dim_index = {id(d): i for i, d in enumerate(dims)}
    out_dims = []
    for dim in dims:
        out_dims.append({
            "name": dim.name,
            "hierarchies": [{"name": h, "root": r} for h, r in dim.hierarchies.items()],
            "elements": [
                {"name": e.name, "type": _type(e.numeric_type), "hierarchy": e.hierarchy,
                 "children": [[c, _w(w)] for c, w in e.children], **({"deleted": True} if e.deleted else {})}
                for e in dim.elements
            ],
        })
    cube_index = {name: i for i, name in enumerate(model.cubes)}
    out_cubes = []
    for cube in model.cubes.values():
        rules = []
        for rule in cube.rules:
            refs = rule.refs
            drivers = planner.drivers[(cube.name, rule.name)]
            rules.append({
                "name": rule.name,
                "level": rule.level,
                "materialise": _materialise(cube, rule),
                "rank": planner.rank[(cube.name, rule.name)],
                "target": [[pos, sorted(ids)] for pos, ids in sorted(rule.target_sets.items())],
                "refs": [{"cube": cube_index[r.cube.name], "same_cube": r.same_cube,
                          "overrides": [[p, e] for p, e in sorted(r.overrides.items())],
                          "shared": [[a, b] for a, b in r.shared],
                          # input([X]) (4b.2c): 1 as written in this cube, 2 naming another
                          **({"held": 1 if r.held_of is None else 2} if r.held else {}),
                          # lookups (4b.3a): [position in the read cube, a reference or parent()]
                          **({"lookups": [[p, _expr(n, refs)] for p, n in sorted(r.lookups.items())]} if r.lookups else {}),
                          **({"attr": True} if r.attr_of is not None else {})} for r in refs],
                "drivers": [i for i, r in enumerate(refs) if any(r is d for d in drivers)],
                "expr": _expr(rule.expr, refs),
                "text": rule.text,
                **({"stet_ref": next(i for i, r in enumerate(refs) if r is rule.stet_ref)} if rule.stet_ref is not None else {}),
            })
        out_cubes.append({
            "name": cube.name,
            "kind": cube.kind,
            # attribute: the dimension's index; input (4b.2c): the cube's
            # link (4b.5): none here; api.json names the source
            "of": None if cube.of is None or cube.kind == "link" else cube_index[cube.of] if cube.kind == "input" else dim_index[id(model.dimensions[cube.of])],
            "dims": [dim_index[id(d)] for d in cube.dims],
            "type_dims": cube.type_dimensions,
            "default_type": _type(cube.default_type),
            "scale": cube_scale(cube),
            "rules": rules,
            "views": default_views(cube),
        })
    return {"model": model.name, "dims": out_dims, "cubes": out_cubes}


def row_scales(cube: Cube, columns: List[np.ndarray]) -> np.ndarray:
    """The scale each row's value is stored at: its cell's type (the first typed element across
    the cube's type dimensions, else fixed(2)), but at least 2. Float cells keep the cube's scale."""
    rows = len(columns[0]) if columns else 0
    scales = np.full(rows, -1, dtype=np.int64)
    for pos in cube.type_dimensions:
        table = np.array([
            -1 if e.numeric_type is None else (e.numeric_type.scale if e.numeric_type.kind == "fixed" else cube_scale(cube))
            for e in cube.dims[pos].elements], dtype=np.int64)
        scales = np.where(scales == -1, table[columns[pos]], scales)
    return np.maximum(np.where(scales == -1, cube.default_type.scale, scales), 2)  # never stored below 2 places


def text_rows(cube: Cube, columns: List[np.ndarray]) -> np.ndarray:
    """Which rows are text cells: the first typed element across the type dimensions decides."""
    rows = len(columns[0]) if columns else 0
    kinds = np.full(rows, -1, dtype=np.int64)  # -1 untyped so far, 1 text, 0 another type
    for pos in cube.type_dimensions:
        table = np.array([-1 if e.numeric_type is None else int(e.numeric_type.kind == "text") for e in cube.dims[pos].elements],
                         dtype=np.int64)
        kinds = np.where(kinds == -1, table[columns[pos]], kinds)
    return kinds == 1


def _scaled_int64(column: pa.ChunkedArray, scales: np.ndarray) -> np.ndarray:
    """Values as integers at each row's own scale; raises if a value has more decimals."""
    from decimal import Decimal

    parts, at = [], 0
    for chunk in column.chunks:
        target = scales[at:at + len(chunk)]
        at += len(chunk)
        if pa.types.is_decimal(chunk.type):
            raw = np.frombuffer(chunk.buffers()[1], dtype="<i8")[chunk.offset * 2:(chunk.offset + len(chunk)) * 2]
            values = raw[0::2].copy()
            diff = target - chunk.type.scale
            up, down = diff >= 0, diff < 0
            values[up] *= 10 ** diff[up]
            factor = 10 ** (-diff[down])
            if np.any(values[down] % factor):
                raise ValueError("a value has more decimals than its cell type allows")
            values[down] //= factor
        else:
            values = np.array([int(Decimal(str(v)).scaleb(int(s))) for v, s in zip(chunk.to_pylist(), target)], dtype=np.int64)
        parts.append(values)
    return np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)


def _ids(column: pa.ChunkedArray, dim: Dimension) -> np.ndarray:
    parts = []
    for chunk in column.chunks:
        if pa.types.is_dictionary(chunk.type):
            lookup = np.array([dim.resolve(n).id for n in chunk.dictionary.to_pylist()], dtype=np.uint32)
            parts.append(lookup[chunk.indices.to_numpy(zero_copy_only=False)])
        else:
            names = chunk.to_pylist()
            cache: Dict[str, int] = {}
            parts.append(np.array([cache.setdefault(n, dim.resolve(n).id) for n in names], dtype=np.uint32))
    return np.concatenate(parts) if parts else np.empty(0, dtype=np.uint32)


def export_api(model: Model) -> dict:
    """What the Rust server shows agents and needs to resolve names: descriptions, units, types,
    aliases, parents and children with weights, cube descriptions and rule text. Element ids are
    positions, as in export_model."""
    used = {pair for c in model.cubes.values() for pair in getattr(c, "_rule_subsets", set())}  # subsets rule targets name
    dims = list(model.dimensions.values())
    index = {id(d): i for i, d in enumerate(dims)}
    return {
        "name": model.name,
        "description": model.description,
        "settings": model.settings,
        "dimensions": [{
            "name": d.name,
            "description": d.description,
            "hierarchies": [[h, r] for h, r in d.hierarchies.items()],
            "default": d.default,
            **({"display_alias": d.display_alias} if d.display_alias else {}),
            **({"closed_through": d.closed_through} if d.closed_through is not None else {}),
            **({"attributes": [[n, k, str(ty) if k == "numeric" else None] for n, (k, ty) in d.attribute_defs.items()]}
               if d.attribute_defs else {}),
            **({"deleted_attributes": [n for n in d.attribute_defs if normalise(n) in d.attr_deleted]} if d.attr_deleted else {}),
            **({"attribute_descriptions": dict(d.attr_descriptions)} if d.attr_descriptions else {}),
            "elements": [{
                "name": e.name,
                "description": e.description,
                "unit": e.unit,
                "type": None if e.numeric_type is None else str(e.numeric_type),
                "aliases": list(e.aliases),
                "hierarchy": e.hierarchy,
                "children": [[c, _w(w)] for c, w in e.children],
                "parents": [[p, _w(w)] for p, w in e.parents],
                **({"format": e.format} if e.format else {}),
                **({"deleted": True} if e.deleted else {}),
            } for e in d.elements],
            "subsets": [{**subset_json(s), **({"in_rules": True} if (d.name, s.name) in used else {})} for s in d.subsets.values()],
            **({"deleted": True} if d.deleted else {}),
        } for d in dims],
        "cubes": [{
            "name": c.name,
            "kind": c.kind,
            **({"of": c.of} if c.of else {}),
            "description": c.description,
            "dims": [index[id(d)] for d in c.dims],
            "type_dims": list(c.type_dimensions),
            "default_type": str(c.default_type),
            "rules": [r.text for r in c.rules],
            **({"default_format": c.default_format} if getattr(c, "default_format", None) else {}),
            **({"rule_descriptions": [r.description for r in c.rules]} if any(r.description for r in c.rules) else {}),
            **({"deleted": True} if c.deleted else {}),
        } for c in model.cubes.values()],
        # links (4b.5), for the server that fills them
        **({"links": [{"name": l.name, "model": l.model, "cube": l.cube, "pins": dict(l.pins),
                       "map": {k: {"dimension": s.dimension, "attribute": s.attribute} for k, s in l.map.items()}}
                      for l in getattr(model, "links", {}).values()]} if getattr(model, "links", None) else {}),
    }


def holds_commits(engine_dir: Path) -> bool:
    """Whether an engine directory holds commits (persist.rs pending_commits): a state version
    above 0, or commit records in the log."""
    state = engine_dir / "state.json"
    if state.exists() and json.loads(state.read_text()).get("version", 0) > 0:
        return True
    log = engine_dir / "commits.log"
    return log.exists() and b'"kind":"commit"' in log.read_bytes()


def drop_file_list(engine_dir: Path) -> None:
    """Take away the engine's list of its files (manifest.rs), which this exporter does not keep:
    state.json's mark first, then files.json. The engine makes it again."""
    state = engine_dir / "state.json"
    if state.exists():
        doc = json.loads(state.read_text())
        if doc.pop("files", None) is not None:
            doc.pop("crc32", None)
            state.write_text(json.dumps(doc, separators=(",", ":")))
    (engine_dir / "files.json").unlink(missing_ok=True)


def export_dir(model_dir: "str | Path", out: Optional["str | Path"] = None) -> Path:
    model_dir = Path(model_dir)
    out = Path(out) if out else model_dir / "engine"
    out.mkdir(parents=True, exist_ok=True)
    if holds_commits(out):
        raise DataError(f"{out} holds committed changes that are not in the model's data files; exporting would replace them.", None,
                        "Use niisa compile MODEL_DIR --out DIR, which keeps them when the change only adds (or --discard-commits to drop them).")
    drop_file_list(out)
    model = Model.load(model_dir)
    with open(out / "model.json", "w") as handle:
        json.dump(export_model(model), handle)
    with open(model_dir / "model.json" if model_dir.is_dir() else model_dir) as handle:  # the document, for structure changes (8a)
        source = json.load(handle)
    with open(out / "source.json", "w") as handle:
        json.dump(source, handle)
    with open(out / "api.json", "w") as handle:
        json.dump(export_api(model), handle)
    for cube in model.cubes.values():
        if cube.kind == "attribute":
            _export_attributes(model, model_dir, cube, out)
            continue
        source = model_dir / "data" / f"{cube.name}.parquet"
        if not source.exists():
            source = model_dir / "data" / f"{cube.name}.csv"
        if not source.exists():
            continue
        if source.suffix == ".csv":
            import pyarrow.csv as pacsv

            types = {d.name: pa.string() for d in cube.dims}
            types["value"] = pa.string()
            table = pacsv.read_csv(source, convert_options=pacsv.ConvertOptions(column_types=types))
        else:
            table = pq.read_table(source)
        scale = cube_scale(cube)
        columns = [_ids(table.column(d.name), d) for d in cube.dims]
        # Text cells go to <Cube>.text (JSON, in coordinate order; empty text is no cell).
        text = text_rows(cube, columns)
        text_path = out / f"{cube.name}.text"
        if text.any():
            values_text = table.column("value").to_pylist()
            cells = {}
            for row in np.nonzero(text)[0]:
                s = values_text[row]
                key = tuple(int(col[row]) for col in columns)
                if s is None or s == "":
                    cells.pop(key, None)
                else:
                    cells[key] = str(s)
            with open(text_path, "w") as handle:
                json.dump({"format": 1, "cells": [[list(k), v] for k, v in sorted(cells.items())]}, handle)
            keep = ~text
            table = table.filter(pa.array(keep))
            columns = [col[keep] for col in columns]
        elif text_path.exists():
            text_path.unlink()
        values = _scaled_int64(table.column("value"), row_scales(cube, columns))
        with open(out / f"{cube.name}.bin", "wb") as handle:
            handle.write(MAGIC + struct.pack("<IQI", len(cube.dims), len(values), scale))
            for col in columns:
                handle.write(col.astype("<u4").tobytes())
            handle.write(values.astype("<i8").tobytes())
    return out


def _export_attributes(model: Model, model_dir: Path, cube: Cube, out: Path) -> None:
    """An attribute cube's values (from the model document, then data/<Dimension>.attributes.csv)
    as its engine files: numbers in <Cube>.bin, text in <Cube>.text."""
    from decimal import Decimal

    from .data import load_attribute_file

    values = dict(model.attribute_data.get(cube.name, {}))
    file = model_dir / "data" / f"{cube.of}.attributes.csv"
    if file.exists():
        load_attribute_file(model, cube, file, values)
    numbers = sorted((k, v) for k, v in values.items() if not isinstance(v, str))
    texts = sorted((k, v) for k, v in values.items() if isinstance(v, str))
    text_path = out / f"{cube.name}.text"
    if texts:
        with open(text_path, "w") as handle:
            json.dump({"format": 1, "cells": [[list(k), v] for k, v in texts]}, handle)
    elif text_path.exists():
        text_path.unlink()
    columns = [np.array([k[p] for k, _ in numbers], dtype=np.uint32) for p in range(2)]
    scales = row_scales(cube, columns)
    ints = np.array([int(Decimal(v).scaleb(int(s))) for (_, v), s in zip(numbers, scales)], dtype=np.int64)
    with open(out / f"{cube.name}.bin", "wb") as handle:
        handle.write(MAGIC + struct.pack("<IQI", 2, len(numbers), cube_scale(cube)))
        for col in columns:
            handle.write(col.astype("<u4").tobytes())
        handle.write(ints.astype("<i8").tobytes())
