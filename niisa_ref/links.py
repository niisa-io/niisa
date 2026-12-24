# SPDX-License-Identifier: AGPL-3.0-only
"""Links between models (stage plan 4b.5): a read-only cube of one model holding a slice of
another model's cube, read by rules like any cube.

A link is declared in the reading model's document:

    "links": [{"name": "Payroll Link", "model": "HR", "cube": "Payroll",
               "pins": {"Payroll Measure": "Gross Salary"},
               "map": {"Versions": "Version",
                       "Years": {"dimension": "Month", "attribute": "Year"},
                       "Months": {"dimension": "Month", "attribute": "Month"}},
               "type": "fixed(2)"}]

The link cube's dimensions are the map's keys (dimensions of the reading model), in order. Each
takes its element from the source cell: a source dimension's element of the same name (alias
too), or a source attribute's value naming it. Source dimensions neither mapped nor pinned are
summed (read at their top). The cube holds the source's committed values, filled when the server
loads and after each change to the source's base (only changed cells are written); it is never
versioned, and nothing writes it but the link."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Dict, List, Mapping, Optional, Tuple

from .errors import ModelError, closest
from .model import Coord, Cube, Dimension, Model, NumericType, normalise

LINK_KEYS = ("name", "model", "cube", "pins", "map", "type", "description", "deleted")


@dataclass
class Source:
    """Where a link cube's dimension takes its element: a source dimension, by name or attribute."""
    dimension: str
    attribute: Optional[str] = None


@dataclass
class Link:
    name: str
    model: str
    cube: str
    pins: Dict[str, str] = field(default_factory=dict)
    map: Dict[str, Source] = field(default_factory=dict)  # link cube dimension -> source


def parse_links(specs: object, dims: Mapping[str, Dimension]) -> List[Tuple[Link, List[Dimension], str]]:
    """The document's links: each with its cube's dimensions and type. Checks only what this
    model knows; the source is checked when the server links the models (check_link)."""
    if specs is None:
        return []
    if not isinstance(specs, list):
        raise ModelError("The model document's 'links' is not a list.",
                         suggestion='Write "links": [{"name": ..., "model": ..., "cube": ..., "map": {...}}].')
    by_norm = {normalise(n): d for n, d in dims.items()}
    out = []
    for spec in specs:
        if not isinstance(spec, Mapping) or not all(isinstance(spec.get(k), str) and spec.get(k) for k in ("name", "model", "cube")):
            raise ModelError("A link needs a name, the model it reads and the cube there.",
                             suggestion='Write {"name": "Payroll Link", "model": "HR", "cube": "Payroll", "map": {"Version": "Version"}}.')
        unknown = [k for k in spec if k not in LINK_KEYS]
        if unknown:
            raise ModelError(f"Link '{spec['name']}' has unknown key '{unknown[0]}'.", list(LINK_KEYS))
        link = Link(str(spec["name"]), str(spec["model"]), str(spec["cube"]), {str(k): str(v) for k, v in (spec.get("pins") or {}).items()})
        cube_dims = []
        for target, source in (spec.get("map") or {}).items():
            if normalise(target) not in by_norm:
                raise ModelError(f"Link '{link.name}' maps dimension '{target}', which this model does not have.",
                                 closest(target, list(dims)) or list(dims), "Map the reading model's dimensions (the keys) to the source's.")
            dim = by_norm[normalise(target)]
            if isinstance(source, str):
                link.map[dim.name] = Source(source)
            elif isinstance(source, Mapping) and isinstance(source.get("dimension"), str):
                link.map[dim.name] = Source(source["dimension"], source.get("attribute"))
            else:
                raise ModelError(f"Link '{link.name}' maps '{target}' to {source!r}.",
                                 suggestion='Name a source dimension, "Version", or {"dimension": "Month", "attribute": "Year"}.')
            cube_dims.append(dim)
        if not cube_dims:
            raise ModelError(f"Link '{link.name}' maps no dimension.", suggestion="Map at least one of this model's dimensions to the source's.")
        out.append((link, cube_dims, str(spec.get("type", "fixed(2)"))))
    return out


def _find(names, wanted: str, what: str, link: Link):
    hit = next((n for n in names if normalise(n) == normalise(wanted)), None)
    if hit is None:
        raise ModelError(f"Link '{link.name}' names {what} '{wanted}', which {link.model}::{link.cube} does not have.",
                         closest(wanted, list(names)) or list(names))
    return hit


def _top(dim: Dimension) -> int:
    """The element a summed dimension is read at, the one a read uses (model.default_name): its
    default, else the top of its first hierarchy, else its one top element."""
    if dim.default is not None:
        return dim.default
    if dim.hierarchies:
        return next(iter(dim.hierarchies.values()))
    roots = dim.roots
    if len(roots) == 1:
        return roots[0]
    if len(dim.elements) == 1:
        return 0
    raise ModelError(f"Dimension '{dim.name}' has no single top element to sum over.", [dim.elements[r].name for r in roots],
                     "Pin it in the link, or give the dimension a default.")


@dataclass
class Plan:
    """A link resolved against its source: the source cube, the element each source position is
    read at (pins and tops), and per link cube position its source position and attribute."""
    cube: Cube
    fixed: Dict[int, int]
    mapped: List[Tuple[int, Optional[str]]]


def check_link(link: Link, source: Model) -> Plan:
    cube = source.cube(link.cube)
    names = [d.name for d in cube.dims]
    fixed: Dict[int, int] = {}
    for dname, element in link.pins.items():
        pos = cube.dim_index(_find(names, dname, "dimension", link))
        fixed[pos] = cube.dims[pos].resolve(element).id
    mapped = []
    for target, src in link.map.items():
        pos = cube.dim_index(_find(names, src.dimension, "dimension", link))
        if pos in fixed:
            raise ModelError(f"Link '{link.name}' both pins and maps '{cube.dims[pos].name}'.", suggestion="Pin a dimension or map it, not both.")
        if src.attribute is not None:
            _find(cube.dims[pos].live_attributes(), src.attribute, f"an attribute of {cube.dims[pos].name}:", link)
        mapped.append((pos, src.attribute))
    used = {p for p, _ in mapped} | set(fixed)
    for pos, dim in enumerate(cube.dims):
        if pos not in used:
            fixed[pos] = _top(dim)
    return Plan(cube, fixed, mapped)


def _rows(plan: Plan, target: Cube, source_engine, source_model: Model):
    """Per combination of the mapped source elements among the cube's cells under the pins and
    tops: the link cube cell it names (None when it names none), its value and the source cell."""
    from .model import attribute_cube_name
    cube = plan.cube
    combos = set()
    for coord in source_engine.leaf[cube.name]:
        if all(coord[p] in cube.dims[p].leaf_set_under(e) for p, e in plan.fixed.items()):
            combos.add(tuple(coord[p] for p, _ in plan.mapped))
    for combo in sorted(combos):
        cell = [0] * len(cube.dims)
        for p, e in plan.fixed.items():
            cell[p] = e
        for (p, _), e in zip(plan.mapped, combo):
            cell[p] = e
        value = source_engine.value(cube.name, tuple(cell))
        if value is None or isinstance(value, str):
            continue
        key = []
        for k, ((p, attribute), e) in enumerate(zip(plan.mapped, combo)):
            sdim = cube.dims[p]
            if attribute is None:
                name: Optional[str] = sdim.elements[e].name
            else:
                acube = source_model.cubes[attribute_cube_name(sdim.name)]
                aid = acube.dims[1].resolve(attribute).id
                raw = source_engine.value(acube.name, (e, aid))
                name = None if raw is None else str(raw)
            tdim = target.dims[k]
            if name is None or not tdim.has(name):
                key = None
                break
            key.append(tdim.resolve(name).id)
        yield (None if key is None else tuple(key)), value, tuple(cell)


def link_cells(link: Link, plan: Plan, target: Cube, source_engine, source_model: Model) -> Dict[Coord, Decimal]:
    """The link cube's cells from the source's base: for each source cell under the pins and
    tops, the mapped elements' combination is read once at (mapped, pins, tops), and its value
    goes to the link cube's cell those elements name. Values mapping to the same cell add up."""
    out: Dict[Coord, Decimal] = {}
    scale = target.default_type.scale
    for key, value, _ in _rows(plan, target, source_engine, source_model):
        if key is not None:
            out[key] = out.get(key, Decimal(0)) + Decimal(value)
    return {k: v.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_EVEN) for k, v in out.items()
            if v.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_EVEN) != 0}


SOURCES_SHOWN = 20


def link_sources(link: Link, plan: Plan, target: Cube, coord: Coord, source_engine, source_model: Model) -> dict:
    """Where a link cube cell's value comes from (explain_cell): the source cells that add up to
    it, by name with their values (the first SOURCES_SHOWN)."""
    from .api import _out
    cells = [(cell, value) for key, value, cell in _rows(plan, target, source_engine, source_model) if key == tuple(coord)]
    out = {"model": link.model, "cube": link.cube, "cells": [
        {"cell": {d.name: d.elements[e].name for d, e in zip(plan.cube.dims, cell)}, "value": _out(value)} for cell, value in cells[:SOURCES_SHOWN]]}
    if len(cells) > SOURCES_SHOWN:
        out["more"] = len(cells) - SOURCES_SHOWN
    return out
