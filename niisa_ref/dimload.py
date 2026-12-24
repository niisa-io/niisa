# SPDX-License-Identifier: AGPL-3.0-only
"""load_dimension (stage plan 8b): a dimension's elements, parents, weights, types and attribute
values from one table, planned as the structure tools that already exist would make them, so a
load is checked, diffed, committed and reverted like any structure change.

The table has a column `element` (required), and optionally `parent` (blank: no parent from this
row), `weight` (default 1) and `type`; every other column is an attribute (declared as text when
the dimension does not have it). An element may have several rows, one per parent. Element and
parent names count as listed.

The plan, in order:
1. A dimension that does not exist yet is added whole (add_dimension), its values included.
2. Attributes the dimension lacks (add_attribute, kind text).
3. New elements (add_elements): under each existing parent that the table gives them, as an outline
   of their new descendants; a new element without a parent that has children becomes a new
   hierarchy named after it; one without either, a standalone leaf. Elements under a second parent
   are listed there by name only.
4. With move: existing elements are given exactly the table's parents and weights (move_element:
   a move where one parent goes and one comes, else parents added then taken out; reweights). Without
   move these are reported as not applied, except an existing element placed under a new top
   element, which only adds.
5. With delete: existing elements the table does not list (delete_element).
6. Attribute values that differ from what the element has (write_cells; an empty field leaves the
   value as it is)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import normalise

RESERVED = ("element", "parent", "weight", "type")
# Other names for the reserved columns, as other tools write them (case does not matter).
ALIASES = {"child": "element", ":child": "element", ":element": "element", ":parent": "parent", ":weight": "weight", ":type": "type",
           "nodetype": "type", ":nodetype": "type"}
# What the dimension export writes in its type column, and the element types C (consolidated) and
# N (numeric) other tools write: descriptions, not a type to set. S (string) is a text element.
NOT_TYPES = ("total", "numeric", "c", "n", "consolidated")
TYPE_NAMES = {"s": "text", "string": "text"}


@dataclass
class Table:
    elements: List[str] = field(default_factory=list)  # every listed name, first-seen order (rows' elements, then parents in place)
    rows: List[str] = field(default_factory=list)  # names in the element column, first-seen order
    links: List[Tuple[str, str, str]] = field(default_factory=list)  # (child, parent, weight), first-seen order
    types: Dict[str, str] = field(default_factory=dict)
    attributes: List[str] = field(default_factory=list)  # attribute columns, in order
    values: Dict[str, Dict[str, str]] = field(default_factory=dict)  # element -> attribute -> value (last non-empty wins)


def read(header: List[str], records: List[List[str]], ignore=False) -> Table:
    """The table's content; ValueError for a problem with the header or a row. Columns may use
    ALIASES. ignore: True leaves out every column other than the reserved ones; a list of names
    leaves out those (the rest load as attributes)."""
    keys = [" ".join(str(h).split()) for h in header]
    low = [ALIASES.get(k.lower(), k.lower()) for k in keys]
    if isinstance(ignore, list):
        others = {k.lower(): k for k, lk in zip(keys, low) if lk not in RESERVED}
        for name in ignore:
            if " ".join(str(name).split()).lower() not in others:
                raise ValueError(f"has no column '{name}' to ignore (other columns: {', '.join(others.values()) or 'none'})")
    skip = {k.lower() for k, lk in zip(keys, low) if lk not in RESERVED and (ignore is True or (isinstance(ignore, list) and k.lower() in {" ".join(str(n).split()).lower() for n in ignore}))}
    if "element" not in low:
        raise ValueError(f"has no 'element' column (its header is: {', '.join(keys)})")
    if len(set(low)) != len(low):
        raise ValueError("names a column twice")
    at = {k: low.index(k) for k in RESERVED if k in low}
    t = Table(attributes=[k for k, lk in zip(keys, low) if lk not in RESERVED and k.lower() not in skip])
    seen: Dict[str, str] = {}
    weights: Dict[Tuple[str, str], str] = {}

    def listed(name: str) -> str:
        key = normalise(name)
        if key not in seen:
            seen[key] = name
            t.elements.append(name)
        return seen[key]

    in_rows = set()  # the rows' names, normalised
    for n, rec in enumerate(records, start=2):
        field_of = lambda k: " ".join(str(rec[at[k]]).split()) if k in at and at[k] < len(rec) else ""  # noqa: E731
        name = field_of("element")
        if not name:
            if any(str(x).strip() for x in rec):
                raise ValueError(f"row {n} has no element")
            continue
        name = listed(name)
        if normalise(name) not in in_rows:
            in_rows.add(normalise(name))
            t.rows.append(name)
        ty = field_of("type")
        if ty and ty.lower() not in NOT_TYPES and name not in t.types:
            t.types[name] = TYPE_NAMES.get(ty.lower(), ty)
        parent = field_of("parent")
        if parent:
            parent = listed(parent)
            if normalise(parent) == normalise(name):
                raise ValueError(f"row {n} puts '{name}' under itself")
            weight = field_of("weight") or "1"
            key = (normalise(name), normalise(parent))
            if key in weights and weights[key] != weight:
                raise ValueError(f"row {n} gives '{name}' under '{parent}' weight {weight}, an earlier row {weights[key]}")
            if key not in weights:
                weights[key] = weight
                t.links.append((name, parent, weight))
        for a, k in zip(keys, low):
            if k in RESERVED or a.lower() in skip:
                continue
            v = " ".join(str(rec[keys.index(a)]).split()) if keys.index(a) < len(rec) else ""
            if v:
                t.values.setdefault(name, {})[a] = v
    if not t.elements:
        raise ValueError("has no rows")
    return t


PLAIN = re.compile(r"^-?\d+(\.\d+)?$")


def same_value(a: str, b: str) -> bool:
    """Whether two attribute values' texts are the same: equal as numbers when both are plain
    decimals ("8000" and "8000.00"), else as text."""
    if PLAIN.match(a) and PLAIN.match(b):
        from decimal import Decimal
        return Decimal(a) == Decimal(b)
    return a == b


def same_weight(a: str, b: str) -> bool:
    """Whether two weights' texts are the same number ("0.5" and "1/2")."""
    from .model import parse_weight
    try:
        return parse_weight(a, "") == parse_weight(b, "")
    except Exception:  # noqa: BLE001
        return a == b


def _weight(w: str) -> object:
    try:
        return int(w)
    except ValueError:
        return w


def _prefix(w: str) -> str:
    return {"1": "", "-1": "-", "0": "~"}.get(w, f"*{w} ")


@dataclass
class Plan:
    steps: List[Tuple[str, dict]] = field(default_factory=list)  # (tool, arguments) in order
    not_applied: List[str] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)


WRITE = 50_000  # attribute values a write step holds: every step checks the dimension's aliases


def plan(t: Table, dim_name: str, existing: Optional[dict], move: bool, delete: bool) -> Plan:
    """The steps a load makes. `existing` is None for a new dimension, else {"name": the
    dimension's name, "elements": {normalised name: (name, [(parent, weight text)], type or
    None, {attribute: value})}, "attributes": [names], "top": set of normalised names of
    elements that top a hierarchy}."""
    p = Plan()
    children: Dict[str, List[Tuple[str, str]]] = {}
    parents: Dict[str, List[Tuple[str, str]]] = {}
    for c, par, w in t.links:
        children.setdefault(normalise(par), []).append((c, w))
        parents.setdefault(normalise(c), []).append((par, w))
    if existing is None:
        cons = {}
        for par in t.elements:
            kids = children.get(normalise(par))
            if kids:
                cons[par] = [c if w == "1" else [c, _weight(w)] for c, w in kids]
        elements = {}
        for e in t.elements:
            meta = {}
            if e in t.types:
                meta["type"] = t.types[e]
            elements[e] = meta
        definition = {"name": dim_name, **({"consolidations": cons} if cons else {}),
                      **({"attributes": {a: {"kind": "text"} for a in t.attributes}} if t.attributes else {}), "elements": elements}
        p.steps.append(("add_dimension", {"dimension": definition}))
        # Attribute values as writes to its attribute cube, so they are inputs like any other (logged, revertible).
        cells = [{"cell": {dim_name: e, f"#_{dim_name}_": a}, "value": v} for e in t.elements for a, v in (t.values.get(e) or {}).items()]
        for i in range(0, len(cells), WRITE):
            p.steps.append(("write_cells", {"cube": f"#_{dim_name}", "cells": cells[i:i + WRITE]}))
        p.counts = {"elements_added": len(t.elements), "attribute_values": len(cells)}
        return p
    have = existing["elements"]
    is_new = lambda n: normalise(n) not in have  # noqa: E731
    name = lambda n: n if is_new(n) else have[normalise(n)][0]  # noqa: E731
    for a in t.attributes:
        if not any(normalise(a) == normalise(x) for x in existing["attributes"]):
            p.steps.append(("add_attribute", {"dimension": existing["name"], "name": a, "kind": "text"}))
    # 3. new elements
    emitted: set = set()

    def outline(e: str, depth: int, w: str) -> List[str]:
        line = "  " * depth + _prefix(w) + name(e)
        if not is_new(e) or normalise(e) in emitted:
            return [line]  # an existing element, or a total listed already: its name only
        emitted.add(normalise(e))
        out = [line]
        for c, cw in children.get(normalise(e), []):
            if is_new(c):
                out += outline(c, depth + 1, cw)
        return out

    new = [e for e in t.elements if is_new(e)]
    added = 0
    # Under existing parents: one step for each parent, as every step rebuilds the structure. The
    # groups come first, so that an element with two parents is spelled out in the step that adds it.
    under: Dict[str, List[Tuple[str, str]]] = {}
    for e in new:
        for par, w in parents.get(normalise(e), []):
            if not is_new(par):
                under.setdefault(name(par), []).append((e, w))
    for par, kids in under.items():
        lines = [x for e, w in kids for x in outline(e, 0, w)]
        p.steps.append(("add_elements", {"dimension": existing["name"], "under": par, "elements": lines, **_types(lines, t, have)}))
    single: List[str] = []  # standalone leaves next to each other in the table: one step

    def add_single() -> None:
        if single:
            p.steps.append(("add_elements", {"dimension": existing["name"], "elements": list(single), **_types(single, t, have)}))
            single.clear()

    for e in new:  # new tops: a hierarchy each (with existing children by name); new standalone leaves
        if parents.get(normalise(e)) or normalise(e) in emitted:
            continue
        kids = children.get(normalise(e), [])
        if kids:
            add_single()
            lines = outline(e, 0, "1")
            for c, w in kids:
                if not is_new(c):
                    lines.append("  " + _prefix(w) + name(c))
            p.steps.append(("add_elements", {"dimension": existing["name"], "hierarchy": e, "elements": lines, **_types(lines, t, have)}))
        else:
            emitted.add(normalise(e))
            single.append(e)
    add_single()
    added = len(new)
    # 4. existing elements' parents and weights
    moved = reweighted = 0
    for e in t.rows:
        if is_new(e) or normalise(e) not in parents:
            continue  # rows without a parent leave an existing element where it is
        want = [(name(par), w) for par, w in parents.get(normalise(e), [])]
        cur = list(have[normalise(e)][1])
        tops = [(par, w) for par, w in want if is_new(par) and not parents.get(normalise(par))]
        adds = [(par, w) for par, w in want if not any(normalise(par) == normalise(c) for c, _ in cur)]
        if not move:  # only what adds: existing elements under new tops (listed with the new hierarchy)
            rest = [(par, w) for par, w in adds if (par, w) not in tops]
            gone = [c for c, _ in cur if not any(normalise(c) == normalise(par) for par, _ in want)]
            changed = [(par, w) for par, w in want for c, cw in cur if normalise(par) == normalise(c) and not same_weight(cw, w)]
            if rest or gone or changed:
                p.not_applied.append(f"'{name(e)}': parents {', '.join(c for c, _ in cur) or 'none'} in the dimension, "
                                     f"{', '.join(par for par, _ in want) or 'none'} in the table (pass move: true to apply)")
            continue
        adds = [(par, w) for par, w in adds if (par, w) not in tops]
        removes = [c for c, _ in cur if not any(normalise(c) == normalise(par) for par, _ in want)]
        if len(adds) == 1 and len(removes) == 1:
            p.steps.append(("move_element", {"dimension": existing["name"], "element": name(e), "from": removes[0], "to": adds[0][0], "weight": _weight(adds[0][1])}))
            moved += 1
            adds, removes = [], []
        for par, w in adds:
            p.steps.append(("move_element", {"dimension": existing["name"], "element": name(e), "to": par, "weight": _weight(w)}))
            moved += 1
        for par in removes:
            p.steps.append(("move_element", {"dimension": existing["name"], "element": name(e), "from": par}))
            moved += 1
        for par, w in want:
            old = next((cw for c, cw in cur if normalise(c) == normalise(par)), None)
            if old is not None and not same_weight(old, w):
                p.steps.append(("move_element", {"dimension": existing["name"], "element": name(e), "from": par, "to": par, "weight": _weight(w)}))
                reweighted += 1
    for e in t.rows:
        if not is_new(e) and e in t.types and (have[normalise(e)][2] or "") != t.types[e]:
            p.not_applied.append(f"'{name(e)}': type {have[normalise(e)][2] or 'none'} in the dimension, {t.types[e]} in the table "
                                 "(changing an element's type comes later)")
    # 5. deletes
    deleted = 0
    if delete:
        listed = {normalise(e) for e in t.elements}
        for key, (n, _, _, _) in have.items():
            if key not in listed:
                p.steps.append(("delete_element", {"dimension": existing["name"], "element": n}))
                deleted += 1
    # 6. attribute values
    cells = []
    for e in t.elements:
        for a, v in (t.values.get(e) or {}).items():
            old = have[normalise(e)][3].get(a) if not is_new(e) else None
            attr = next((x for x in existing["attributes"] if normalise(x) == normalise(a)), a)
            if old is None or not same_value(str(old), v):
                cells.append({"cell": {existing["name"]: name(e), f"#_{existing['name']}_": attr}, "value": v})
    for i in range(0, len(cells), WRITE):
        p.steps.append(("write_cells", {"cube": f"#_{existing['name']}", "cells": cells[i:i + WRITE]}))
    p.counts = {"elements_added": added, "moved": moved, "reweighted": reweighted, "deleted": deleted, "attribute_values": len(cells)}
    return p


def _types(lines: List[str], t: Table, have: dict) -> dict:
    """The table's types for the new elements among outline lines, as add_elements metadata."""
    from .structure import outline_name
    meta = {outline_name(x): {"type": t.types[outline_name(x)]} for x in lines
            if outline_name(x) in t.types and normalise(outline_name(x)) not in have}
    return {"metadata": meta} if meta else {}
